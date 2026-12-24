"""
Navigateur Chromium partage par tout le processus.

Un Chromium etait lance puis ferme pour chaque page, sans limite commune aux
requetes : huit recherches rapides simultanees ouvraient huit navigateurs.
Ici : un seul navigateur, un contexte isole par page (cookies et stockage ne
passent pas d'un site a l'autre), et un nombre de pages simultanees borne par
MAX_CONCURRENT_EXTRACTIONS.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from app.core.config import settings

logger = logging.getLogger(__name__)

Stop = Callable[[], Awaitable[None]]
# Rend (navigateur, arret de Playwright). Injectable pour les tests.
Launcher = Callable[[], Awaitable[tuple[Any, Stop]]]

# Chromium garde de la memoire au fil des pages : il est renouvele, et ferme
# quand il ne sert plus.
RECYCLE_AFTER_PAGES = 150
IDLE_SECONDS = 300.0

# Identite navigateur standard : ne change rien aux regles du service, jamais
# de CAPTCHA force, jamais de contenu de substitution si l'acces est refuse.
_CONTEXT_OPTIONS: dict[str, Any] = {
    "viewport": {"width": 1280, "height": 1080},
    "user_agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "locale": "fr-FR",
    "timezone_id": "Europe/Paris",
    # Leurs requetes echappent au filtre SSRF, pose sur la page.
    "service_workers": "block",
}


async def _launch_chromium() -> tuple[Any, Stop]:
    from playwright.async_api import async_playwright

    playwright = await async_playwright().start()
    try:
        browser = await playwright.chromium.launch(
            headless=True, args=["--disable-gpu", "--no-sandbox", "--disable-dev-shm-usage"]
        )
    except BaseException:
        await playwright.stop()
        raise
    return browser, playwright.stop


class _Instance:
    """Un navigateur lance, avec ses pages en cours."""

    def __init__(self, browser: Any, stop: Stop) -> None:
        self.browser = browser
        self.stop = stop
        self.active = 0
        self.served = 0

    async def shutdown(self) -> None:
        try:
            await self.browser.close()
        except Exception as e:  # noqa: BLE001 - deja ferme ou plante
            logger.debug("Fermeture de Chromium: %s", e)
        try:
            await self.stop()
        except Exception as e:  # noqa: BLE001
            logger.debug("Arret de Playwright: %s", e)


class SharedBrowser:
    """Fabrique de pages sur un navigateur unique, relance s'il tombe."""

    def __init__(
        self,
        max_pages: int | None = None,
        *,
        recycle_after: int = RECYCLE_AFTER_PAGES,
        idle_seconds: float = IDLE_SECONDS,
        launcher: Launcher | None = None,
    ) -> None:
        self._max_pages = max(1, max_pages or settings.max_concurrent_extractions)
        self._recycle_after = recycle_after
        self._idle_seconds = idle_seconds
        self._launcher = launcher or _launch_chromium
        self._bind(None)

    def _bind(self, loop: asyncio.AbstractEventLoop | None) -> None:
        """Playwright et les verrous appartiennent a une boucle d'evenements."""
        self._loop = loop
        self._slots = asyncio.Semaphore(self._max_pages)
        self._launch: asyncio.Task[_Instance] | None = None
        self._idle: asyncio.Task[None] | None = None

    async def _instance(self) -> _Instance:
        """Navigateur utilisable : celui en place, sinon un nouveau.

        Le lancement est une tache commune : l'appelant annule n'interrompt
        pas celui que les autres attendent.
        """
        launch = self._launch
        if launch is not None and launch.done():
            failed = launch.cancelled() or launch.exception() is not None
            if failed or not launch.result().browser.is_connected():
                if not failed:
                    logger.warning("Chromium n'est plus connecte, relance")
                    await launch.result().shutdown()
                if self._launch is launch:
                    self._launch = None
        if self._launch is None:
            self._launch = asyncio.create_task(self._start())
        return await asyncio.shield(self._launch)

    async def _start(self) -> _Instance:
        browser, stop = await self._launcher()
        logger.info("Chromium lance (%d pages simultanees au plus)", self._max_pages)
        instance = _Instance(browser, stop)
        # Arme des maintenant : si tous les appelants ont abandonne pendant le
        # lancement, aucune page ne le ferait et Chromium resterait ouvert.
        self._cancel_idle()
        self._idle = asyncio.create_task(self._close_when_idle(instance))
        return instance

    def _cancel_idle(self) -> None:
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None

    @asynccontextmanager
    async def page(self) -> AsyncIterator[Any]:
        """Page dans un contexte neuf, ferme a la sortie ; attend une place."""
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._bind(loop)
        async with self._slots:
            self._cancel_idle()
            instance = await self._instance()
            self._cancel_idle()  # arme par le lancement
            instance.active += 1
            instance.served += 1
            try:
                context = await instance.browser.new_context(**_CONTEXT_OPTIONS)
                try:
                    yield await context.new_page()
                finally:
                    await context.close()
            finally:
                instance.active -= 1
                await self._after_page(instance)

    async def _after_page(self, instance: _Instance) -> None:
        launch = self._launch
        current = launch is not None and launch.done() and not launch.cancelled() and (
            launch.exception() is None and launch.result() is instance
        )
        if current and instance.served >= self._recycle_after:
            self._launch = None  # les pages suivantes iront au prochain navigateur
            current = False
        if instance.active:
            return
        if not current:
            await instance.shutdown()
        else:
            self._cancel_idle()
            self._idle = asyncio.create_task(self._close_when_idle(instance))

    async def _close_when_idle(self, instance: _Instance) -> None:
        await asyncio.sleep(self._idle_seconds)
        self._idle = None
        self._launch = None
        logger.info("Chromium ferme apres %g s d'inactivite", self._idle_seconds)
        await instance.shutdown()

    async def close(self) -> None:
        """Ferme le navigateur (arret du service)."""
        launch = self._launch
        self._launch = None
        self._cancel_idle()
        if launch is None or self._loop is not asyncio.get_running_loop():
            return
        try:
            instance = await launch
        except Exception:  # noqa: BLE001 - lancement en echec : rien a fermer
            return
        self._cancel_idle()
        await instance.shutdown()


# Instance du processus, partagee par toutes les extractions.
shared_browser = SharedBrowser()
