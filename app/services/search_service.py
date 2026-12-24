"""
Service de recherche web via SearXNG.
"""

import asyncio
import logging
import os
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel

logger = logging.getLogger(__name__)

# Une requete a operateur cible deja : elle part a tous les moteurs, qui
# filtrent chacun selon l'operateur, et non a ceux d'un seul axe.
SEARCH_OPERATORS = ("filetype:", "site:", "inurl:", "intitle:", '"')

# Recherches gardees en memoire (la plus ancienne sort) : sans borne, un
# service lance des semaines gardait toutes les requetes jamais redemandees.
SEARCH_CACHE_ENTRIES = 256


class SearchUnavailableError(Exception):
    """SearXNG n'a pas repondu et aucun resultat n'a ete collecte.

    Distincte d'une liste vide : une panne du moteur ne doit pas passer pour
    un sujet sans resultat (les appelants notent l'echec ou rendent 502).
    """


class SearchResult(BaseModel):
    """Résultat de recherche SearXNG"""
    url: str
    title: str
    content: str = ""
    engine: str = ""
    score: float = 0.0
    category: str = "general"


def _has_host(url: str) -> bool:
    """Faux pour les adresses inexploitables rendues par certains moteurs
    ("http:///go/v1/...", "javascript:...") : elles prenaient une place."""
    try:
        parts = urlsplit(url)
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        return False


