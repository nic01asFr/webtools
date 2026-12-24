"""
Extraction par le navigateur : pages dont le contenu depend de JavaScript, ou
que leur site ne sert pas a un client HTTP.
"""

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout

from app.api.models import WebResult
from app.core.browser.playwright_manager import ensure_playwright_installed, install_ssrf_route
from app.core.browser.shared_browser import shared_browser
from app.extractors.static_extractor import MIN_STATIC_CHARS, parse_html
from app.utils.block_page import block_reason
from app.utils.url_safety import Resolver

from .base import BaseExtractor

logger = logging.getLogger(__name__)

# Fabrique de page : page_factory() -> gestionnaire de contexte asynchrone qui
# rend une page Playwright (ou un double de test).
PageFactory = Callable[[], Any]
_playwright_page: PageFactory = shared_browser.page

# Attente du contenu : la page est lue des que son texte visible ne change
# plus. Une pause fixe de 2 s etait trop longue pour une page deja complete et
# trop courte pour une application lente.
POLL_MS = 250
SETTLED_MS = 500  # texte suffisant et stable
SHORT_SETTLED_MS = 2500  # texte court et stable : page breve, ou message d'attente
MAX_WAIT_MS = 5000
_TEXT_LENGTH_JS = "document.body ? document.body.innerText.length : 0"


async def _text_length(page: Any) -> int:
    """Longueur du texte visible ; 0 pendant une navigation. Certains sites
    (EUR-Lex) servent d'abord une page dont le script recharge l'adresse."""
    try:
        return await page.evaluate(_TEXT_LENGTH_JS)
    except PlaywrightError:
        return 0


async def wait_for_content(page: Any) -> None:
    """Attend que le texte visible soit stable, MAX_WAIT_MS au plus."""
    length = await _text_length(page)
    stable = waited = 0
    while waited < MAX_WAIT_MS:
        await page.wait_for_timeout(POLL_MS)
        waited += POLL_MS
        current = await _text_length(page)
        stable = stable + POLL_MS if current == length else 0
        length = current
        if stable >= (SETTLED_MS if length >= MIN_STATIC_CHARS else SHORT_SETTLED_MS) and length:
            return


async def _read(page: Any) -> tuple[str, str]:
    """HTML et titre ; une seconde lecture si la page naviguait a la premiere."""
    try:
        return await page.content(), await page.title()
    except PlaywrightError:
        await page.wait_for_timeout(SETTLED_MS)
        return await page.content(), await page.title()


class DirectExtractor(BaseExtractor):
    """Lit une page avec Chromium, sans LLM."""

    async def extract(
        self,
        url: str,
        options: dict[str, Any] | None = None,
        *,
        page_factory: PageFactory | None = None,
        resolver: Resolver | None = None,
    ) -> WebResult:
        """
        Args:
            url: URL à extraire
            options: `timeout`, en secondes
            page_factory: fabrique de page injectable (tests) ; par defaut,
                le navigateur partage du processus
            resolver: resolveur DNS injectable pour la garde SSRF (tests)
        """
        if page_factory is None:
            if not await ensure_playwright_installed():
                return WebResult.from_error(
                    url=url,
                    error_message="Playwright n'est pas disponible"
                )
            page_factory = _playwright_page

        timeout = (options or {}).get("timeout", 45) * 1000  # millisecondes

        blocked: list[str] = []
        try:
            async with page_factory() as page:
                # Filtre SSRF sur toutes les requetes de la page : navigation,
                # redirections et sous-ressources.
                blocked = await install_ssrf_route(page, resolver)

                logger.info(f"Navigation vers {url}")
                response = await page.goto(url, timeout=timeout, wait_until="domcontentloaded")

                # Une page d'erreur HTTP n'est pas un contenu.
                status = getattr(response, "status", None) if response is not None else None
                if isinstance(status, int) and status >= 400:
                    return WebResult.from_error(
                        url=url,
                        error_message=f"Erreur HTTP {status} lors de l'accès à l'URL"
                    )

                await wait_for_content(page)
                page_html, page_title = await _read(page)

        except PlaywrightTimeout:
            logger.error(f"Timeout lors de l'extraction de {url}")
            return WebResult.from_error(
                url=url,
                error_message=f"Timeout lors de l'accès à l'URL (> {timeout:.0f}ms)"
            )

        except Exception as e:
            if blocked:
                logger.warning(f"Navigation refusee pour {url}: requete bloquee {blocked[0]}")
                return WebResult.from_error(
                    url=url,
                    error_message=f"L'URL cible une ressource réseau interne ({blocked[0]})"
                )
            logger.error(f"Erreur lors de l'extraction directe de {url}: {e}")
            return WebResult.from_error(
                url=url,
                error_message=f"Erreur lors de l'extraction: {str(e)}"
            )

        # La place du navigateur est rendue avant l'analyse du HTML.
        try:
            parsed = await asyncio.to_thread(parse_html, page_html, url)
        except Exception as e:  # noqa: BLE001 - page illisible : echec explicite
            logger.error(f"Analyse du HTML impossible pour {url}: {e}")
            return WebResult.from_error(url=url, error_message=f"Erreur lors de l'extraction: {e}")

        if len(parsed.content) < 100:
            return WebResult.from_error(
                url=url,
                error_message="Contenu extrait insuffisant (< 100 caractères)"
            )

        # Page de verification anti-robot : pas un contenu.
        reason = block_reason(parsed.content)
        if reason:
            return WebResult.from_error(
                url=url,
                error_message=f"Page de vérification anti-robot ({reason}), contenu non lu",
            )

        logger.info(f"Extraction directe (trafilatura) réussie: {len(parsed.content)} chars")
        metadata = {"extraction_method": "direct_playwright_trafilatura", **parsed.metadata}
        if isinstance(status, int):
            metadata["http_status"] = status
        return WebResult.from_success(
            url=url,
            content_type="webpage",
            title=parsed.title or page_title,
            content=parsed.content,
            metadata=metadata
        )
