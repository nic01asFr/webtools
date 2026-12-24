"""
Extracteur PDF - palier dedie, avant tout usage de navigateur.

Un PDF n'est pas une page web : le rendu navigateur en produit une page
blanche (constate en usage reel sur des documents d'urbanisme). Le texte est
lu dans le fichier telecharge par le palier HTTP.
"""

import asyncio
import logging
import re
import threading
import time
from collections.abc import Callable
from io import BytesIO
from typing import Any
from urllib.parse import urlparse

from app.api.models import WebResult
from app.extractors.http_fetcher import FetchedPage

logger = logging.getLogger(__name__)

# Un PDF de plusieurs centaines de pages produirait un texte ingerable en
# aval (prompts LLM). On plafonne au nombre de pages reellement utile.
MAX_PAGES = 120

# Marge entre la fin de l'analyse et l'echeance de l'appelant (budget
# d'extraction du gestionnaire) : l'analyse rend son texte partiel AVANT que
# l'appelant n'abandonne, sinon tout est jete et le thread continue seul.
PARSE_MARGIN_RATIO = 0.1
PARSE_MARGIN_MIN_SECONDS = 0.5


# PDFium n'est pas utilisable depuis plusieurs threads a la fois : un document
# apres l'autre dans tout le processus (quelques dixiemes de seconde chacun).
_pdfium_lock = threading.Lock()

# Cesure de fin de ligne telle que PDFium la rend (U+0002, U+FFFE selon la version).
_HYPHEN = re.compile("(.?)[\x02\ufffe]\\n?(.?)")


def clean_page_text(text: str) -> str:
    """Fins de ligne normalisees et mots coupes en fin de ligne reconstitues.

    Entre deux chiffres le trait d'union est garde : "2019-2020" ne doit pas
    devenir "20192020".
    """

    def join(match: re.Match[str]) -> str:
        before, after = match.groups()
        return f"{before}{'-' if before.isdigit() or after.isdigit() else ''}{after}"

    return _HYPHEN.sub(join, text.replace("\r\n", "\n").replace("\r", "\n"))


def _read_with_pdfium(data: bytes, expired: Callable[[], bool]) -> tuple[str, int, int]:
    """Rend (texte, pages du document, pages lues). Appelant : tient _pdfium_lock."""
    import pypdfium2

    document = pypdfium2.PdfDocument(data)
    try:
        total = len(document)
        parts: list[str] = []
        for index in range(min(total, MAX_PAGES)):
            if expired():
                break
            page = document[index]
            try:
                textpage = page.get_textpage()
                try:
                    parts.append(clean_page_text(textpage.get_text_bounded()))
                finally:
                    textpage.close()
            finally:
                page.close()
        return "\n\n".join(p for p in parts if p.strip()), total, len(parts)
    finally:
        document.close()


