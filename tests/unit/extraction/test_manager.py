"""Tests du manager d'extraction : paliers, cache, budget (lot V1-8).

Aucun reseau ni navigateur : les extracteurs sont remplaces par des doublures.
"""

import asyncio
from contextlib import asynccontextmanager
from typing import Any

import pytest
from app.api.models import ExtractionOptions, WebResult
from app.extractors.http_fetcher import FetchedPage
from app.manager import ExtractorManager, is_site_root_or_feed
from app.utils.url_safety import UnsafeURLError
from pydantic import ValidationError

ARTICLE = "https://example.com/blog/un-article"
ROOT = "https://example.com/"


class FakeTier:
    """Doublure d'un palier : try_extract (pdf, rss) et extract (direct)."""

    def __init__(self, result: WebResult | None = None, delay: float = 0.0):
        self.result = result
        self.delay = delay
        self.calls = 0
        self.options: dict[str, Any] | None = None

    async def try_extract(self, url: str, **_kwargs: Any) -> WebResult | None:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.result.model_copy(deep=True) if self.result else None

    async def extract_page(self, page: FetchedPage, **kwargs: Any) -> WebResult | None:
        return await self.try_extract(page.url, **kwargs)

    async def extract(self, url, options=None) -> WebResult:
        self.calls += 1
        self.options = options
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.result.model_copy(deep=True)


def ok(url: str, content: str = "contenu", **metadata: Any) -> WebResult:
    return WebResult.from_success(
        url=url, content_type="webpage", title="t", content=content, metadata=dict(metadata)
    )


class FakeFetch:
    """Doublure du palier HTTP : rend la page donnee, vide par defaut."""

    def __init__(self, html: str = "", status: int = 200, delay: float = 0.0):
        self.html, self.status, self.delay = html, status, delay
        self.calls = 0

    async def __call__(self, url: str, *, text_budget_s: float) -> FetchedPage:
        self.calls += 1
        self.text_budget_s = text_budget_s
        await asyncio.sleep(self.delay)
        return FetchedPage(url=url, status=self.status, content_type="text/html", data=self.html.encode())


def make_manager(pdf=None, rss=None, direct=None, fetch=None, **kwargs: Any) -> ExtractorManager:
    manager = ExtractorManager(cache_ttl_seconds=300, enable_caching=True, **kwargs)
    manager.fetch = fetch or FakeFetch()
    manager.pdf_extractor = pdf or FakeTier(None)
    manager.rss_extractor = rss or FakeTier(None)
    manager.direct_extractor = direct or FakeTier(ok(ARTICLE))
    return manager


@pytest.fixture(autouse=True)
def _no_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _ok(url: str, resolver=None) -> None:
        return None

    monkeypatch.setattr("app.utils.url_safety.assert_safe_url_async", _ok, raising=False)


class RedirectedPage:
    """Page dont la navigation est redirigee vers une adresse interne."""

    async def route(self, pattern: str, handler: Any) -> None:
        self.handler = handler

    async def goto(self, url: str, **kwargs: Any) -> None:
        class Route:
            aborted = False

            async def continue_(self) -> None:
                pass

            async def abort(self, reason: str = "") -> None:
                self.aborted = True

        for target in (url, "http://10.0.0.1/admin"):
            route = Route()
            await self.handler(route, type("R", (), {"url": target})())
            if route.aborted:
                raise RuntimeError("net::ERR_BLOCKED_BY_CLIENT")


# --- palier producteur ---------------------------------------------------


async def test_tier_pdf() -> None:
    manager = make_manager(pdf=FakeTier(ok(ARTICLE)))
    result = await manager.extract(ARTICLE)
    assert result.metadata["extraction_tier"] == "pdf"


async def test_tier_rss() -> None:
    manager = make_manager(rss=FakeTier(ok(ARTICLE)))
    # Palier RSS force pour une URL d'article : verifie l'etiquette du palier.
    result = await manager.extract(ARTICLE, options=ExtractionOptions(rss_tier_root_only=False))
    assert result.metadata["extraction_tier"] == "rss"


