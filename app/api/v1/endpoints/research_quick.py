"""
Endpoint de recherche rapide documentee (/research/quick).

Version legere de /research/deep : une recherche, quelques extractions,
une seule synthese avec citations - pas l'orchestration complete en 4 phases.
"""

import asyncio
import logging
import re
import time
import unicodedata

from fastapi import APIRouter, HTTPException, status

from app.api.models import (
    ExtractionOptions,
    QuickResearchDiscardedSource,
    QuickResearchRequest,
    QuickResearchResponse,
    QuickResearchSource,
)
from app.core.llm import get_llm_client
from app.core.llm.base import LLMClientError, LLMEmptyContentError, LLMTimeoutError
from app.manager import ExtractorManager
from app.services.search_service import SearchResult, searxng_client

logger = logging.getLogger(__name__)
router = APIRouter()

manager = ExtractorManager()

# Budget par source quand la selection globale de passages est inactive
# (defaut). Les 2 000 premiers caracteres seuls faisaient repondre « les
# sources ne permettent pas de repondre » : run du 14/11/2026, q13, la valeur
# demandee (1,1 degre) etait au caractere 4 381 de la page du Shift Project.
# Chaque source donne desormais son debut (date, contexte) puis ses passages
# les plus proches de la question, dans l'ordre du document.
SOURCE_HEAD_CHARS = 2000
QUICK_HEAD_CHARS = 1000
QUICK_SOURCE_CHARS = 4000
# Resultats demandes au moteur, en multiple du nombre de sources : le filtre
# de pertinence en ecarte une partie avant extraction.
QUICK_SEARCH_POOL_FACTOR = 2
# Echeances. Le serveur MCP abandonne une recherche rapide a 120 s : la reponse
# (ou l'erreur explicite) doit partir avant. Une page en retard sur
# QUICK_COLLECT_SECONDS est ecartee et signalee, la reponse se fait sans elle.
QUICK_PAGE_SECONDS = 30
QUICK_COLLECT_SECONDS = 40.0
QUICK_TOTAL_SECONDS = 110.0
QUICK_PARALLEL_PAGES = 5
_WORD_RE = re.compile(r"\w{3,}", re.UNICODE)

# Messages renvoyes au client : un par categorie, le detail va dans les journaux.
MSG_SEARCH_DOWN = "Moteur de recherche indisponible"
MSG_LLM_EMPTY = "Le modele de langage a rendu une reponse vide"
MSG_LLM_TIMEOUT = "Le modele de langage n'a pas repondu a temps"
MSG_LLM_ERROR = "Erreur du modele de langage"
MSG_INTERNAL = "Erreur interne lors de la recherche rapide"


def _tokens(text: str) -> set[str]:
    """Mots de 3 lettres ou plus, en minuscules et sans accents."""
    folded = unicodedata.normalize("NFKD", text.lower())
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    return set(_WORD_RE.findall(folded))


def select_passages(query: str, documents: list[dict], budget_chars: int) -> list[str]:
    """
    Rend, pour chaque document, le texte forme de ses passages les plus
    pertinents pour la question (recouvrement lexical), dans l'ordre du
    document, dans la limite d'un budget total de caracteres.

    documents : liste de dicts {title, url, content}. Le resultat suit le meme
    ordre ; un document sans passage retenu rend une chaine vide.
    """
    from app.utils.chunking import document_to_chunk_items

    query_tokens = _tokens(query)
    candidates: list[tuple[float, int, int, str]] = []
    for doc_index, doc in enumerate(documents):
        items = document_to_chunk_items(doc["url"], doc["title"], doc["content"])
        for item in items:
            overlap = len(query_tokens & _tokens(item["content"]))
            score = overlap / len(query_tokens) if query_tokens else 0.0
            candidates.append((score, doc_index, item["metadata"]["chunk_index"], item["content"]))

    # Meilleur score d'abord ; a score egal, ordre du document puis du passage.
    candidates.sort(key=lambda c: (-c[0], c[1], c[2]))
    kept: dict[int, list[tuple[int, str]]] = {}
    used = 0
    for _score, doc_index, chunk_index, text in candidates:
        if used + len(text) > budget_chars and used > 0:
            continue
        kept.setdefault(doc_index, []).append((chunk_index, text))
        used += len(text)

    return [
        "\n[...]\n".join(text for _i, text in sorted(kept.get(i, [])))
        for i in range(len(documents))
    ]