class SearXNGClient:
    """
    Client pour interroger SearXNG.
    Permet de rechercher des URLs pertinentes avant l'extraction.
    """

    # --- Espacement des recherches ---------------------------------------
    #
    # Ce qui declenche les suspensions cote moteurs, c'est le DEBIT, pas le
    # volume total : les memes recherches etalees sur une journee ne posent
    # aucun probleme, concentrees sur une heure elles font suspendre Google,
    # Brave, DuckDuckGo et Startpage. Observe en conditions reelles : jusqu'a
    # 6 moteurs suspendus simultanement, dont Wikipedia, ce qui vide
    # entierement l'axe generaliste et fait echouer des taches completes
    # ("la collecte n'a rien remonte sur ce sujet").
    #
    # L'espacement est le SEUL levier qui ne coute rien en qualite : reduire
    # le nombre de sources degrade les rapports, ralentir ne degrade rien.
    # Cout reel : ~20 s sur un rapport qui en prend 250.
    #
    # Verrou partage par toutes les instances : le pipeline lance jusqu'a 3
    # recherches en parallele, sans coordination elles partiraient en rafale.
    _rate_lock = asyncio.Lock()
    _last_request_at: float = 0.0
    _min_interval = float(os.environ.get("SEARXNG_MIN_INTERVAL", "1.0"))

    # --- Espacement PAR MOTEUR ------------------------------------------
    #
    # L'espacement global ne suffit pas, et les chiffres du run v8 le
    # montrent : 398 recherches en 55 min, soit une toutes les 8 secondes —
    # l'intervalle global d'1 s n'a jamais ete la contrainte. Pourtant les
    # cinq moteurs web se sont suspendus en cours de run, faisant chuter
    # trois rapports de moitie (2 921 -> 1 510 mots) et le score global de
    # 0.3697 a 0.3049.
    #
    # La cause est la CONCENTRATION : 63 recherches ont cible l'axe
    # generaliste, toujours sur les 3 memes moteurs. Google, Brave et
    # DuckDuckGo ont donc recu ~63 requetes chacun en moins d'une heure.
    # Le ciblage par axe ameliore la pertinence mais concentre la charge —
    # c'est son effet secondaire.
    #
    # Un intervalle PAR MOTEUR permet de proteger les fragiles sans ralentir
    # les autres : Wikipedia encaisse plusieurs requetes par seconde, Google
    # non. Les moteurs a API publique gardent l'intervalle par defaut.
    _engine_last_at: Dict[str, float] = {}
    _engine_lock = asyncio.Lock()

    # Intervalle minimal en secondes, par moteur. Les moteurs scrapes par
    # SearXNG faute d'API gratuite sont les seuls a se suspendre : ce sont
    # eux qu'on ralentit.
    ENGINE_INTERVALS: Dict[str, float] = {
        "google": 8.0,
        "google cse": 8.0,
        "brave": 8.0,
        "duckduckgo": 8.0,
        "startpage": 10.0,
        "qwant": 5.0,
        # Index de l'axe generaliste, scrapes eux aussi. 20 recherches de suite
        # a cet intervalle le 24/12/2026, sans suspension.
        "yahoo": 4.0,
        "abcnyheter": 4.0,
        "s1search": 4.0,
        "naver": 4.0,
        "seznam": 4.0,
    }
    DEFAULT_ENGINE_INTERVAL = 0.5  # API publiques : Wikipedia, PubMed, arXiv...

    # --- Rechargement du catalogue de moteurs ---------------------------
    #
    # Si SearXNG n'etait pas pret au demarrage, le catalogue reste vide et
    # les recherches se font sans selection. Une recherche retente le
    # chargement ; le plafond (une tentative par intervalle) est dans
    # EngineCatalog.ensure_loaded.
    @classmethod
    async def _retry_catalog_load(cls) -> None:
        from app.services.engine_catalog import engine_catalog

        if engine_catalog.available:
            return
        try:
            await engine_catalog.ensure_loaded()
        except Exception as e:  # noqa: BLE001 - le rechargement est best-effort
            logger.warning(f"Rechargement du catalogue de moteurs impossible ({e})")

    @classmethod
    def engine_wait(cls, name: str) -> float:
        """Secondes avant le prochain creneau libre d'un moteur."""
        key = name.strip().lower()
        last = cls._engine_last_at.get(key)
        if last is None:
            return 0.0
        interval = cls.ENGINE_INTERVALS.get(key, cls.DEFAULT_ENGINE_INTERVAL)
        return max(0.0, last + interval - time.monotonic())

    @classmethod
    async def _respect_rate_limit(cls, engines: Optional[str] = None):
        """
        Espace les appels sortants : intervalle global, plus un intervalle
        propre a chaque moteur fragile cible par la requete.
        """
        # 1. Espacement global (protege l'instance SearXNG elle-meme)
        if cls._min_interval > 0:
            async with cls._rate_lock:
                now = time.monotonic()
                delta = now - cls._last_request_at
                if delta < cls._min_interval:
                    await asyncio.sleep(cls._min_interval - delta)
                cls._last_request_at = time.monotonic()

        # 2. Espacement par moteur. On attend le plus contraignant des
        # moteurs cibles : si la requete vise google + wikipedia, c'est
        # l'intervalle de google qui s'applique.
        if not engines:
            return
        names = [e.strip().lower() for e in engines.split(",") if e.strip()]
        if not names:
            return

        # Le creneau est RESERVE sous le verrou (horodatage futur), le sommeil
        # a lieu hors du verrou : dormir sous le verrou faisait attendre une
        # recherche arxiv derriere les 8 s d'espacement google d'une autre
        # section. L'espacement reste garanti : la recherche suivante sur le
        # meme moteur part de l'horodatage reserve, pas de l'instant present.
        async with cls._engine_lock:
            now = time.monotonic()
            wait = 0.0
            for name in names:
                interval = cls.ENGINE_INTERVALS.get(name, cls.DEFAULT_ENGINE_INTERVAL)
                elapsed = now - cls._engine_last_at.get(name, 0.0)
                if elapsed < interval:
                    wait = max(wait, interval - elapsed)
            slot = now + wait
            for name in names:
                cls._engine_last_at[name] = slot
        if wait > 0:
            logger.debug(f"Espacement moteur : attente {wait:.1f}s ({names})")
            await asyncio.sleep(wait)

    def __init__(self, base_url: str = "http://searxng:8080"):
        """
        Initialise le client SearXNG.

        Args:
            base_url: URL de base de l'instance SearXNG
        """
        self.base_url = base_url
        # Cache de recherche a TTL court.
        #
        # Le plan genere 1 a 3 requetes par section sur un meme sujet : le
        # recouvrement entre sections d'un meme rapport est reel, et chaque
        # doublon coutait une requete a CHAQUE moteur interroge. Un rapport
        # de 7 sections x 3 requetes x 12 moteurs = 252 requetes sortantes,
        # dont une part inutile.
        # TTL court (10 min) : la duree d'un rapport, pas au-dela — les
        # resultats de recherche vieillissent, et on ne veut pas servir des
        # resultats perimes a un rapport lance une heure plus tard.
        self._cache: OrderedDict[str, tuple[List[SearchResult], float]] = OrderedDict()
        self._cache_ttl = 600
        logger.info(f"SearXNG client initialized with base_url: {base_url}")

    @staticmethod
    def _cache_key(query: str, max_results: int, language: str,
                   categories, engines, time_range, max_pages) -> str:
        """Normalise la requete : casse et espaces ne doivent pas creer
        deux entrees distinctes pour la meme recherche."""
        norm = " ".join(str(query).lower().split())
        return "|".join([
            norm, str(max_results), str(language), str(categories or ""),
            str(engines or ""), str(time_range or ""), str(max_pages),
        ])

    async def search(
        self,
        query: str,
        max_results: int = 10,
        language: str = "all",
        categories: Optional[str] = None,
        engines: Optional[str] = None,
        time_range: Optional[str] = None,
        max_pages: int = 1
    ) -> List[SearchResult]:
        """
        Effectue une recherche via SearXNG.

        Args:
            query: Requête de recherche
            max_results: Nombre maximum de résultats
            language: Langue des resultats. Defaut "all" : ne restreint pas.
                Le defaut precedent etait "fr" en dur, ce qui orientait vers
                des sources francaises meme sur une consigne anglaise, et
                filtrait Wikipedia sur son edition francaise.
                NE JAMAIS UTILISER "auto" : verifie sur PubMed, il fait
                tomber les resultats de 20 a 0 (les autres valeurs testees -
                fr, en, all, absence - rendent toutes 20).
            categories: Catégories de recherche (general, images, news, etc.)
            engines: Moteurs spécifiques (google, bing, duckduckgo, etc.)
            time_range: Filtre de fraîcheur ("day", "week", "month", "year")

        Returns:
            Liste de SearchResult
        """
        import time as _time

        cache_key = self._cache_key(query, max_results, language,
                                    categories, engines, time_range, max_pages)
        cached = self._cache.get(cache_key)
        if cached:
            payload, ts = cached
            if _time.time() - ts < self._cache_ttl:
                logger.info(f"Cache hit recherche: '{query[:60]}' ({len(payload)} résultats)")
                self._cache.move_to_end(cache_key)
                return list(payload)  # copie : un appelant peut trier ou filtrer sur place
            del self._cache[cache_key]

        await self._retry_catalog_load()

        base_params = {
            "q": query,
            "format": "json",
            "language": language,
        }

        if categories:
            base_params["categories"] = categories

        if engines:
            base_params["engines"] = engines

        if time_range:
            base_params["time_range"] = time_range

        results: List[SearchResult] = []
        seen_urls = set()
        answered: set[str] = set()  # moteurs ayant fourni un resultat

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                # Pagination : parcourt plusieurs pages SearXNG jusqu'a
                # atteindre max_results ou epuiser max_pages. Auparavant
                # toujours fige a pageno=1, ce qui plafonnait la couverture
                # a ~10-20 resultats quel que soit le besoin reel.
                for page in range(1, max_pages + 1):
                    # Espacement AVANT chaque appel sortant - mais apres le
                    # cache : une requete deja connue ne doit rien couter.
                    await self._respect_rate_limit(engines)
                    params = {**base_params, "pageno": page}
                    logger.info(f"Searching SearXNG for: {query} (page {page})")

                    response = await client.get(f"{self.base_url}/search", params=params)
                    response.raise_for_status()
                    data = response.json()

                    # SearXNG signale a CHAQUE reponse les moteurs qui n'ont
                    # pas repondu (suspension, timeout, CAPTCHA, acces
                    # refuse). L'information etait ignoree alors qu'elle est
                    # exactement ce dont la cascade a besoin pour ecarter un
                    # moteur indisponible et descendre au suivant de son axe.
                    # Sans cela, une selection ciblant un moteur suspendu
                    # rend zero resultat la ou une recherche large aurait ete
                    # servie par les autres.
                    try:
                        from app.services.engine_catalog import engine_catalog
                        unresponsive = data.get("unresponsive_engines") or []
                        for entry in unresponsive:
                            # format : ["nom", "raison"] ou parfois juste "nom"
                            name = entry[0] if isinstance(entry, (list, tuple)) and entry else entry
                            reason = entry[1] if isinstance(entry, (list, tuple)) and len(entry) > 1 else ""
                            if name:
                                engine_catalog.mark_failure(str(name), str(reason))
                        if unresponsive:
                            logger.info(
                                f"Moteurs indisponibles signalés par SearXNG : "
                                f"{[e[0] if isinstance(e, (list, tuple)) else e for e in unresponsive]}"
                            )
                    except Exception as e:
                        logger.debug(f"Suivi de disponibilité non appliqué : {e}")

                    page_results = data.get("results", [])
                    if not page_results:
                        break  # plus de resultats, inutile de continuer

                    for r in page_results:
                        answered.update(r.get("engines") or filter(None, [r.get("engine")]))
                        url = r.get("url", "")
                        if url in seen_urls or not _has_host(url):
                            continue
                        seen_urls.add(url)
                        results.append(SearchResult(
                            url=url,
                            title=r.get("title", ""),
                            content=r.get("content", ""),
                            engine=r.get("engine", ""),
                            score=r.get("score", 0.0),
                            category=r.get("category", "general")
                        ))
                        if len(results) >= max_results:
                            break

                    if len(results) >= max_results:
                        break

                # Rehabilitation : un moteur qui a effectivement fourni un
                # resultat est de nouveau disponible, sans attendre la fin du
                # cooldown. Le champ engine est conserve depuis l'etape A.
                try:
                    from app.services.engine_catalog import engine_catalog
                    for name in answered:
                        engine_catalog.mark_success(name)
                except Exception:
                    pass

                logger.info(f"Found {len(results)} results for query: {query}")
                # On ne met en cache QUE les recherches fructueuses : mettre
                # en cache un resultat vide fige un echec temporaire (moteur
                # suspendu) pendant tout le TTL, alors qu'un nouvel essai
                # quelques minutes plus tard aurait pu aboutir.
                if results:
                    self._cache[cache_key] = (list(results), _time.time())
                    while len(self._cache) > SEARCH_CACHE_ENTRIES:
                        self._cache.popitem(last=False)
                return results

        except Exception as e:
            # Pages deja collectees : rendues (panne en cours de pagination).
            # Rien de collecte : l'erreur remonte, pour que l'appelant la
            # distingue d'un vrai zero resultat.
            logger.error(f"Error during SearXNG search ({type(e).__name__}): {e}")
            if results:
                return results
            raise SearchUnavailableError(f"SearXNG indisponible ({type(e).__name__}: {e})") from e

    async def health_check(self) -> bool:
        """
        Vérifie si SearXNG est accessible.

        Returns:
            True si SearXNG répond, False sinon
        """
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(f"{self.base_url}/")
                return response.status_code == 200
        except Exception as e:
            logger.error(f"SearXNG health check failed: {e}")
            return False