async def test_tier_direct() -> None:
    manager = make_manager()
    result = await manager.extract(ARTICLE, options=ExtractionOptions())
    assert result.metadata["extraction_tier"] == "direct"


async def test_redirection_interne_bloquee_sans_autre_navigation(monkeypatch) -> None:
    # Faille corrigee : apres ce refus, l'agent navigateur rouvrait la meme
    # URL sans la garde SSRF.
    from app.extractors import direct_extractor
    from app.extractors.direct_extractor import DirectExtractor

    pages: list[RedirectedPage] = []

    @asynccontextmanager
    async def factory(headless: bool = True):
        pages.append(RedirectedPage())
        yield pages[-1]

    async def installed() -> bool:
        return True

    async def guard(url: str, resolver=None) -> None:
        if "10.0.0.1" in url:
            raise UnsafeURLError("interne")

    monkeypatch.setattr(direct_extractor, "ensure_playwright_installed", installed)
    monkeypatch.setattr(direct_extractor, "_playwright_page", factory)
    monkeypatch.setattr("app.core.browser.playwright_manager.assert_safe_url_async", guard)
    manager = make_manager(direct=DirectExtractor())
    result = await manager.extract(ARTICLE)
    assert not result.success and "interne" in result.error
    assert len(pages) == 1


# --- rss_tier_root_only --------------------------------------------------


async def test_rss_sert_une_url_d_article_si_le_drapeau_est_coupe() -> None:
    rss = FakeTier(ok(ARTICLE, "liste des titres"))
    manager = make_manager(rss=rss)
    opts = ExtractionOptions(rss_tier_root_only=False)
    result = await manager.extract(ARTICLE, options=opts)
    assert result.metadata["extraction_tier"] == "rss"


async def test_drapeau_rss_root_only_n_appelle_pas_le_flux_pour_un_article() -> None:
    rss = FakeTier(ok(ARTICLE, "liste des titres"))
    direct = FakeTier(ok(ARTICLE, "texte de l'article"))
    manager = make_manager(rss=rss, direct=direct)
    opts = ExtractionOptions(rss_tier_root_only=True)
    result = await manager.extract(ARTICLE, options=opts)
    assert rss.calls == 0
    assert result.content == "texte de l'article"
    assert result.metadata["extraction_tier"] == "direct"


@pytest.mark.parametrize(
    "url",
    [
        ROOT,
        "https://example.com",
        "https://example.com/feed",
        "https://example.com/rss.xml",
        "https://example.com/news/atom.xml",
    ],
)
async def test_drapeau_rss_root_only_garde_le_flux_pour_racine_et_flux(url: str) -> None:
    assert is_site_root_or_feed(url)
    rss = FakeTier(ok(url, "flux"))
    manager = make_manager(rss=rss)
    result = await manager.extract(url, options=ExtractionOptions(rss_tier_root_only=True))
    assert rss.calls == 1
    assert result.metadata["extraction_tier"] == "rss"


def test_url_d_article_n_est_ni_racine_ni_flux() -> None:
    assert not is_site_root_or_feed(ARTICLE)
    assert not is_site_root_or_feed("https://example.com/?p=12")


# --- cache ---------------------------------------------------------------


async def test_cache_distingue_les_options() -> None:
    direct = FakeTier(ok(ARTICLE))
    manager = make_manager(direct=direct)
    await manager.extract(ARTICLE, options=ExtractionOptions())
    await manager.extract(ARTICLE, options=ExtractionOptions())
    assert direct.calls == 1
    await manager.extract(ARTICLE, options=ExtractionOptions(try_rss_first=False))
    assert direct.calls == 2


async def test_cache_rend_une_copie() -> None:
    manager = make_manager()
    opts = ExtractionOptions()
    first = await manager.extract(ARTICLE, options=opts)
    first.content = "modifie par l'appelant"
    first.metadata["x"] = 1
    second = await manager.extract(ARTICLE, options=opts)
    assert second.content == "contenu"
    assert "x" not in second.metadata
    assert second is not first


