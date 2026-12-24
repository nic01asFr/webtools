"""
Texte principal d'une page, a partir de son HTML.

`parse_html` sert au palier HTTP et au palier navigateur : meme nettoyage,
meme texte. `extract_static` decide si le HTML recu sans navigateur suffit.
"""

import asyncio
import codecs
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from app.api.models import WebResult
from app.extractors.http_fetcher import FetchedPage
from app.utils.block_page import block_reason

logger = logging.getLogger(__name__)

# En dessous, le contenu peut venir de JavaScript : la page est relue par le
# navigateur. Mesure du 24/12/2026 sur 40 pages des journaux de production :
# au-dessus de 500 caracteres, le texte HTTP couvrait au moins 99 % de celui
# du navigateur sur chacune des 26 pages lues des deux manieres ; 1 000 garde
# une marge.
MIN_STATIC_CHARS = 1000

# Statuts qui ne dependent pas du client : le navigateur n'y changerait rien,
# et insister apres un 429 aggraverait le refus.
FINAL_STATUSES = (404, 410, 429)

# Balises en ligne dont trafilatura 2.3 jette le texte. Mesure citecheck du
# 13/11/2026 : Wikipedia balise ses dates en <time>, et "Son lancement a lieu
# le 25 décembre 2021" devenait "Son lancement a lieu le au centre spatial",
# d'ou une reponse fausse ("les sources ne donnent pas la date").
_DROPPED_INLINE_TAGS = ("time", "output")

_CHARSET = re.compile(rb"""charset\s*=\s*["']?\s*([A-Za-z0-9_:.-]+)""", re.IGNORECASE)


_XML_DECLARATION = re.compile(r"^\s*<\?xml[^>]*\?>")


# lxml et trafilatura corrompent la memoire du processus quand plusieurs fils
# analysent des pages en meme temps (mesure du 24/12/2026 : 3 essais sur 4
# arretes net, "free(): invalid pointer"). Un seul fil, toujours le meme : une
# page prend 0,05 s en mediane, et la boucle d'evenements reste libre.
_html_thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="html")


def unwrap_dropped_inline(page_html: str) -> str:
    """Retire les balises que trafilatura supprime, en gardant leur texte."""
    import lxml.etree
    import lxml.html

    try:
        # lxml refuse un texte (deja decode) qui annonce un encodage : la page
        # XHTML gardait ses balises, et trafilatura jetait ses dates.
        tree = lxml.html.fromstring(_XML_DECLARATION.sub("", page_html, count=1))
    except (lxml.etree.ParserError, ValueError):
        return page_html
    lxml.etree.strip_tags(tree, *_DROPPED_INLINE_TAGS)
    return lxml.html.tostring(tree, encoding="unicode")


def decode_html(data: bytes, content_type: str = "") -> str:
    """Texte d'une page. L'UTF-8 valide prime sur l'encodage annonce : un
    texte accentue dans un autre encodage n'est presque jamais de l'UTF-8 valide."""
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    declared = [_CHARSET.search(content_type.encode()), _CHARSET.search(data[:4096])]
    for match in declared:
        if not match:
            continue
        name = match.group(1).decode().lower()
        # Comme les navigateurs : "iso-8859-1" designe en pratique windows-1252.
        name = "cp1252" if name in ("iso-8859-1", "latin1", "latin-1", "us-ascii") else name
        try:
            return data.decode(name, errors="replace" if name != "utf-8" else "strict")
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("cp1252", errors="replace")


@dataclass(slots=True)
class ParsedPage:
    """Texte principal et metadonnees d'une page."""

    content: str
    title: str | None
    metadata: dict[str, Any] = field(default_factory=dict)


def parse_html(page_html: str, url: str) -> ParsedPage:
    """Nettoyage par trafilatura : elimine navigation, publicite et pied de
    page. A appeler par `parse_page`, jamais directement depuis un fil."""
    import trafilatura

    content = trafilatura.extract(
        unwrap_dropped_inline(page_html), url=url, with_metadata=False,
        include_comments=False, include_tables=True
    ) or ""
    meta = trafilatura.extract_metadata(page_html)
    metadata: dict[str, Any] = {"content_length": len(content)}
    if meta:
        for source, target in (("author", "author"), ("date", "publish_date"), ("description", "description")):
            if value := getattr(meta, source, None):
                metadata[target] = value
    return ParsedPage(content, meta.title if meta else None, metadata)


async def parse_page(page_html: str | bytes, url: str, content_type: str = "") -> ParsedPage:
    """`parse_html` dans le fil reserve a l'analyse, une page a la fois."""

    def run() -> ParsedPage:
        text = decode_html(page_html, content_type) if isinstance(page_html, bytes) else page_html
        return parse_html(text, url)

    return await asyncio.get_running_loop().run_in_executor(_html_thread, run)


async def extract_static(page: FetchedPage) -> WebResult | None:
    """Resultat du palier HTTP, ou None si la page est a lire au navigateur."""
    if page.status in FINAL_STATUSES:
        return WebResult.from_error(
            url=page.url, error_message=f"Erreur HTTP {page.status} lors de l'accès à l'URL"
        )
    if not page.is_text or page.status is None or page.status >= 400:
        return None
    parsed = await parse_page(page.data, page.url, page.content_type)
    if len(parsed.content) < MIN_STATIC_CHARS or block_reason(parsed.content):
        logger.info(f"Texte HTTP insuffisant ({len(parsed.content)} car.), navigateur pour {page.url}")
        return None
    return WebResult.from_success(
        url=page.url,
        content_type="webpage",
        title=parsed.title or page.url,
        content=parsed.content,
        metadata={
            "extraction_method": "http_trafilatura",
            "http_status": page.status,
            **parsed.metadata,
        },
    )