class PdfExtractor:
    """Extrait le texte d'un PDF deja telecharge, sans navigateur."""

    async def extract_page(
        self, page: FetchedPage, *, budget_s: float | None = None
    ) -> WebResult | None:
        """
        Retourne None si la ressource n'est pas un PDF (l'appelant passe alors
        au palier suivant), un WebResult sinon (succes ou erreur explicite).
        Une URL reconnue comme PDF dont le telechargement a echoue donne une
        erreur explicite : les paliers suivants ne feraient que masquer
        l'echec.

        `budget_s` : temps accorde par l'appelant ; l'analyse s'arrete entre
        deux pages avant son terme et rend le texte partiel, marque tronque.
        """
        url, data = page.url, page.data
        if not page.is_pdf:
            if not page.expected_pdf:
                return None
            if page.status is not None and page.status >= 400:
                return WebResult.from_error(
                    url=url,
                    error_message=f"Telechargement du PDF refuse (HTTP {page.status})",
                )
            if page.oversize_bytes is not None:
                return WebResult.from_error(
                    url=url,
                    error_message=(
                        f"PDF trop volumineux ({page.oversize_bytes // (1024*1024)} Mo "
                        "recus ou annonces)"
                    ),
                )
            if page.error:
                return WebResult.from_error(
                    url=url, error_message=f"Echec du telechargement du PDF: {page.error}"
                )
            logger.info(f"Contenu annonce PDF mais signature absente: {url}")
            return None

        parse_deadline: float | None = None
        if budget_s is not None:
            margin = max(PARSE_MARGIN_MIN_SECONDS, budget_s * PARSE_MARGIN_RATIO)
            parse_deadline = time.monotonic() + budget_s - margin

        # Parsing : CPU pur, hors de la boucle d'evenements.
        text, method, total_pages, used_pages = await asyncio.to_thread(
            self._parse, data, parse_deadline
        )
        # Arret par l'echeance : moins de pages lues que le plafond n'en permet.
        interrupted = used_pages < min(total_pages, MAX_PAGES)
        if interrupted:
            logger.warning(
                f"Analyse PDF interrompue par le budget d'extraction : "
                f"{used_pages} pages lues sur {total_pages} : {url}"
            )

        if interrupted and not text.strip():
            return WebResult.from_error(
                url=url,
                error_message="Analyse du PDF interrompue par le budget d'extraction avant toute page lue",
            )
        if not text or len(text.strip()) < 50:
            return WebResult.from_error(
                url=url,
                error_message="PDF lu mais sans texte exploitable (probablement scanne - un OCR serait necessaire)"
            )

        title = urlparse(url).path.split("/")[-1] or "Document PDF"
        logger.info(f"Extraction PDF reussie ({method}): {len(text)} caracteres")

        metadata: dict[str, Any] = {
            "extraction_method": f"pdf_direct_{method}",
            "content_length": len(text),
            "size_bytes": len(data),
            "pages_total": total_pages,
            "pages_extracted": used_pages,
            "truncated": total_pages > used_pages,
        }
        if interrupted:
            metadata["truncated_reason"] = "budget"
        elif total_pages > used_pages:
            metadata["truncated_reason"] = "max_pages"
            logger.warning(f"PDF tronque a {used_pages} pages sur {total_pages}: {url}")

        return WebResult(
            success=True,
            url=url,
            content_type="pdf",
            title=title,
            content=text.strip(),
            metadata=metadata,
        )

    def _parse(self, data: bytes, deadline: float | None = None) -> tuple[str, str, int, int]:
        """Retourne (texte, methode, pages du document, pages lues).

        `deadline` (horloge time.monotonic) : la lecture s'arrete entre deux
        pages une fois l'echeance passee ; pages lues < plafond le signale.
        """

        def expired() -> bool:
            return deadline is not None and time.monotonic() >= deadline

        # PDFium d'abord, pypdf en repli (plus tolerant aux PDF malformes).
        # Mesure du 24/12/2026 sur 7 PDF des journaux de production, contre
        # pdfplumber qu'il remplace : 2 a 23 fois plus rapide (120 pages : 0,4 s
        # contre 9,8 s), 19 Mo contre 586, et les mots colles de l'un
        # d'eux (2 333 mots lus contre 8 195) sont separes.
        try:
            with _pdfium_lock:
                text, total, used = _read_with_pdfium(data, expired)
            # Echeance atteinte : pas de second passage par pypdf.
            if text.strip() or expired():
                return text, "pdfium", total, used
        except Exception as e:
            logger.warning(f"PDFium a echoue, repli sur pypdf: {e}")

        try:
            from pypdf import PdfReader
            reader = PdfReader(BytesIO(data))
            total = len(reader.pages)
            parts = []
            for page in reader.pages[:MAX_PAGES]:
                if expired():
                    break
                parts.append(page.extract_text() or "")
            return "\n\n".join(p for p in parts if p.strip()), "pypdf", total, len(parts)
        except Exception as e:
            logger.error(f"pypdf a echoue aussi: {e}")
            return "", "none", 0, 0