def source_text(query: str, content: str, head_chars: int = QUICK_HEAD_CHARS,
                budget_chars: int = QUICK_SOURCE_CHARS) -> str:
    """Debut de la source puis ses passages les plus pertinents pour la question.

    Une source qui tient dans le budget est rendue entiere. Sinon : le debut
    (coupe a une fin de phrase ou de ligne), puis les passages du reste du
    document classes par recouvrement lexical avec la question, remis dans
    l'ordre du document et separes par "[...]". Aucun passage n'est coupe.
    """
    from app.utils.chunking import split_into_chunks

    content = (content or "").strip()
    if len(content) <= budget_chars:
        return content
    head = content[:head_chars]
    cut = max(head.rfind(". "), head.rfind("\n"))
    if cut > head_chars // 2:
        head = head[: cut + 1]
    rest = content[len(head):]
    query_tokens = _tokens(query)
    chunks = split_into_chunks(rest, chunk_chars=1000)
    ranked = sorted(
        range(len(chunks)),
        key=lambda i: (-len(query_tokens & _tokens(chunks[i])), i),
    )
    used = len(head)
    kept: list[int] = []
    for i in ranked:
        if used + len(chunks[i]) + 7 > budget_chars:
            continue
        kept.append(i)
        used += len(chunks[i]) + 7
    parts = [head.rstrip()] + [chunks[i] for i in sorted(kept)]
    return "\n[...]\n".join(parts)


def _quick_relevance_gate() -> bool:
    from app.research.pipeline_config import PipelineConfig

    return PipelineConfig.from_env().search_relevance_gate


def _quick_uses_chunk_selection() -> bool:
    from app.research.pipeline_config import PipelineConfig

    return PipelineConfig.from_env().quick_uses_chunk_selection


def _quick_verify_answer() -> bool:
    from app.research.pipeline_config import PipelineConfig

    return PipelineConfig.from_env().quick_verify_answer


async def _collect_sources(
    candidates: list[SearchResult], wanted: int, budget_s: float
) -> tuple[list[dict], list[QuickResearchDiscardedSource], int]:
    """Extrait `wanted` sources en parallele, dans la limite de `budget_s`.

    Une source en echec est remplacee par le resultat suivant. Rend (sources
    extraites dans l'ordre des resultats, sources ecartees, nombre tente).
    """
    extracted: dict[int, dict] = {}
    discarded: dict[int, str] = {}
    running: dict[asyncio.Task, int] = {}
    deadline = time.monotonic() + budget_s
    started = 0

    async def _extract(result: SearchResult) -> dict | str:
        """Source extraite, ou raison de l'ecart."""
        try:
            page = await manager.extract(
                url=result.url, extraction_type="general",
                options=ExtractionOptions(timeout=QUICK_PAGE_SECONDS),
            )
        except Exception as exc:  # noqa: BLE001 - une page en panne n'arrete pas les autres
            logger.warning("Extraction echouee pour %s: %s", result.url, exc)
            return "extraction_echouee"
        if not page.success:
            logger.warning("Extraction sans succes pour %s: %s", result.url, page.error)
            return "extraction_echouee"
        if not page.content:
            return "contenu_vide"
        return {
            "title": result.title, "url": result.url, "content": page.content,
            "score": getattr(result, "score", 0.0),
        }

    try:
        while True:
            while (
                started < len(candidates)
                and len(extracted) + len(running) < wanted
                and len(running) < QUICK_PARALLEL_PAGES
            ):
                running[asyncio.create_task(_extract(candidates[started]))] = started
                started += 1
            remaining = deadline - time.monotonic()
            if not running or remaining <= 0:
                break
            done, _ = await asyncio.wait(
                running, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                rank, outcome = running.pop(task), task.result()
                if isinstance(outcome, str):
                    discarded[rank] = outcome
                else:
                    extracted[rank] = outcome
        for rank in running.values():
            logger.warning("Extraction trop lente, page ecartee : %s", candidates[rank].url)
            discarded[rank] = "delai_depasse"
    finally:
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)

    return (
        [extracted[rank] for rank in sorted(extracted)],
        [
            QuickResearchDiscardedSource(url=candidates[rank].url, reason=discarded[rank])
            for rank in sorted(discarded)
        ],
        started,
    )


