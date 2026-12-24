"""Extraction directe : statut HTTP et garde SSRF avec une fabrique de page simulee."""

from typing import Any

from app.core.browser.playwright_manager import install_ssrf_route
from app.extractors.direct_extractor import DirectExtractor
from helpers_extractors import FakePage, FakeRequest, FakeRoute, make_resolver, page_factory_for
from playwright.async_api import Error as PlaywrightError

URL = "https://site.test/article"
HTML = (
    "<html><head><title>T</title></head><body><article><p>"
    + ("Un texte assez long pour passer le seuil. " * 20)
    + "</p></article></body></html>"
)


async def _run(page: FakePage, resolver: Any | None = None):  # type: ignore[no-untyped-def]
    return await DirectExtractor().extract(
        URL, page_factory=page_factory_for(page), resolver=resolver or make_resolver()
    )


async def test_page_200_reussit() -> None:
    res = await _run(FakePage(status=200, html=HTML))
    assert res.success
    assert res.metadata["http_status"] == 200


async def test_page_404_est_un_echec() -> None:
    res = await _run(FakePage(status=404, html=HTML))
    assert not res.success
    assert "404" in res.error


async def test_page_503_est_un_echec() -> None:
    res = await _run(FakePage(status=503, html=HTML))
    assert not res.success
    assert "503" in res.error


async def test_texte_des_balises_time_conserve() -> None:
    # Cas reel du 13/11/2026 (Wikipedia, telescope James Webb) : trafilatura
    # jetait la date balisee en <time>.
    html = (
        "<html><head><title>T</title></head><body><article><p>"
        + ("Un texte assez long pour passer le seuil. " * 20)
        + "</p><p>Son lancement a lieu le <time class=\"nowrap\" datetime=\"2021-12-25\">"
        "25 décembre 2021</time> au centre spatial de Kourou en Guyane française, "
        "et la première image est publiée en <time datetime=\"2022-07\">juillet 2022</time>.</p>"
        + "<p>" + ("Une autre phrase de contenu. " * 10) + "</p></article></body></html>"
    )
    res = await _run(FakePage(status=200, html=html))
    assert res.success
    assert "Son lancement a lieu le 25 décembre 2021 au centre spatial" in res.content
    assert "juillet 2022" in res.content


async def test_page_anti_robot_n_est_pas_un_contenu() -> None:
    # Cas reel du 12/11/2026 : page "Client Challenge" de 226 caracteres.
    html = (
        "<html><head><title>Client Challenge</title></head><body><article><p>"
        "Client Challenge. JavaScript is disabled in your browser. Please enable JavaScript "
        "to proceed. A required part of this site couldn't load. This may be due to a browser "
        "extension, network issues, or browser settings.</p></article></body></html>"
    )
    res = await _run(FakePage(status=200, html=html))
    assert not res.success
    assert "anti-robot" in res.error


async def test_redirection_interne_bloquee() -> None:
    page = FakePage(status=200, html=HTML, requests=["http://interne.test/admin"])
    res = await _run(page, make_resolver({"interne.test": "10.0.0.1"}))
    assert not res.success
    assert "interne" in res.error


# --- attente du contenu et sous-ressources --------------------------------------


async def test_page_deja_complete_lue_sans_attente_fixe() -> None:
    page = FakePage(status=200, html=HTML)
    assert (await _run(page)).success
    assert page.waited_ms < 1000


async def test_contenu_charge_par_javascript_attendu() -> None:
    page = FakePage(status=200, html=HTML)
    page.text_lengths = [0] * 10 + [4000]
    assert (await _run(page)).success
    assert 2500 <= page.waited_ms < 4000


async def test_attente_du_contenu_bornee() -> None:
    page = FakePage(status=200, html=HTML)
    page.text_lengths = [0]
    await _run(page)
    assert page.waited_ms <= 5000


async def test_images_polices_et_medias_non_charges() -> None:
    page = FakePage(status=200, html=HTML)
    await install_ssrf_route(page, make_resolver())
    issues = {}
    for kind in ("image", "font", "media", "script", "xhr"):
        route = FakeRoute()
        await page.handler(route, FakeRequest(f"https://site.test/{kind}", kind))
        issues[kind] = route.action
    assert issues["script"] == issues["xhr"] == "continue"
    assert all(issues[k].startswith("abort") for k in ("image", "font", "media"))


# --- page qui se recharge d'elle-meme (EUR-Lex, 24/12/2026) ------------------------


class ReloadingPage(FakePage):
    """Page d'attente dont le script recharge l'adresse : les premieres
    lectures tombent pendant la navigation."""

    def __init__(self, evaluate_failures: int, content_failures: int = 0) -> None:
        super().__init__(status=202, html=HTML)
        self.evaluate_failures = evaluate_failures
        self.content_failures = content_failures

    async def evaluate(self, script: str) -> int:
        if self.evaluate_failures:
            self.evaluate_failures -= 1
            raise PlaywrightError("Page.evaluate: Execution context was destroyed")
        return await super().evaluate(script)

    async def content(self) -> str:
        if self.content_failures:
            self.content_failures -= 1
            raise PlaywrightError("Page.content: page is navigating and changing the content")
        return await super().content()


async def test_page_rechargee_pendant_l_attente_lue_apres_le_rechargement() -> None:
    res = await _run(ReloadingPage(evaluate_failures=3))
    assert res.success, res.error
    assert "Un texte assez long" in res.content


async def test_page_rechargee_au_moment_de_la_lecture_relue() -> None:
    res = await _run(ReloadingPage(evaluate_failures=0, content_failures=1))
    assert res.success, res.error


async def test_page_qui_se_recharge_sans_fin_est_un_echec_borne() -> None:
    page = ReloadingPage(evaluate_failures=10_000, content_failures=10_000)
    res = await _run(page)
    assert not res.success
    assert page.waited_ms <= 6000


async def test_verification_crowdsec_n_est_pas_un_contenu() -> None:
    # Cas reel du 24/12/2026 (anses.fr, HTTP 200) : cinq "sources" identiques
    # de 335 caracteres, puis sections refusees faute de contenu.
    html = (
        "<html><head><title>CrowdSec Challenge</title></head><body><article>"
        "<p>This page runs a brief security check to confirm you are not a bot.</p>"
        "<p>The verification is automatic and typically completes within a few seconds. "
        "No action is required on your part.</p><p>Cookies must be enabled for this site: "
        "the result of the check is stored in one.</p><p>This check is powered by CrowdSec, "
        "a collaborative cybersecurity platform.</p></article></body></html>"
    )
    res = await _run(FakePage(status=200, html=html))
    assert not res.success
    assert "anti-robot" in res.error
