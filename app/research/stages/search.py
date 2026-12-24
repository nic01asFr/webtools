"""Etape 2.1 : recherches ciblees par section et recherche de complement."""

import logging
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app.api.models import ExtractionOptions, WebResult
from app.research.context import ExecutionContext
from app.research.stages.services import StageServices
from app.research.stages.queries import (
    SEARCH_OPERATORS,
    cascade_engines,
    filter_by_constraints,
    search_pool_size,
    section_search_queries,
    targeted_search_query,
)
from app.services.search_service import search_descending
from app.utils import chunking
from app.utils.ranked_fetch import fetch_ranked

logger = logging.getLogger(__name__)


async def targeted_search(
    svc: StageServices,
    query: str,
    section_title: str,
    missing: List[str],
    ctx: ExecutionContext,
    known_urls: Optional[Iterable[str]] = None,
) -> Optional[Dict[str, Any]]:
    """Recherche ciblée pour combler les manques d'une section.

    Rend None si rien n'a ete trouve ou si la recherche a echoue (cause
    notee) ; voir targeted_search_with_cause pour la cause.
    """
    result, _cause = await targeted_search_with_cause(
        svc, query, section_title, missing, ctx, known_urls=known_urls
    )
    return result


async def targeted_search_with_cause(
    svc: StageServices,
    query: str,
    section_title: str,
    missing: List[str],
    ctx: ExecutionContext,
    known_urls: Optional[Iterable[str]] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Recherche ciblée, et cause de l'echec ((None, cause) ou (resultat, None)).

    `known_urls` : sources deja presentes dans la section, ecartees des
    resultats (sans cela, elles etaient reextraites et leurs passages
    doubles dans la section).
    """
    from app.research.citations import url_key

    # Requete construite sur les manques (questions de la section) : la
    # requete de section ignorait key_questions.
    search_query = targeted_search_query(
        svc, query=query, section_name=section_title, key_questions=missing
    )

    logger.info(f"    🔎 Recherche ciblée: {search_query}")

    cfg = ctx.config
    try:
        # Meme cascade de moteurs que la recherche de section.
        results = await search_descending(
            svc.search_client,
            search_query,
            await cascade_engines(svc, search_query, ctx=ctx),
            lambda: cascade_engines(svc, search_query, ctx=ctx),
            max_results=search_pool_size(svc, cfg.targeted_search_pool_size, ctx),
            language=ctx.search_language if cfg.search_language_from_query else "all",
        )

        # Meme filtrage que la recherche de section : sans cela, le
        # complement pre-redaction reintroduisait des domaines exclus.
        if results:
            _as_dicts = [{"url": r.url, "title": r.title} for r in results]
            _kept = {d["url"] for d in filter_by_constraints(_as_dicts, ctx)}
            results = [r for r in results if r.url in _kept]

        known = {url_key(u) for u in (known_urls or []) if u}
        if results and known:
            results = [r for r in results if url_key(r.url) not in known]

        if not results:
            cause = "aucun resultat nouveau" if known else "aucun resultat"
            ctx.diagnostics.note(
                "collecte.recherche_ciblee_vide",
                section=section_title,
                query=search_query,
                cause=cause,
            )
            return None, cause

        # Premiers resultats lus ensemble ; un echec laisse sa place au suivant.
        wanted = cfg.targeted_search_max_urls
        candidates = [r.url for r in results[: 2 * wanted]]
        options = ExtractionOptions(
            timeout=cfg.targeted_extract_timeout,
            rss_tier_root_only=cfg.rss_tier_root_only,
            http_first=cfg.extraction_http_first,
        )
        pages: Dict[int, WebResult] = {}

        async def _read(url: str) -> WebResult:
            try:
                return await svc.extractor_manager.extract(url=url, options=options)
            except Exception as e:  # noqa: BLE001 - une page en panne n'arrete pas les autres
                logger.warning(f"    ⚠️ Échec extraction {url}: {e}")
                return WebResult.from_error(url=url, error_message=str(e))

        await fetch_ranked(
            candidates,
            _read,
            lambda page: bool(page.success and page.content),
            pages,
            wanted=wanted,
            parallel=cfg.extraction_parallel_pages,
        )

        extracted_data: List[Dict[str, Any]] = []
        for rank in sorted(pages):
            url, page = candidates[rank], pages[rank]
            if not (page.success and page.content):
                ctx.diagnostics.note(
                    "collecte.extraction_url_echec",
                    section=section_title,
                    url=url,
                    error=page.error or "contenu vide",
                )
                continue
            # Extraction données structurées (enrichissement ciblé) : son
            # resultat ne sert qu'a un bonus de score, un echec ne coute rien.
            structured = None
            if not cfg.targeted_search_skip_structured:
                try:
                    structured = await svc.data_extractor.extract_structured_data(
                        content=page.content[: cfg.targeted_structured_input_chars],
                        source_url=url,
                        topic_context=f"{query} - {section_title}",
                    )
                except Exception as e:  # noqa: BLE001 - la page reste utilisable
                    ctx.diagnostics.note(
                        "collecte.recherche_ciblee_extraction_echec", url=url, error=str(e)
                    )
            # Meme decoupage qu'a l'extraction de section : une section qui
            # MANQUE de sources est celle ou tronquer coute le plus.
            items = chunking.document_to_chunk_items(
                source=url, title=page.title or "", content=page.content, v2=cfg.chunking_v2
            )
            for item in items:
                item["url"] = url  # ce chemin attend "url", pas "source"
                if structured is not None:
                    item["structured_data"] = structured.to_dict()
            extracted_data.extend(items)
            if url not in ctx.discovered_sources:
                ctx.discovered_sources.append(url)

        cause = None if extracted_data else "aucune page extraite"
        return {"query": search_query, "sources": extracted_data, "missing": missing}, cause

    except Exception as e:
        logger.error(f"Erreur recherche ciblée: {e}")
        ctx.diagnostics.note("collecte.recherche_ciblee_echec", error=str(e))
        return None, f"recherche en echec : {e}"


def shorten_query(query: str, words: int) -> str:
    """Premiers mots d'une requete, sans operateurs ni guillemets ni doublons.

    "Commission europeenne interdiction neonicotinoides 2013 lobbying
    agriculture Europe 2013" -> "Commission europeenne interdiction
    neonicotinoides 2013 lobbying" pour words=6.
    """
    import re as _re

    plain = _re.sub(r"\b(?:filetype|site|inurl|intitle):\S+", "", query).replace('"', " ")
    kept: List[str] = []
    seen: set = set()
    for word in plain.split():
        key = word.lower()
        if key in seen:
            continue
        seen.add(key)
        kept.append(word)
        if len(kept) >= words:
            break
    return " ".join(kept)


async def section_research_phase(
    svc: StageServices,
    query: str,
    section_name: str,
    section_config: Dict,
    exploration_data: Dict,
    context: ExecutionContext,
) -> Dict[str, Any]:
    """
    PHASE 2.1: Recherches ciblées pour une section spécifique.

    Retourne sources et données brutes pour cette section.
    """
    logger.info(f"       🔍 Recherches pour section '{section_name}'")

    queries = section_search_queries(svc, query, section_name, section_config, context.config)
    search_query = " | ".join(queries)
    for q in queries:
        logger.info(f"       ↳ requête: '{q}'")

    # Nombre de sources selon profondeur, sauf plafond impose par l'API
    depth = section_config.get("depth", "moderate")
    max_sources = {
        "light": context.config.search_sources_light,
        "moderate": context.config.search_sources_moderate,
        "deep": context.config.search_sources_deep,
    }.get(depth, context.config.search_sources_moderate)
    # Plafond explicite de la requete (max_sources_per_section, V3-3).
    _override = context.config.max_sources_per_section
    if _override is not None and _override > 0:
        max_sources = _override

    # La langue n'est transmise aux moteurs que si le drapeau l'autorise
    language = context.search_language if context.config.search_language_from_query else "all"
    axis = section_config.get("source_axis")

    async def _gated(
        q: str, pool: int, engines: List[str], engines_axis: Optional[str]
    ) -> List[Any]:
        """Recherche, resultats sans rapport avec la requete ecartes (C96).
        Une liste videe par le filtre declenche les replis ci-dessous."""
        found = await search_descending(
            svc.search_client,
            q,
            engines,
            lambda: cascade_engines(svc, q, axis=engines_axis, ctx=context),
            max_results=pool,
            language=language,
        )
        if not context.config.search_relevance_gate:
            return list(found or [])
        from app.research.stages.relevance import keep_relevant

        kept, dropped = keep_relevant(q, found)
        if dropped:
            context.diagnostics.note(
                "collecte.resultats_hors_sujet", section=section_name, query=q,
                ecartes=dropped, gardes=len(kept),
            )
        return kept

    async def _search_one(q: str) -> List[Any]:
        engines = await cascade_engines(svc, q, axis=axis, ctx=context)
        pool = search_pool_size(svc, max_sources, context)
        found = await _gated(q, pool, engines, axis)

        # Repli si un operateur de recherche n'a rien donne.
        #
        # Un dork (filetype:, site:, "expression") restreint fortement :
        # si la source ciblee n'a rien sur le sujet, la requete rend zero
        # alors que les memes mots-cles sans operateur auraient trouve.
        # Le benefice du ciblage ne doit pas se payer d'une section vide.
        if not found and any(op in q for op in SEARCH_OPERATORS):
            import re as _re_op

            _plain = _re_op.sub(r"\b(?:filetype|site|inurl|intitle):\S+", "", q)
            _plain = _plain.replace('"', "").strip()
            _plain = " ".join(_plain.split())
            if _plain and _plain != q:
                logger.info(f"       ↩️  opérateur infructueux, repli sans dork : '{_plain[:60]}'")
                context.diagnostics.note(
                    "collecte.repli_sans_operateur", section=section_name, query=q
                )
                found = await _gated(_plain, pool, engines, axis)

        # Repli si la requete ne rend toujours rien : d'abord la cascade
        # complete (tous les axes), puis la requete raccourcie a ses premiers
        # mots. Un axe mal choisi par le plan ou des moteurs indisponibles ne
        # doivent pas laisser la section sans source (voir PipelineConfig).
        if not found and context.config.search_zero_result_fallback:
            wide = await cascade_engines(svc, q, axis=None, ctx=context)
            if engines and wide != engines:
                logger.info(f"       ↪ aucun résultat sur l'axe '{axis}', cascade complète")
                context.diagnostics.note(
                    "collecte.repli_cascade_complete", section=section_name, query=q, axe=axis
                )
                found = await _gated(q, pool, wide, None)
            if not found:
                short = shorten_query(q, context.config.search_fallback_query_words)
                if short and short != q:
                    logger.info(f"       ↪ aucun résultat, requête raccourcie : '{short}'")
                    context.diagnostics.note(
                        "collecte.repli_requete_courte", section=section_name, query=q, courte=short
                    )
                    found = await _gated(short, pool, wide, None)
        return list(found or [])

    try:
        per_query: List[List[Any]] = []
        last_error: Optional[Exception] = None
        for q in queries:
            try:
                per_query.append(await _search_one(q))
            except Exception as term_error:
                last_error = term_error
                if len(queries) == 1:
                    raise
                logger.warning(f"       ⚠️ Recherche échouée pour '{q}': {term_error}")
                context.diagnostics.note(
                    "collecte.recherche_terme_echec",
                    section=section_name,
                    query=q,
                    error=str(term_error),
                )
        if not per_query and last_error is not None:
            raise last_error

        # Fusion par alternance (un resultat de chaque terme tour a tour),
        # dedoublonnee par URL : chaque terme garde sa part des places.
        search_results: List[Any] = []
        seen_urls: set = set()
        for rank in range(max((len(r) for r in per_query), default=0)):
            for results in per_query:
                if rank < len(results) and results[rank].url not in seen_urls:
                    seen_urls.add(results[rank].url)
                    search_results.append(results[rank])

        sources = []
        reserve: List[Dict[str, Any]] = []
        if search_results:
            sources = [
                {
                    "url": r.url,
                    "title": r.title,
                    "snippet": r.content[: context.config.search_snippet_chars]
                    if r.content
                    else "",
                    # Moteur d'origine : SearXNG l'expose sur chaque
                    # resultat ; sans lui, impossible de savoir quels
                    # moteurs alimentent reellement un rapport ni de
                    # detecter qu'un moteur ne repond plus.
                    "engine": getattr(r, "engine", "") or "",
                }
                for r in search_results
            ]

            # Le filtre de domaines precede la troncature : sinon des
            # resultats exclus occupent les places demandees (C35).
            # La suite sert de reserve aux pages en echec (stages/extract).
            kept = filter_by_constraints(sources, context)
            sources, reserve = kept[:max_sources], kept[max_sources : 2 * max_sources]

            # Tracker la recherche
            context.add_step(
                "searxng",
                f"search_for_{section_name}",
                search_query,
                {"results_count": len(sources), "urls": [s["url"] for s in sources]},
                True,
            )
        else:
            context.add_step("searxng", f"search_for_{section_name}", search_query, None, False)

        return {"sources": sources, "reserve": reserve, "query_used": search_query}

    except Exception as e:
        logger.error(f"       ❌ Erreur recherche section: {e}")
        context.diagnostics.note(
            "collecte.recherche_section_echec", section=section_name, error=str(e)
        )
        context.add_step("searxng", f"search_for_{section_name}", search_query, str(e), False)
        return {"sources": [], "reserve": [], "query_used": search_query}