async def _verify_and_correct(
    llm_client, messages: list, answer: str, sources: list[tuple[str, str]]
) -> tuple[str, dict]:
    """Verifie chaque phrase contre ses sources ; reecrit une fois si une
    phrase est fautive. Rend (reponse, bilan). Un echec de la verification
    garde la reponse et le signale, sans faire echouer la requete."""
    from app.research.answer_check import FAULTY, check_answer, correction_request

    try:
        verdicts = await check_answer(llm_client, answer, sources)
    except Exception as exc:  # noqa: BLE001 - la reponse non verifiee reste utilisable
        logger.warning("Recherche rapide : verification impossible (%s)", exc)
        return answer, {"verifiee": False, "erreur": type(exc).__name__}
    faulty = [v for v in verdicts if v.verdict in FAULTY]
    report: dict = {
        "verifiee": True,
        "phrases": len(verdicts),
        "fautives": [{"phrase": v.sentence, "verdict": v.verdict, "probleme": v.problem} for v in faulty],
        "reecrite": False,
    }
    if not faulty:
        return answer, report
    try:
        corrected = await llm_client.generate(messages=messages + [
            {"role": "assistant", "content": answer},
            {"role": "user", "content": correction_request(faulty)},
        ])
    except Exception as exc:  # noqa: BLE001 - garder la premiere reponse, signalee fautive
        logger.warning("Recherche rapide : reecriture impossible (%s)", exc)
        report["erreur"] = type(exc).__name__
        return answer, report
    if corrected and corrected.strip():
        report["reecrite"] = True
        return corrected.strip(), report
    return answer, report