async def search_descending(
    client: Any,
    query: str,
    engines: List[str],
    reselect: Callable[[], Awaitable[List[str]]],
    *,
    max_results: int,
    language: str = "all",
) -> List[SearchResult]:
    """Recherche sur `engines` ; un moteur en panne est remplace aussitot.

    SearXNG signale les moteurs muets dans sa reponse, et le catalogue les
    ecarte. Sans cette seconde requete, limitee aux remplacants, la descente de
    la cascade ne profitait qu'a la recherche SUIVANTE.
    """
    from app.services.engine_catalog import engine_catalog

    found = list(await client.search(
        query=query, max_results=max_results, language=language,
        engines=",".join(engines) if engines else None,
    ) or [])
    if all(engine_catalog.is_available(name) for name in engines):
        return found
    spare = [name for name in await reselect() if name not in engines]
    if not spare:
        return found
    logger.info(f"Moteurs en panne remplaces par {spare} pour '{query[:60]}'")
    try:
        more = list(await client.search(
            query=query, max_results=max_results, language=language, engines=",".join(spare)
        ) or [])
    except SearchUnavailableError:
        if found:
            return found
        raise
    merged: Dict[str, SearchResult] = {}
    for rank in range(max(len(found), len(more))):
        for results in (found, more):
            if rank < len(results):
                merged.setdefault(results[rank].url, results[rank])
    return list(merged.values())[:max_results]


