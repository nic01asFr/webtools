"""Choix des passages d'une source les plus proches d'une question (sans LLM)."""

import re
import unicodedata

from app.utils.chunking import document_to_chunk_items, split_into_chunks

# Budget par source quand la selection globale de passages est inactive
# (defaut). Les 2 000 premiers caracteres seuls faisaient repondre « les
# sources ne permettent pas de repondre » : run du 14/11/2026, q13, la valeur
# demandee (1,1 degre) etait au caractere 4 381 de la page du Shift Project.
# Chaque source donne desormais son debut (date, contexte) puis ses passages
# les plus proches de la question, dans l'ordre du document.
QUICK_HEAD_CHARS = 1000
QUICK_SOURCE_CHARS = 4000
_WORD_RE = re.compile(r"\w{3,}", re.UNICODE)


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
