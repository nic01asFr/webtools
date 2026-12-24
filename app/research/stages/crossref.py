"""Etape 2.3 : croisement des sources (corroboration inter-sections par embeddings)."""

import asyncio
import logging
from collections import Counter
from typing import Any, Dict, List

from app.research.context import ExecutionContext, extract_domain
from app.research.stages.services import StageServices
from app.research.vectors import pairs_within, unit


logger = logging.getLogger(__name__)


def _enrich(
    section_name: str,
    new_data: List[Dict],
    vectors: List[Any],
    sections: Dict[str, Dict],
    prior: List[Dict],
    low: float,
    high: float,
) -> tuple[List[Dict], List[Dict]]:
    """Passages enrichis de leurs croisements, et leurs entrees d'historique.

    Execute dans un fil : ne modifie ni le contexte ni ses arguments.
    """
    # Niveau 1 : meme URL reutilisee dans une autre section
    uses = {
        other: Counter(
            d.get("source") for d in content.get("raw_data", []) if isinstance(d, dict)
        )
        for other, content in sections.items()
        if other != section_name
    }
    enriched = []
    history = []
    for data_point, vec in zip(new_data, vectors):
        source = data_point.get("source")
        references = [
            {"section": other, "type": "meme_source", "note": "Même source utilisée"}
            for other, sources in uses.items()
            for _ in range(sources[source])
        ]
        enriched.append({**data_point, "cross_references": references})
        history.append(
            {
                "domain": extract_domain(data_point.get("source", "")),
                "section": section_name,
                # Norme 1 : la similarite est un simple produit scalaire.
                "embedding": unit(vec) if vec is not None and len(vec) else None,
            }
        )

    # Niveau 2 : corroboration semantique par une source independante
    # (domaine different, contenu similaire mais pas identique)
    offset = len(prior)
    indexed = [
        (position, entry)
        for position, entry in enumerate([*prior, *history])
        if entry["embedding"] is not None
    ]
    group_of: Dict[str, int] = {}
    groups = [group_of.setdefault(e["domain"], len(group_of)) for _, e in indexed]
    start = sum(1 for position, _ in indexed if position < offset)
    domains: List[set] = [set() for _ in enriched]
    for i, j, sim in pairs_within([e["embedding"] for _, e in indexed], groups, start, low, high):
        row = indexed[i][0] - offset
        other_entry = indexed[j][1]
        domains[row].add(other_entry["domain"])
        enriched[row]["cross_references"].append(
            {
                "section": other_entry["section"],
                "type": "corroboration_semantique",
                "note": f"Confirmé indépendamment par {other_entry['domain']} (similarité {sim:.2f})",
            }
        )
    for item, found in zip(enriched, domains):
        item["corroboration_count"] = len(found)
    return enriched, history


async def cross_reference_data(
    svc: StageServices, section_name: str, new_data: List[Dict], context: ExecutionContext
) -> List[Dict]:
    """
    PHASE 2.3: Croisement avec données existantes - a deux niveaux.

    1. Niveau source : meme URL deja citee ailleurs (signal faible -
       c'est la meme source, pas une confirmation independante).
    2. Niveau contenu : similarite semantique entre le contenu de CE
       chunk et des chunks precedents venant d'un DOMAINE DIFFERENT
       (signal fort - deux redactions independantes disent la meme
       chose = corroboration reelle). Une similarite extreme (>0.92)
       est au contraire suspecte (reprise verbatim d'un communique,
       pas une confirmation independante) et n'est pas comptee.
    """
    logger.info(f"       🔗 Croisement données pour '{section_name}'")

    CORROBORATION_MIN = context.config.corroboration_min_similarity
    CORROBORATION_MAX = (
        context.config.corroboration_max_similarity
    )  # au-dela : probable reprise verbatim, pas une vraie confirmation

    # Embeddings des nouveaux chunks, avec cache partage (evite un
    # recalcul si semantic_chunk_selection traite le meme contenu ensuite)
    vectors: List[Any] = [None] * len(new_data)
    if not svc.llm_client.supports_embeddings:
        if new_data:
            context.diagnostics.note(
                "selection.repli_mots_cles",
                etape="croisement",
                section=section_name,
                raison="embeddings non supportes",
            )
    elif new_data:
        try:
            from app.research.embedding_cache import embed_with_cache

            vectors = await embed_with_cache(
                svc.llm_client,
                context.embedding_cache,
                [dp.get("content", "") for dp in new_data],
            )
        except Exception as e:
            logger.warning(f"       Embeddings indisponibles pour le croisement semantique: {e}")
            context.diagnostics.note(
                "selection.repli_mots_cles",
                etape="croisement",
                section=section_name,
                raison=f"embeddings en erreur : {e}",
            )

    # Dans un fil : le calcul sur la boucle d'evenements figeait toutes les
    # requetes du service. L'historique n'est complete qu'au retour.
    enriched, history = await asyncio.to_thread(
        _enrich,
        section_name,
        new_data,
        vectors,
        context.final_content["sections"],
        list(context.all_extracted_chunks),
        CORROBORATION_MIN,
        CORROBORATION_MAX,
    )
    # Alimente l'historique global pour les corroborations futures
    context.all_extracted_chunks.extend(history)

    cross_ref_count = sum(1 for e in enriched if e.get("cross_references"))
    corroborated_count = sum(1 for e in enriched if e.get("corroboration_count", 0) > 0)
    if cross_ref_count > 0:
        logger.info(
            f"       → {cross_ref_count} données avec croisements, {corroborated_count} corroborées par une source indépendante"
        )

    return enriched
