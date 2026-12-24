"""
Manager principal pour orchestrer les extractions web.
"""

import asyncio
import hashlib
import json
import logging
import time
from collections import OrderedDict
from urllib.parse import urlparse, parse_qs

from app.api.models import WebResult, ExtractionOptions
from app.core.config import settings
from app.extractors.direct_extractor import DirectExtractor
from app.extractors.rss_extractor import RssExtractor, COMMON_FEED_PATHS
from app.extractors.pdf_extractor import PdfExtractor
from app.utils import url_safety
from app.utils.url_safety import UnsafeURLError
from app.utils.block_page import DomainRefusals, domain_refusals, is_refusal_error

logger = logging.getLogger(__name__)

# Nombre maximal d'entrees conservees dans le cache d'extraction.
DEFAULT_CACHE_MAX_ENTRIES = 256

# Marge accordee a un palier au-dela du budget restant, pour qu'un palier qui
# gere lui-meme son delai puisse rendre son repli avant l'interruption.
BUDGET_GRACE_SECONDS = 1.0

_FEED_SUFFIXES = (".xml", ".rss", ".atom")


def is_site_root_or_feed(url: str) -> bool:
    """Vrai si l'URL est la racine du site ou un flux RSS/Atom lui-meme."""
    parsed = urlparse(url)
    path = parsed.path or "/"
    query = parse_qs(parsed.query)
    if path == "/" and not query:
        return True
    if path.rstrip("/") in COMMON_FEED_PATHS or path.lower().endswith(_FEED_SUFFIXES):
        return True
    return "feed" in query