async def web_search(
    client: Any, query: str, *, max_results: int, language: str = "all"
) -> List[SearchResult]:
    """Recherche sans moteur impose (/search, recherche rapide).

    Memes moteurs que l'axe generaliste de la recherche approfondie, au lieu
    de tous les moteurs actifs a chaque appel. Requete a operateur, aucun
    resultat ou catalogue indisponible : recherche sans selection.
    """
    from app.research.pipeline_config import PipelineConfig
    from app.services.engine_catalog import DEFAULT_AXIS, engine_catalog

    cfg = PipelineConfig.from_env()
    await engine_catalog.ensure_loaded()

    async def select() -> List[str]:
        return engine_catalog.cascade(
            per_axis=cfg.cascade_engines_per_axis,
            axes=[DEFAULT_AXIS],
            web=cfg.cascade_web_engines,
            wait=SearXNGClient.engine_wait,
        )

    engines = [] if any(op in query for op in SEARCH_OPERATORS) else await select()
    if engines:
        found = await search_descending(
            client, query, engines, select, max_results=max_results, language=language
        )
        if found:
            return found
    return await client.search(query=query, max_results=max_results, language=language)


# Instance globale du client. L'URL vient de Settings (source unique, C15).
from app.core.config import get_searxng_base_url  # noqa: E402

searxng_client = SearXNGClient(base_url=get_searxng_base_url())
