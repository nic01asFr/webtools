"""
Lecture HTTP d'une page : une requete, avant tout usage du navigateur.

La reponse dit ce qu'est la ressource (PDF, page HTML, flux, binaire) et sert
aux paliers suivants : ni requete HEAD, ni second telechargement.
"""

import asyncio
import logging
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

from app.utils.url_safety import Resolver, safe_request_hooks

logger = logging.getLogger(__name__)

HONEST_UA = "WebtoolsBot/1.0 (+https://github.com/nic01asFr/webtools; veille documentaire automatisee)"

# Au-dela, on refuse de charger en memoire (les PDF d'urbanisme peuvent
# peser des dizaines de Mo ; 40 Mo couvre largement les cas legitimes).
MAX_PDF_BYTES = 40 * 1024 * 1024
MAX_TEXT_BYTES = 10 * 1024 * 1024

# Delai sans aucun octet recu. Un document PDF peut etre produit a la demande.
READ_TIMEOUT_SECONDS = 12.0
PDF_READ_TIMEOUT_SECONDS = 30.0
CONNECT_TIMEOUT_SECONDS = 8.0

_TEXT_TYPES = ("text/", "application/xhtml", "application/xml", "application/rss", "application/atom")
# Types qui ne disent rien du contenu : la signature du fichier tranche.
_VAGUE_TYPES = ("", "application/octet-stream", "binary/octet-stream", "application/download")


def has_pdf_signature(data: bytes) -> bool:
    """La norme admet l'en-tete n'importe ou dans les 1 024 premiers octets."""
    head = data[:1024]
    return b"%PDF-" in head and not head.lstrip().startswith(b"<")


def looks_like_pdf(url: str, content_type: str | None = None) -> bool:
    """Detecte un PDF par l'en-tete HTTP (fiable) ou l'extension (indicatif)."""
    if content_type and "application/pdf" in content_type.lower():
        return True
    try:
        return urlparse(url).path.lower().endswith(".pdf")
    except ValueError:  # URL mal formee
        return False


@dataclass(slots=True)
class FetchedPage:
    """Reponse HTTP lue, ou raison pour laquelle elle ne l'a pas ete."""

    url: str
    status: int | None = None
    content_type: str = ""
    data: bytes = b""
    error: str | None = None  # panne reseau
    unreachable: bool = False  # aucune connexion : le navigateur n'en aurait pas non plus
    oversize_bytes: int | None = None  # taille recue ou annoncee, au-dela de la limite

    @property
    def expected_pdf(self) -> bool:
        """Annonce comme PDF, par son type ou par son adresse."""
        return looks_like_pdf(self.url, self.content_type)

    @property
    def is_pdf(self) -> bool:
        """PDF confirme par sa signature : une page d'erreur HTML servie avec
        un type menteur ne passe pas."""
        return has_pdf_signature(self.data)

    @property
    def is_text(self) -> bool:
        return bool(self.data) and not self.is_pdf


async def fetch_page(
    url: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    resolver: Resolver | None = None,
    max_pdf_bytes: int = MAX_PDF_BYTES,
    text_budget_s: float | None = None,
) -> FetchedPage:
    """
    Telecharge `url` si c'est un texte ou un PDF ; le corps d'un binaire ou
    d'une reponse en erreur n'est pas lu. Une panne reseau est rendue dans
    `error`.

    `text_budget_s` : duree maximale, levee si la ressource est un PDF, que le
    navigateur ne saurait pas lire a la place de ce palier.

    Leve UnsafeURLError si l'URL ou une redirection vise une adresse interne.
    `transport` et `resolver` sont injectables pour tester sans reseau.
    """
    page = FetchedPage(url=url)
    read_timeout = PDF_READ_TIMEOUT_SECONDS if looks_like_pdf(url) else READ_TIMEOUT_SECONDS
    try:
        async with (
            asyncio.timeout(text_budget_s) as limit,
            httpx.AsyncClient(
                follow_redirects=True,
                timeout=httpx.Timeout(read_timeout, connect=CONNECT_TIMEOUT_SECONDS),
                headers={"User-Agent": HONEST_UA, "Accept-Language": "fr,en;q=0.7"},
                transport=transport,
                event_hooks=safe_request_hooks(resolver),
            ) as client,
            client.stream("GET", url) as response,
        ):
            page.status = response.status_code
            page.content_type = response.headers.get("content-type", "").lower()
            if page.expected_pdf:
                limit.reschedule(None)
            if response.status_code < 400:
                await _read_body(page, response, max_pdf_bytes)
    except httpx.InvalidURL as e:
        page.error = f"URL mal formee: {e}"
    except TimeoutError:
        page.data = b""
        page.error = f"delai de lecture depasse ({text_budget_s:g} s)"
        logger.info(f"Lecture HTTP trop lente pour {url}")
    except httpx.HTTPError as e:
        page.data = b""
        page.unreachable = isinstance(e, httpx.ConnectTimeout)
        page.error = f"{type(e).__name__}: {e}"
        logger.info(f"Lecture HTTP en echec pour {url}: {page.error}")
    return page


async def _read_body(page: FetchedPage, response: httpx.Response, max_pdf_bytes: int) -> None:
    kind = page.content_type.split(";")[0].strip()
    pdf = page.expected_pdf
    if not (pdf or kind.startswith(_TEXT_TYPES) or kind in _VAGUE_TYPES):
        return
    limit = max_pdf_bytes if pdf else MAX_TEXT_BYTES
    declared = response.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit and (pdf or kind not in _VAGUE_TYPES):
        page.oversize_bytes = int(declared)
        return
    chunks: list[bytes] = []
    received = 0
    async for chunk in response.aiter_bytes():
        if not chunks and kind in _VAGUE_TYPES:
            if has_pdf_signature(chunk):
                limit = max_pdf_bytes
            elif kind and not pdf:
                return  # binaire quelconque
        received += len(chunk)
        if received > limit:
            page.oversize_bytes = received
            return
        chunks.append(chunk)
    page.data = b"".join(chunks)
