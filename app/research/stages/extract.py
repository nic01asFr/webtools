"""Etape 2.2 : extraction du contenu des sources d'une section."""

import logging
from typing import Any, Dict, List, Optional

from app.api.models import ExtractionOptions, WebResult
from app.research.context import ExecutionContext
from app.research.stages.services import StageServices
from app.utils import chunking
from app.utils.ranked_fetch import fetch_ranked


logger = logging.getLogger(__name__)


async def section_extraction_phase(
    svc: StageServices,
    section_name: str,
    section_data: Dict,
    context: ExecutionContext,
    out: Optional[List[Dict]] = None,
) -> List[Dict]:
    """
    PHASE 2.2: Extraction du contenu des sources découvertes.

    Les pages sont lues ensemble (`extraction_parallel_pages`), les passages
    rendus dans l'ordre des resultats de recherche. Une page en echec est
    remplacee par la suivante de `section_data["reserve"]`. Avec `out`, les
    passages y sont ajoutes (et `out` est rendue) : l'appelant garde les pages
    deja lues si la phase est annulee (budget de section depasse).
    """
    logger.info(f"       📥 Extraction sources pour '{section_name}'")

    cfg = context.config
    planned = [s["url"] for s in section_data.get("sources", [])]
    reserve = [s["url"] for s in section_data.get("reserve", [])]
    if not planned:
        return []

    # Plafond de pages REUSSIES : la valeur demandee par la requete (V3-3)
    # prime ; sinon, avec le drapeau, il suit la profondeur deja appliquee a la
    # recherche (3, 5 ou 8) ; sinon extraction_url_cap_default.
    if cfg.max_sources_per_section:
        url_cap = cfg.max_sources_per_section
    elif cfg.extraction_cap_follows_depth:
        url_cap = len(planned)
    else:
        url_cap = cfg.extraction_url_cap_default

    options = ExtractionOptions(
        rss_tier_root_only=cfg.rss_tier_root_only,
        http_first=cfg.extraction_http_first,
    )
    extracted_data = out if out is not None else []
    urls = planned + reserve
    outcomes: Dict[int, WebResult] = {}

    async def _read(url: str) -> WebResult:
        """Page lue, reprise du cache de la requete si une autre section l'a
        deja lue. Seuls les succes y sont gardes : un echec transitoire ne
        doit pas etre fige pour le reste de la requete."""
        cached = context.extraction_cache.get(url)
        if cached is not None:
            logger.info(f"       ♻️  Reutilisation cache extraction pour {url}")
            return cached
        try:
            result = await svc.extractor_manager.extract(url=url, options=options)
        except Exception as error:  # noqa: BLE001 - une page en panne n'arrete pas les autres
            logger.warning(f"       ⚠️ Extraction failed for {url}: {error}")
            return WebResult.from_error(url=url, error_message=str(error))
        if result.success:
            context.extraction_cache[url] = result
        return result

    try:
        await fetch_ranked(
            urls,
            _read,
            _readable,
            outcomes,
            wanted=min(url_cap, len(planned)),
            parallel=cfg.extraction_parallel_pages,
        )
    finally:
        # Aussi en cas d'annulation : les pages lues restent acquises.
        for rank in sorted(outcomes):
            extracted_data.extend(_passages(urls[rank], outcomes[rank], section_name, context))

    pages = sum(_readable(result) for result in outcomes.values())
    logger.info(f"       → {pages}/{len(outcomes)} pages lues, {len(extracted_data)} passages")
    return extracted_data


def _readable(result: WebResult) -> bool:
    return bool(result.success and result.content)


def _passages(
    url: str, result: WebResult, section_name: str, context: ExecutionContext
) -> List[Dict[str, Any]]:
    """Passages d'une page lue, ou liste vide et echec consigne.

    Le document entier est decoupe en passages qui se chevauchent : la
    selection semantique choisit ensuite, dans la totalite du document. Une
    troncature a 3 000 caracteres perdait le chiffre cite plus loin.
    """
    action = f"extract_content_for_{section_name}"
    if not _readable(result):
        context.diagnostics.note(
            "collecte.extraction_url_echec",
            section=section_name,
            url=url,
            error=result.error or "contenu vide",
        )
        context.add_step("webextractor", action, url, None, False)
        return []
    items = chunking.document_to_chunk_items(
        source=url,
        title=result.title or "",
        content=result.content,
        v2=context.config.chunking_v2,
    )
    if url not in context.discovered_sources:
        context.discovered_sources.append(url)
    context.add_step(
        "webextractor",
        action,
        url,
        {"title": result.title, "content_length": len(result.content)},
        True,
    )
    return items
