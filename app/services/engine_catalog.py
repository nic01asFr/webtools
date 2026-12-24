"""
Catalogue des moteurs de recherche disponibles.

Decouvert au demarrage depuis /config de SearXNG plutot que code en dur :
la liste reste juste meme si la configuration SearXNG change, et le LLM ne
peut pas inventer de noms puisqu'on valide contre le catalogue reel.

Pourquoi ce module existe : sans selection, SearXNG interroge TOUS les
moteurs actifs de la categorie - 74 sources par recherche, dont Pinterest,
SoundCloud, PirateBay, la meteo et des dictionnaires. Sur une journee de
tests, 233 recherches ont ainsi produit ~17 000 requetes sortantes et fait
suspendre l'acces par Google, Brave, DuckDuckGo et Startpage. Le bruit
degradait aussi le scoring, qui se dispersait sur des resultats hors sujet.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Dict, List, Optional

import httpx

logger = logging.getLogger(__name__)

# Categories sans interet pour une recherche documentaire : elles ne
# produisent jamais de texte exploitable par la synthese.
EXCLUDED_CATEGORIES = {
    "images", "videos", "music", "files", "social media", "map",
    # Utilitaires : meteo, taux de change, traduction, dictionnaires,
    # recettes. Ils repondent a une requete documentaire par du bruit, et
    # encombrent la liste proposee au LLM.
    "translate", "dictionaries", "define", "currency", "weather",
}

# Quelques moteurs isoles sans categorie disqualifiante mais sans interet
# documentaire.
EXCLUDED_ENGINES = {"chefkoch", "wttr.in", "currency", "dictzone", "wordnik",
                    "etymonline", "wiktionary", "lingva", "libretranslate",
                    "deepl", "mymemory translated"}

# --- Regroupement en axes -----------------------------------------------
#
# Les categories de SearXNG servent les ONGLETS de son interface web ("je
# cherche une image", "je cherche du code"), pas un usage programmatique.
# D'ou leurs defauts pour nous, constates sur le catalogue reel :
#   - general et web contiennent exactement les memes moteurs (doublon)
#   - science et scientific publications se recouvrent largement
#   - le domaine technique est eclate en 5 (it, packages, q&a, repos,
#     software wikis), ce qui lui donnerait 5x plus de representants qu'a
#     la science dans une cascade uniforme
#
# On regroupe donc en axes equilibres, qui correspondent a la NATURE de la
# source plutot qu'a un onglet.
CATEGORY_TO_AXIS: Dict[str, str] = {
    "general": "generaliste",
    "web": "generaliste",
    "science": "academique",
    "scientific publications": "academique",
    "news": "actualite",
    "it": "technique",
    "packages": "technique",
    "q&a": "technique",
    "repos": "technique",
    "software wikis": "technique",
    "wikimedia": "encyclopedique",
}

DEFAULT_AXIS = "generaliste"

# Ordre de preference DANS chaque axe. Explicite et non alphabetique : un
# tri alphabetique retenait "arch linux wiki" et "askubuntu" avant "github"
# et "stackoverflow", ce qui aurait annule le benefice de la cascade.
# Les moteurs absents de cette table passent apres ceux qui y figurent.
AXIS_PREFERENCE: Dict[str, List[str]] = {
    # "wikipedia search" en TETE : seule source generaliste a API publique,
    # sans cle, sans quota et jamais suspendue. A ne pas confondre avec
    # "wikipedia" (acces par titre exact : 0 resultat sur une requete qui n'est
    # pas un titre d'article). Les index du web de l'axe sont dans WEB_INDEXES ;
    # la suite de cette liste ne sert que s'ils sont tous indisponibles.
    "generaliste": ["wikipedia search", "wiby", "wikibooks",
                    "wikiversity", "wikisource"],
    "academique": ["google scholar", "semantic scholar", "pubmed", "arxiv",
                   "crossref", "openairepublications", "openairedatasets"],
    # Mesure du 24/12/2026 : duckduckgo news et bing news repondent, google
    # news, reuters, startpage news et brave.news sont refuses ou en erreur.
    "actualite": ["duckduckgo news", "bing news", "google news", "reuters",
                  "brave.news", "yahoo news", "startpage news"],
    "technique": ["github", "stackoverflow", "pypi", "docker hub",
                  "askubuntu", "superuser", "arch linux wiki", "gentoo"],
    "encyclopedique": ["wikipedia", "wikidata", "wikibooks", "wikinews"],
}

# Index du web entier, interroges EN PLUS de l'encyclopedie sur l'axe
# generaliste. L'ordre precedent placait wikipedia search, wiby et wikibooks en
# tete ; aucun ne tombant en panne, la cascade (3 moteurs par axe) ne
# descendait jamais jusqu'a un index du web.
#
# Mesures du 24/12/2026 depuis le service en production :
# - les trois moteurs precedents : zero resultat pour 8 requetes reelles sur 14 ;
# - part des termes de la requete retrouves dans titre et extrait : yahoo,
#   abcnyheter et s1search 0,55 a 0,75, naver 0,3 a 0,75, seznam 0,1 a 0,45 ;
# - google, brave, duckduckgo, startpage, qwant et google cse : refus d'acces
#   ce jour-la, gardes en dernier recours car leur etat change.
# bing n'y figure pas : a un client automatique il repond sur un seul mot de la
# requete (recettes, sushis, sites pour adultes), sans rien signaler.
WEB_INDEXES: List[str] = [
    "yahoo", "abcnyheter", "s1search", "naver", "seznam",
    "google", "brave", "duckduckgo", "startpage", "google cse", "qwant",
]
ENCYCLOPEDIA = "wikipedia search"
# Ecart d'attente au-dela duquel un index occupe cede sa place a un index libre.
# Deux creneaux de 4 s : trois sections simultanees gardent les meilleurs index.
# A 4 s, deux sections sur trois etaient servies par seznam seul.
WEB_WAIT_TOLERANCE_S = 8.0

# Duree pendant laquelle un moteur en echec est ecarte avant reessai. Sans
# rehabilitation, un incident passager l'eliminerait definitivement et le
# catalogue s'appauvrirait silencieusement.
FAILURE_COOLDOWN_SECONDS = 900

# Intervalle minimal entre deux tentatives de rechargement d'un catalogue vide :
# un SearXNG durablement absent ne doit pas ajouter l'attente de /config a
# chaque recherche.
CATALOG_RETRY_INTERVAL = 300.0


class EngineCatalog:
    """Catalogue des moteurs reellement disponibles, decouvert a l'execution."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._engines: Dict[str, dict] = {}
        self._loaded = False
        # moteur -> horodatage du dernier echec (voir mark_failure)
        self._failures: Dict[str, float] = {}
        # Horloge injectable : les tests avancent le temps sans attendre.
        self._clock = clock
        self._base_url: str | None = None
        # Derniere tentative de ensure_loaded, et verrou qui coalesce les
        # appels concurrents (une seule tentative pour tous).
        self._last_attempt: Optional[float] = None
        self._retry_lock = asyncio.Lock()
        self.retry_interval = CATALOG_RETRY_INTERVAL

    async def _fetch_config(self, base_url: str, timeout: float) -> dict:
        """Appel HTTP a /config, isole pour etre remplace dans les tests."""
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(f"{base_url.rstrip('/')}/config")
            resp.raise_for_status()
            return resp.json()

    def ingest(self, config: dict) -> bool:
        """Construit le catalogue depuis le contenu de /config, sans reseau.

        L'etat precedent est vide avant remplissage : un moteur disparu de la
        configuration ne doit pas survivre a un rechargement."""
        self._engines = {}
        for eng in (config or {}).get("engines", []):
            if not eng.get("enabled"):
                continue
            cats = set(eng.get("categories", []))
            if cats & EXCLUDED_CATEGORIES:
                continue
            name = eng.get("name")
            if name and name.lower() in EXCLUDED_ENGINES:
                continue
            if name:
                self._engines[name] = {
                    "categories": sorted(cats),
                    "time_range_support": eng.get("time_range_support", False),
                }

        self._loaded = bool(self._engines)
        logger.info(f"Catalogue de moteurs charge : {len(self._engines)} moteurs texte disponibles")
        return self._loaded

    async def load(
        self,
        base_url: str,
        timeout: float = 10.0,
        retries: int = 3,
        delay: float = 2.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> bool:
        """Interroge /config, avec nouvelles tentatives si SearXNG demarre
        encore. Best-effort : un echec final laisse le catalogue vide, et
        l'appelant retombe sur le comportement sans selection."""
        self._base_url = base_url
        for attempt in range(1, max(retries, 1) + 1):
            try:
                data = await self._fetch_config(base_url, timeout)
                if self.ingest(data):
                    return True
                logger.warning("Catalogue de moteurs : /config sans moteur exploitable")
            except Exception as e:
                logger.warning(f"Catalogue de moteurs indisponible ({e}) - tentative {attempt}/{retries}")
            if attempt < retries:
                await sleep(delay * 2 ** (attempt - 1))

        self._loaded = False
        return False

    async def ensure_loaded(
        self,
        timeout: float = 10.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> bool:
        """Retente un chargement si le catalogue est vide et qu'une URL est connue.

        Au plus une tentative par `retry_interval` ; les appels concurrents sont
        coalesces par un verrou : les suivants constatent le resultat du premier
        sans refaire d'appel."""
        if self._loaded:
            return True
        if not self._base_url:
            return False
        async with self._retry_lock:
            if self._loaded:
                return True
            now = self._clock()
            last = self._last_attempt
            if last is not None and now - last < self.retry_interval:
                return False
            self._last_attempt = now
            return await self.load(self._base_url, timeout=timeout, retries=1, sleep=sleep)

    @property
    def available(self) -> bool:
        return self._loaded

    # --- Disponibilite ---------------------------------------------------
    #
    # UNIQUEMENT la disponibilite, jamais la pertinence.
    #
    # Agreger des scores de QUALITE par moteur serait une erreur : PubMed
    # accumulerait de mauvaises notes sur les sujets non medicaux, finirait
    # par descendre durablement, et serait absent le jour ou une question de
    # sante publique arrive. On appauvrirait les sources sans jamais le
    # voir - on ne sait pas ce qu'on n'a pas trouve.
    # La disponibilite, elle, est independante du sujet : un moteur suspendu
    # l'est pour tout le monde. Elle est donc transferable sans risque.
    # Ne pas reintroduire de scoring de pertinence par moteur ici.

    def mark_failure(self, name: str, reason: str = ""):
        """Signale qu'un moteur n'a pas repondu (suspension, timeout, vide)."""
        key = self._canonical(name)
        if not key:
            return
        self._failures[key] = self._clock()
        logger.debug(f"Moteur '{key}' ecarte temporairement ({reason})")

    def mark_success(self, name: str):
        """Un moteur qui repond de nouveau est rehabilite immediatement."""
        key = self._canonical(name)
        if key:
            self._failures.pop(key, None)

    def is_available(self, name: str) -> bool:
        """Faux pendant FAILURE_COOLDOWN_SECONDS apres un echec signale."""
        ts = self._failures.get(name)
        if ts is None:
            return True
        if self._clock() - ts > FAILURE_COOLDOWN_SECONDS:
            del self._failures[name]  # rehabilitation apres cooldown
            return True
        return False

    def _canonical(self, name: str) -> Optional[str]:
        key = str(name).strip().lower()
        return next((real for real in self._engines if real.lower() == key), None)

    def axis_of(self, engine_name: str) -> str:
        """Axe d'un moteur, deduit de ses categories SearXNG."""
        meta = self._engines.get(engine_name, {})
        for cat in meta.get("categories", []):
            if cat in CATEGORY_TO_AXIS:
                return CATEGORY_TO_AXIS[cat]
        return DEFAULT_AXIS

    def _web_selection(self, count: int, wait: Callable[[str], float]) -> List[str]:
        """Index du web disponibles, les moins occupes d'abord servis."""
        by_name = {n.lower(): n for n in self._engines}
        usable = [by_name[n] for n in WEB_INDEXES
                  if n in by_name and self.is_available(by_name[n])]
        if not usable:
            return []
        waits = {n: wait(n) for n in usable}
        limit = min(waits.values()) + WEB_WAIT_TOLERANCE_S
        return [n for n in usable if waits[n] <= limit][:count]

    def cascade(
        self,
        per_axis: int = 3,
        axes: Optional[List[str]] = None,
        web: int = 0,
        web_beside: int = 0,
        wait: Callable[[str], float] = lambda _name: 0.0,
    ) -> List[str]:
        """
        Selection par defaut : les `per_axis` meilleurs moteurs DISPONIBLES
        de chaque axe.

        Garantit l'exhaustivite (chaque axe reste represente) tout en bornant
        la charge : sans selection, SearXNG interroge tous les moteurs actifs
        de la categorie. La cascade absorbe aussi les suspensions - si le
        premier choix d'un axe est indisponible, le suivant prend sa place,
        la ou une liste figee se serait videe.

        `web` : nombre d'index du web interroges sur l'axe generaliste, en
        plus de l'encyclopedie (0 : ordre de preference seul). `wait` rend
        l'attente d'un moteur avant son prochain creneau : un index occupe
        cede sa place a un index libre.

        `web_beside` : index du web ajoutes a un axe specialise demande seul.
        Ses moteurs refusent souvent un client automatique (Google Scholar,
        PubMed, Google News) : il ne restait parfois qu'arxiv et crossref.
        """
        if not self._loaded:
            return []

        by_axis: Dict[str, List[str]] = {}
        for name in self._engines:
            by_axis.setdefault(self.axis_of(name), []).append(name)

        selected: List[str] = []
        for axis, names in by_axis.items():
            if axes and axis not in axes:
                continue
            pref = AXIS_PREFERENCE.get(axis, [])
            def rank(n: str) -> tuple:
                low = n.lower()
                return (pref.index(low) if low in pref else len(pref), low)
            ordered = sorted(names, key=rank)
            usable = [n for n in ordered if self.is_available(n)]
            indexes = self._web_selection(web, wait) if web > 0 and axis == DEFAULT_AXIS else []
            if indexes:
                selected.extend([n for n in usable if n.lower() == ENCYCLOPEDIA] + indexes)
            else:
                selected.extend(usable[:per_axis])

        if web_beside > 0 and axes and DEFAULT_AXIS not in axes:
            selected.extend(self._web_selection(web_beside, wait))
        return selected


engine_catalog = EngineCatalog()