async def test_cache_borne_en_taille() -> None:
    manager = make_manager(cache_max_entries=3)
    opts = ExtractionOptions()
    for i in range(10):
        await manager.extract(f"https://example.com/p{i}", options=opts)
    assert len(manager._cache) == 3


# --- ExtractionOptions ---------------------------------------------------


@pytest.mark.parametrize(
    "champ", ["extract_images", "use_agent", "single_llm_pass_enabled", "headless", "enable_ocr"]
)
def test_options_refusent_les_champs_inconnus_ou_retires(champ: str) -> None:
    with pytest.raises(ValidationError):
        ExtractionOptions(**{champ: False})


def test_options_defauts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WEBTOOLS_PIPELINE_RSS_TIER_ROOT_ONLY", raising=False)
    opts = ExtractionOptions()
    # C56 : un article n'est plus servi par le flux RSS de son site.
    assert opts.rss_tier_root_only is True
    assert opts.try_rss_first is True


def test_options_suivent_la_configuration_du_deploiement(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEBTOOLS_PIPELINE_RSS_TIER_ROOT_ONLY", "0")
    opts = ExtractionOptions()
    assert opts.rss_tier_root_only is False
    # Une valeur explicite de l'appelant prime toujours.
    assert ExtractionOptions(rss_tier_root_only=True).rss_tier_root_only is True


# --- budget global -------------------------------------------------------


async def test_budget_borne_un_palier_lent() -> None:
    direct = FakeTier(ok(ARTICLE), delay=30)
    manager = make_manager(direct=direct)
    opts = ExtractionOptions.model_construct(
        timeout=0.3,
        try_rss_first=True,
        rss_tier_root_only=False,
    )
    loop = asyncio.get_running_loop()
    start = loop.time()
    result = await manager.extract(ARTICLE, options=opts)
    assert loop.time() - start < 3
    assert not result.success
    assert "Budget" in (result.error or "")


async def test_budget_partage_entre_paliers() -> None:
    # Horloge simulee : chaque palier consomme 0.4 s de budget sans attente
    # reelle. La version precedente dormait vraiment et echouait sous charge
    # (un reliquat de budget de quelques millisecondes laissait passer le
    # palier direct).
    now = [0.0]
    direct = FakeTier(ok(ARTICLE))

    class SlowTier(FakeTier):
        async def try_extract(self, url: str, **_kwargs: Any) -> WebResult | None:
            self.calls += 1
            now[0] += 0.4
            return None

    pdf = SlowTier(None)
    rss = SlowTier(None)
    manager = make_manager(pdf=pdf, rss=rss, direct=direct)
    manager._clock = lambda: now[0]
    opts = ExtractionOptions.model_construct(
        timeout=0.6,
        try_rss_first=True,
        rss_tier_root_only=False,
    )
    result = await manager.extract(ARTICLE, options=opts)
    # 0.4 + 0.4 > 0.6 : le budget est epuise apres le RSS, le direct n'est
    # jamais atteint.
    assert pdf.calls == 1 and rss.calls == 1
    assert not result.success
    assert direct.calls == 0


async def test_paliers_suivants_recoivent_le_temps_restant() -> None:
    now = [0.0]
    direct = FakeTier(ok(ARTICLE))
    manager = make_manager(direct=direct)
    manager._clock = lambda: now[0]

    class SlowRss(FakeTier):
        async def try_extract(self, url: str, **_kwargs: Any) -> WebResult | None:
            now[0] += 20.0
            return None

    manager.rss_extractor = SlowRss(None)
    await manager.extract(
        ARTICLE, options=ExtractionOptions(timeout=45, rss_tier_root_only=False)
    )
    assert direct.options["timeout"] == pytest.approx(25.0)


async def test_echec_pdf_explicite_rendu_tel_quel_sans_autres_paliers() -> None:
    echec = WebResult.from_error(url=ARTICLE, error_message="telechargement PDF impossible")
    rss = FakeTier(ok(ARTICLE))
    direct = FakeTier(ok(ARTICLE))
    manager = make_manager(pdf=FakeTier(echec), rss=rss, direct=direct)
    result = await manager.extract(ARTICLE, options=ExtractionOptions())
    assert not result.success
    assert result.error == "telechargement PDF impossible"
    assert rss.calls == 0 and direct.calls == 0



# --- domaines qui refusent l'extraction -----------------------------------


def refused(url: str, status: int = 403) -> WebResult:
    return WebResult.from_error(url=url, error_message=f"Erreur HTTP {status} lors de l'accès à l'URL")


async def test_domaine_qui_refuse_n_est_plus_sollicite() -> None:
    direct = FakeTier(refused("https://bloque.org/a"))
    manager = make_manager(direct=direct)
    opts = ExtractionOptions()
    for page in ("a", "b"):
        assert not (await manager.extract(f"https://www.bloque.org/{page}", options=opts)).success
    assert direct.calls == 2
    third = await manager.extract("https://bloque.org/c", options=opts)
    assert not third.success and "refuse l'extraction" in third.error
    assert direct.calls == 2  # page non tentee
    direct.result = ok("https://autre.org/a")
    assert (await manager.extract("https://autre.org/a", options=opts)).success


async def test_page_absente_n_est_pas_un_refus() -> None:
    direct = FakeTier(refused("https://site.org/a", status=404))
    manager = make_manager(direct=direct)
    opts = ExtractionOptions()
    for page in ("a", "b", "c"):
        await manager.extract(f"https://site.org/{page}", options=opts)
    assert direct.calls == 3


def test_refus_oublies_apres_le_delai_et_rehabilites_par_un_succes() -> None:
    from app.utils.block_page import DomainRefusals

    now = [0.0]
    memory = DomainRefusals(threshold=2, cooldown_s=100.0, clock=lambda: now[0])
    memory.record_refusal("https://x.org/a")
    memory.record_refusal("https://x.org/b")
    assert memory.is_refusing("https://x.org/c")
    now[0] = 150.0
    assert not memory.is_refusing("https://x.org/c")
    memory.record_refusal("https://x.org/a")
    memory.record_refusal("https://x.org/b")
    memory.record_success("https://x.org/d")
    assert not memory.is_refusing("https://x.org/c")


async def test_le_palier_pdf_recoit_le_budget_restant() -> None:
    seen: dict[str, Any] = {}

    class PdfSpy(FakeTier):
        async def try_extract(self, url: str, **kwargs: Any) -> WebResult | None:
            seen.update(kwargs)
            return ok(url)

    manager = make_manager(pdf=PdfSpy(None))
    result = await manager.extract(ARTICLE, options=ExtractionOptions(timeout=45))
    assert result.success
    assert 44 < seen["budget_s"] <= 45


# --- palier HTTP ------------------------------------------------------------

PAGE_HTML = (
    "<html><head><title>T</title></head><body><article><p>"
    + "Une phrase de contenu assez longue. " * 60
    + "</p></article></body></html>"
)


async def test_page_lisible_sans_navigateur() -> None:
    direct = FakeTier(ok(ARTICLE))
    manager = make_manager(direct=direct, fetch=FakeFetch(PAGE_HTML))
    result = await manager.extract(ARTICLE)
    assert result.metadata["extraction_tier"] == "http"
    assert direct.calls == 0


async def test_drapeau_http_coupe_navigateur_toujours_utilise() -> None:
    direct = FakeTier(ok(ARTICLE))
    manager = make_manager(direct=direct, fetch=FakeFetch(PAGE_HTML))
    result = await manager.extract(ARTICLE, options=ExtractionOptions(http_first=False))
    assert result.metadata["extraction_tier"] == "direct"


async def test_page_absente_pas_relue_par_le_navigateur() -> None:
    direct = FakeTier(ok(ARTICLE))
    manager = make_manager(direct=direct, fetch=FakeFetch(status=404))
    result = await manager.extract(ARTICLE)
    assert not result.success and "404" in result.error
    assert direct.calls == 0


async def test_redirection_interne_au_palier_http_arrete_tout() -> None:
    async def fetch(url: str, *, text_budget_s: float) -> FetchedPage:
        raise UnsafeURLError("L'URL cible une ressource reseau interne")

    direct = FakeTier(ok(ARTICLE))
    manager = make_manager(direct=direct, fetch=fetch)
    result = await manager.extract(ARTICLE)
    assert not result.success and "interne" in result.error
    assert direct.calls == 0


async def test_palier_http_laisse_la_moitie_du_budget_au_navigateur() -> None:
    fetch = FakeFetch()
    await make_manager(fetch=fetch).extract(ARTICLE, options=ExtractionOptions(timeout=20))
    assert fetch.text_budget_s == pytest.approx(10, abs=0.5)


# --- extractions simultanees d'une meme URL ----------------------------------


async def test_une_seule_extraction_en_vol_par_url() -> None:
    fetch = FakeFetch(PAGE_HTML, delay=0.05)
    manager = make_manager(fetch=fetch)
    first, second = await asyncio.gather(manager.extract(ARTICLE), manager.extract(ARTICLE))
    assert fetch.calls == 1
    assert first.success and first.content == second.content
    first.metadata["x"] = 1
    assert "x" not in second.metadata


async def test_annuler_un_appelant_ne_prive_pas_l_autre() -> None:
    manager = make_manager(fetch=FakeFetch(PAGE_HTML, delay=0.05))
    cancelled = asyncio.create_task(manager.extract(ARTICLE))
    kept = asyncio.create_task(manager.extract(ARTICLE))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    cancelled.cancel()
    assert (await kept).success
    assert cancelled.cancelled() or cancelled.done()


async def test_extraction_abandonnee_par_tous_annulee() -> None:
    started, stopped = asyncio.Event(), asyncio.Event()

    async def fetch(url: str, *, text_budget_s: float) -> FetchedPage:
        started.set()
        try:
            await asyncio.sleep(30)
        finally:
            stopped.set()

    manager = make_manager(fetch=fetch)
    task = asyncio.create_task(manager.extract(ARTICLE))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with asyncio.timeout(1):
        await stopped.wait()


async def test_cache_borne_en_caracteres() -> None:
    manager = make_manager(direct=FakeTier(ok(ARTICLE, "x" * 400)), cache_max_chars=1000)
    for i in range(5):
        await manager.extract(f"https://example.com/p{i}")
    assert len(manager._cache) == 2


def test_gestionnaire_partage_par_tous_les_endpoints() -> None:
    from app.agents.intelligent_orchestrator import IntelligentOrchestrator
    from app.api.v1.endpoints import extract, research_quick
    from app.manager import shared_manager

    from tests.fakes import FakeLLM

    assert extract.manager is shared_manager
    assert research_quick.manager is shared_manager
    assert IntelligentOrchestrator(FakeLLM()).extractor_manager is shared_manager


async def test_site_injoignable_non_retente_au_navigateur() -> None:
    """Mesure du 24/12/2026 : 8 s en HTTP puis 37 s de navigateur par page d'un
    site qui n'acceptait plus la connexion, pour le meme echec."""
    manager = ExtractorManager(cache_ttl_seconds=300, enable_caching=True)

    async def fetch(url: str, *, text_budget_s: float) -> FetchedPage:
        return FetchedPage(url=url, error="ConnectTimeout: ", unreachable=True)

    manager.fetch = fetch
    manager.direct_extractor = FakeTier(ok(ARTICLE))
    manager.rss_extractor = FakeTier()
    result = await manager.extract(ARTICLE)
    assert not result.success
    assert "injoignable" in (result.error or "")
    assert manager.direct_extractor.calls == manager.rss_extractor.calls == 0
