"""Navigateur partage : un lancement, un contexte par page, nombre de pages borne."""

import asyncio
from typing import Any

import pytest
from app.core.browser.shared_browser import SharedBrowser


class FakeContext:
    def __init__(self, browser: "FakeBrowser") -> None:
        self.browser = browser
        self.closed = False

    async def new_page(self) -> object:
        return object()

    async def close(self) -> None:
        self.closed = True


class FakeBrowser:
    def __init__(self) -> None:
        self.contexts: list[FakeContext] = []
        self.connected = True
        self.closed = False

    def is_connected(self) -> bool:
        return self.connected

    async def new_context(self, **kwargs: Any) -> FakeContext:
        if not self.connected:
            raise RuntimeError("Browser has been closed")
        self.contexts.append(FakeContext(self))
        return self.contexts[-1]

    async def close(self) -> None:
        self.closed = True
        self.connected = False


class Launcher:
    def __init__(self) -> None:
        self.browsers: list[FakeBrowser] = []

    async def __call__(self) -> tuple[FakeBrowser, Any]:
        await asyncio.sleep(0)
        self.browsers.append(FakeBrowser())

        async def stop() -> None:
            return None

        return self.browsers[-1], stop


async def test_un_seul_lancement_et_un_contexte_isole_par_page() -> None:
    launcher = Launcher()
    shared = SharedBrowser(max_pages=4, launcher=launcher)

    async def visit() -> None:
        async with shared.page():
            await asyncio.sleep(0.01)

    await asyncio.gather(*(visit() for _ in range(4)))
    (browser,) = launcher.browsers
    assert len(browser.contexts) == 4
    assert all(c.closed for c in browser.contexts)
    await shared.close()
    assert browser.closed


async def test_nombre_de_pages_simultanees_borne_pour_tout_le_processus() -> None:
    shared = SharedBrowser(max_pages=2, launcher=Launcher())
    active = peak = 0

    async def visit() -> None:
        nonlocal active, peak
        async with shared.page():
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1

    await asyncio.gather(*(visit() for _ in range(7)))
    assert peak == 2


async def test_navigateur_plante_relance() -> None:
    launcher = Launcher()
    shared = SharedBrowser(max_pages=1, launcher=launcher)
    async with shared.page():
        pass
    launcher.browsers[0].connected = False
    async with shared.page():
        pass
    assert len(launcher.browsers) == 2


async def test_navigateur_recycle_apres_n_pages_sans_couper_les_pages_en_cours() -> None:
    launcher = Launcher()
    shared = SharedBrowser(max_pages=2, recycle_after=2, launcher=launcher)
    async with shared.page():
        async with shared.page():
            pass
        assert not launcher.browsers[0].closed
    assert launcher.browsers[0].closed
    async with shared.page():
        pass
    assert len(launcher.browsers) == 2


async def test_navigateur_ferme_apres_inactivite() -> None:
    launcher = Launcher()
    shared = SharedBrowser(max_pages=1, idle_seconds=0.02, launcher=launcher)
    async with shared.page():
        pass
    assert not launcher.browsers[0].closed
    await asyncio.sleep(0.1)
    assert launcher.browsers[0].closed


async def test_page_annulee_libere_sa_place() -> None:
    launcher = Launcher()
    shared = SharedBrowser(max_pages=1, launcher=launcher)

    opened = asyncio.Event()

    async def slow() -> None:
        async with shared.page():
            opened.set()
            await asyncio.sleep(30)

    task = asyncio.create_task(slow())
    await opened.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert launcher.browsers[0].contexts[0].closed
    async with asyncio.timeout(1):
        async with shared.page():
            pass


def test_utilisable_depuis_une_nouvelle_boucle_d_evenements() -> None:
    shared = SharedBrowser(max_pages=1, launcher=Launcher())

    async def visit() -> None:
        async with shared.page():
            pass

    asyncio.run(visit())
    asyncio.run(visit())


async def test_navigateur_ferme_si_tous_abandonnent_pendant_le_lancement() -> None:
    launcher = Launcher()
    gate = asyncio.Event()

    async def slow() -> tuple[FakeBrowser, Any]:
        await gate.wait()
        return await launcher()

    shared = SharedBrowser(max_pages=1, launcher=slow, idle_seconds=0.02)

    async def visit() -> None:
        async with shared.page():
            pass

    task = asyncio.create_task(visit())
    await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    gate.set()
    await asyncio.sleep(0.15)
    assert [b.closed for b in launcher.browsers] == [True]


def test_service_workers_bloques() -> None:
    """Leurs requetes echappent au filtre SSRF pose sur la page."""
    from app.core.browser.shared_browser import _CONTEXT_OPTIONS

    assert _CONTEXT_OPTIONS["service_workers"] == "block"