@router.post("/research/quick", response_model=QuickResearchResponse, summary="Reponse rapide documentee")
async def research_quick(request: QuickResearchRequest) -> QuickResearchResponse:
    """
    Recherche une question factuelle : trouve des sources via SearXNG,
    extrait leur contenu (chaine RSS -> direct -> LLM leger -> agent, deja
    durcie), puis synthetise une reponse courte avec citations.

    La reponse dit combien de sources ont ete tentees, extraites et ecartees.
    Un modele qui ne repond rien ou une panne du moteur donnent une erreur
    HTTP (502 ou 504), pas une reponse vide en succes.
    """
    deadline = time.monotonic() + QUICK_TOTAL_SECONDS

    def remaining() -> float:
        return max(0.0, deadline - time.monotonic())

    try:
        try:
            search_results = await searxng_client.search(
                query=request.query,
                max_results=request.max_sources * QUICK_SEARCH_POOL_FACTOR,
            )
        except Exception:
            logger.exception("Recherche rapide : echec SearXNG pour '%s'", request.query)
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail=MSG_SEARCH_DOWN)

        if not search_results:
            return QuickResearchResponse.from_error(
                query=request.query, error_message="Aucune source trouvee"
            )

        llm_client = await get_llm_client()

        discarded: list[QuickResearchDiscardedSource] = []
        # Meme filtre que la recherche approfondie (C96) : le 14/11/2026, un
        # site de vacances et la page d'accueil de Carrefour occupaient des
        # places de source. Une liste entierement filtree est gardee telle
        # quelle : mieux vaut des sources douteuses, signalees, que rien.
        if _quick_relevance_gate():
            from app.research.stages.relevance import keep_relevant

            kept_results, dropped = keep_relevant(request.query, search_results)
            if dropped and kept_results:
                kept_urls = {r.url for r in kept_results}
                for r in search_results[: request.max_sources]:
                    if r.url not in kept_urls:
                        discarded.append(QuickResearchDiscardedSource(url=r.url, reason="hors_sujet"))
                search_results = kept_results
            elif dropped:
                logger.warning(
                    "Recherche rapide : tous les resultats semblent hors sujet pour '%s', gardes",
                    request.query,
                )

        extracted, failures, attempted = await _collect_sources(
            search_results, request.max_sources, min(QUICK_COLLECT_SECONDS, remaining())
        )
        discarded.extend(failures)

        if not extracted:
            return QuickResearchResponse.from_error(
                query=request.query, error_message="Aucune source exploitable",
                sources_attempted=attempted, discarded=discarded,
            )

        if _quick_uses_chunk_selection():
            texts = select_passages(
                request.query, extracted, budget_chars=SOURCE_HEAD_CHARS * len(extracted)
            )
        else:
            texts = [source_text(request.query, e["content"]) for e in extracted]

        context = "\n\n".join(
            f"[Source {i+1}: {e['title']}]\n{text}" for i, (e, text) in enumerate(zip(extracted, texts))
        )
        messages = [
            {"role": "system", "content": (
                "Tu reponds a une question factuelle en te basant UNIQUEMENT sur les "
                "sources fournies. Cite tes sources avec [1], [2] etc. Sois concis "
                "(quelques phrases). Si les sources ne permettent pas de repondre, dis-le."
            )},
            {"role": "user", "content": f"Question: {request.query}\n\nSources:\n{context}"}
        ]
        try:
            answer = await asyncio.wait_for(llm_client.generate(messages=messages), remaining())
        except LLMEmptyContentError:
            logger.error("Recherche rapide : reponse vide du modele pour '%s'", request.query)
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail=MSG_LLM_EMPTY)
        except (LLMTimeoutError, TimeoutError):
            logger.error("Recherche rapide : echeance du modele pour '%s'", request.query)
            raise HTTPException(status.HTTP_504_GATEWAY_TIMEOUT, detail=MSG_LLM_TIMEOUT)
        except LLMClientError:
            logger.exception("Recherche rapide : erreur du modele pour '%s'", request.query)
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail=MSG_LLM_ERROR)

        if not answer or not answer.strip():
            logger.error("Recherche rapide : reponse vide du modele pour '%s'", request.query)
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail=MSG_LLM_EMPTY)

        verification = None
        if _quick_verify_answer():
            try:
                answer, verification = await asyncio.wait_for(
                    _verify_and_correct(
                        llm_client, messages, answer,
                        [(e["title"], text) for e, text in zip(extracted, texts)],
                    ),
                    remaining(),
                )
            except TimeoutError:
                # Echeance de la requete : la reponse part, signalee non verifiee.
                logger.warning("Recherche rapide : verification interrompue par l'echeance")
                verification = {"verifiee": False, "erreur": "TimeoutError"}

        # La pertinence est le score du moteur de recherche, quand il existe.
        sources = [
            QuickResearchSource(
                title=e["title"], url=e["url"], relevance=e["score"] if e["score"] > 0 else None,
                content=text if request.include_source_content else None,
            )
            for e, text in zip(extracted, texts)
        ]
        return QuickResearchResponse(
            query=request.query, answer=answer, sources=sources,
            sources_attempted=attempted, sources_extracted=len(extracted),
            sources_discarded=len(discarded), discarded=discarded, success=True,
            verification=verification,
        )

    except HTTPException:
        raise
    except Exception:
        logger.exception("Erreur research_quick pour '%s'", request.query)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, detail=MSG_INTERNAL)