class ExtractorManager:
    """
    Manager principal qui coordonne les différents extractors.
    """

    def __init__(
        self,
        cache_ttl_seconds: int | None = None,
        enable_caching: bool | None = None,
        cache_max_entries: int = DEFAULT_CACHE_MAX_ENTRIES,
        refusals: DomainRefusals | None = None,
    ):
        """
        Initialise le manager avec les extractors disponibles.

        cache_ttl_seconds / enable_caching : pris de la configuration
        (app.core.config) si non fournis explicitement. Ces reglages etaient
        declares dans la config mais jamais lus - le TTL reel etait code en
        dur ici, donc changer CACHE_TTL_SECONDS en production n'avait aucun
        effet observable.
        """
        self.pdf_extractor = PdfExtractor()
        self.rss_extractor = RssExtractor()
        self.direct_extractor = DirectExtractor()

        # Cache d'extraction avec TTL, partage par toute la duree de vie de
        # cette instance de manager (donc entre requetes API successives si
        # le manager est reutilise, comme c'est le cas pour /extract et pour
        # IntelligentOrchestrator depuis la correction ci-dessus). Une meme
        # URL redemandee peu apres evite de refaire tout le travail
        # d'extraction (navigateur).
        self._cache: OrderedDict = OrderedDict()
        self._cache_max_entries = cache_max_entries
        self._clock = time.monotonic
        self._cache_ttl = cache_ttl_seconds if cache_ttl_seconds is not None else settings.cache_ttl_seconds
        self._cache_enabled = enable_caching if enable_caching is not None else settings.enable_caching
        # Domaines qui refusent l'extraction (HTTP 401/403/429, page anti-robot) :
        # non sollicites pendant un delai (app/utils/block_page.py). Memoire
        # partagee par le processus : un orchestrateur est cree par requete.
        self._refusals: DomainRefusals = refusals if refusals is not None else domain_refusals

    @staticmethod
    def _make_cache_key(url: str, options: ExtractionOptions) -> str:
        """Cle de cache couvrant tout ce qui change le resultat."""
        payload = json.dumps([url, options.model_dump()], sort_keys=True, default=str)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _cache_get(self, key: str) -> WebResult | None:
        if not self._cache_enabled:
            return None
        cached = self._cache.get(key)
        if not cached:
            return None
        cached_result, cached_at = cached
        if time.time() - cached_at < self._cache_ttl:
            logger.info(f"Cache hit (age: {int(time.time() - cached_at)}s)")
            self._cache.move_to_end(key)
            # Copie : l'appelant peut modifier l'objet sans corrompre le cache.
            return cached_result.model_copy(deep=True)
        del self._cache[key]
        return None

    def _cache_put(self, key: str, result: WebResult) -> None:
        # Seuls les succes sont conserves : un echec transitoire ne doit pas
        # etre fige pour la duree du TTL.
        if not (result.success and self._cache_enabled):
            return
        self._cache[key] = (result.model_copy(deep=True), time.time())
        self._cache.move_to_end(key)
        while len(self._cache) > self._cache_max_entries:
            self._cache.popitem(last=False)

    @staticmethod
    def _budget_error(url: str, budget: float) -> WebResult:
        return WebResult.from_error(
            url=url,
            error_message=f"Budget d'extraction epuise ({budget:g}s, tous paliers confondus)",
        )

    async def extract(
        self,
        url: str,
        options: ExtractionOptions | None = None,
    ) -> WebResult:
        """
        Point d'entree principal pour l'extraction de contenu web.

        options.timeout est un budget global : la somme des paliers (PDF, RSS,
        direct) ne depasse pas cette duree (a BUDGET_GRACE_SECONDS
        pres). Le resultat porte le palier producteur dans
        metadata["extraction_tier"] (pdf, rss, direct).
        """
        logger.info(f"Debut extraction de {url}")
        opts = options.model_copy() if options else ExtractionOptions()
        budget = float(opts.timeout)
        deadline = self._clock() + budget

        # Protection SSRF : verifiee ici, au point d'entree unique de toute
        # extraction, avant toute tentative reelle de connexion.
        try:
            await url_safety.assert_safe_url_async(url)
        except UnsafeURLError as e:
            logger.warning(f"Extraction refusee pour {url}: {e}")
            return WebResult.from_error(url=url, error_message=str(e))

        cache_key = self._make_cache_key(url, opts)
        cached_result = self._cache_get(cache_key)
        if cached_result is not None:
            return cached_result

        if self._refusals.is_refusing(url):
            logger.info(f"Domaine qui refuse l'extraction, page non tentee : {url}")
            return WebResult.from_error(
                url=url,
                error_message="Domaine qui refuse l'extraction (refus répétés récents), page non tentée",
            )

        def remaining() -> float:
            return deadline - self._clock()

        # PALIER PDF : un PDF n'est pas une page web, le telechargement direct
        # est la seule voie correcte et passe avant tout le reste.
        try:
            # Le budget est transmis a l'analyse : elle rend son texte partiel
            # avant l'expiration de wait_for, qui jetterait tout.
            pdf_result = await asyncio.wait_for(
                self.pdf_extractor.try_extract(url, budget_s=max(remaining(), 0.001)),
                timeout=max(remaining(), 0.001),
            )
            if pdf_result is not None:
                pdf_result.metadata["extraction_tier"] = "pdf"
                if pdf_result.success:
                    logger.info(f"Extraction PDF directe reussie pour {url}")
                    self._cache_put(cache_key, pdf_result)
                return pdf_result
        except TimeoutError:
            logger.warning(f"Palier PDF interrompu par le budget d'extraction pour {url}")
        except Exception as e:
            logger.debug(f"Palier PDF non concluant pour {url}: {e}")
        if remaining() <= 0:
            return self._budget_error(url, budget)

        # PALIER RSS : avant tout usage de navigateur ou d'IA. Avec
        # rss_tier_root_only, il ne s'applique qu'a la racine du site ou a un
        # flux : sinon le contenu serait la liste des derniers titres du site,
        # attribuee a l'URL demandee.
        rss_applicable = opts.try_rss_first and (
            not opts.rss_tier_root_only or is_site_root_or_feed(url)
        )
        if rss_applicable:
            try:
                rss_result = await asyncio.wait_for(
                    self.rss_extractor.try_extract(url), timeout=max(remaining(), 0.001)
                )
                if rss_result and rss_result.success:
                    logger.info(f"Extraction via flux RSS reussie pour {url}")
                    rss_result.metadata["extraction_tier"] = "rss"
                    self._cache_put(cache_key, rss_result)
                    return rss_result
            except Exception as e:
                logger.debug(f"Palier RSS non concluant pour {url}: {e}")
            if remaining() <= 0:
                return self._budget_error(url, budget)

        try:
            # Le palier direct recoit le temps restant, pas le budget initial.
            result = await asyncio.wait_for(
                self.direct_extractor.extract(url=url, options={"timeout": remaining()}),
                timeout=remaining() + BUDGET_GRACE_SECONDS,
            )
        except TimeoutError:
            logger.warning(f"Budget d'extraction epuise pour {url}")
            return self._budget_error(url, budget)

        if result.success:
            result.metadata.setdefault("extraction_tier", "direct")

        logger.info(
            f"Extraction terminee: success={result.success}, "
            f"content_length={len(result.content) if result.content else 0}"
        )

        if result.success:
            self._refusals.record_success(url)
        elif is_refusal_error(result.error):
            self._refusals.record_refusal(url)
        self._cache_put(cache_key, result)
        return result
