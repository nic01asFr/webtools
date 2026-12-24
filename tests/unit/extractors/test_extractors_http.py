"""Palier HTTP : une requete, type reconnu, texte rendu seulement s'il est suffisant."""

import asyncio
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from app.extractors.http_fetcher import fetch_page
from app.extractors.static_extractor import extract_static
from app.utils.url_safety import UnsafeURLError
from helpers_extractors import make_pdf, make_resolver

URL = "https://site.test/article"
PHRASE = "Une phrase de contenu assez longue pour compter dans le texte. "


def page_html(repetitions: int = 40, tete: str = "", corps: str = "") -> str:
    return (
        f"<html><head><title>Titre de page</title>{tete}</head><body><article>"
        f"<p>{PHRASE * repetitions}</p>{corps}</article></body></html>"
    )


async def _fetch(handler: Callable[[httpx.Request], httpx.Response], url: str = URL, **kw: Any):  # type: ignore[no-untyped-def]
    kw.setdefault("resolver", make_resolver())
    return await fetch_page(url, transport=httpx.MockTransport(handler), **kw)


def _html(texte: str | bytes, content_type: str = "text/html; charset=utf-8", status: int = 200):  # type: ignore[no-untyped-def]
    data = texte if isinstance(texte, bytes) else texte.encode("utf-8")
    return lambda request: httpx.Response(status, content=data, headers={"content-type": content_type})


async def test_page_complete_lue_en_une_seule_requete() -> None:
    methodes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methodes.append(request.method)
        return _html(page_html())(request)

    res = await extract_static(await _fetch(handler))
    assert res is not None and res.success
    assert res.title == "Titre de page"
    assert PHRASE.strip() in res.content
    assert res.metadata["extraction_method"] == "http_trafilatura"
    assert methodes == ["GET"]


@pytest.mark.parametrize(
    "html",
    [
        page_html(repetitions=3),  # trop court : le contenu peut venir de JavaScript
        "<html><body><div id='app'></div><script src='/a.js'></script></body></html>",
        page_html(repetitions=2, corps="<p>Just a moment... checking your browser</p>"),
    ],
)
async def test_page_insuffisante_laissee_au_navigateur(html: str) -> None:
    assert await extract_static(await _fetch(_html(html))) is None


@pytest.mark.parametrize("status", [404, 410, 429])
async def test_statut_definitif_sans_navigateur(status: int) -> None:
    res = await extract_static(await _fetch(_html(page_html(), status=status)))
    assert res is not None and not res.success
    assert f"Erreur HTTP {status}" in res.error


@pytest.mark.parametrize("status", [401, 403, 500, 503])
async def test_refus_ou_panne_laisses_au_navigateur(status: int) -> None:
    # Mesure du 24/12/2026 : certains sites refusent un client HTTP et
    # servent la page au navigateur.
    assert await extract_static(await _fetch(_html(page_html(), status=status))) is None


@pytest.mark.parametrize(
    ("content_type", "tete", "encodage"),
    [
        ("text/html; charset=iso-8859-1", "", "iso-8859-1"),
        ("text/html", '<meta charset="windows-1252">', "windows-1252"),
        ("text/html", '<meta http-equiv="Content-Type" content="text/html; charset=iso-8859-1">', "iso-8859-1"),
        ("text/html", "", "utf-8"),
        # En-tete faux : la page est en UTF-8 valide malgre le latin-1 annonce.
        ("text/html; charset=iso-8859-1", '<meta charset="utf-8">', "utf-8"),
    ],
)
async def test_accents_conserves_quel_que_soit_l_encodage(
    content_type: str, tete: str, encodage: str
) -> None:
    html = page_html(tete=tete, corps="<p>L'été dernier, la forêt a brûlé près de Bézéréa.</p>")
    res = await extract_static(await _fetch(_html(html.encode(encodage), content_type)))
    assert res is not None
    assert "L'été dernier, la forêt a brûlé près de Bézéréa." in res.content


async def test_pdf_reconnu_par_sa_signature_sans_extension_ni_type() -> None:
    page = await _fetch(
        lambda r: httpx.Response(
            200, content=make_pdf(1), headers={"content-type": "application/octet-stream"}
        )
    )
    assert page.is_pdf and page.data.startswith(b"%PDF")


async def test_binaire_non_telecharge() -> None:
    lus: list[int] = []

    class Flux(httpx.AsyncByteStream):
        async def __aiter__(self):  # type: ignore[no-untyped-def]
            for _ in range(100):
                lus.append(1)
                yield b"\x00" * 1000

    page = await _fetch(lambda r: httpx.Response(200, stream=Flux(), headers={"content-type": "video/mp4"}))
    assert page.data == b"" and len(lus) <= 1
    assert await extract_static(page) is None


async def test_redirection_vers_une_adresse_interne_refusee() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://interne.test/admin"})

    with pytest.raises(UnsafeURLError):
        await _fetch(handler, resolver=make_resolver({"interne.test": "10.0.0.1"}))


async def test_panne_reseau_decrite_sans_exception() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("certificat refuse")

    page = await _fetch(handler)
    assert page.status is None and "certificat" in page.error
    assert await extract_static(page) is None


async def test_url_mal_formee_decrite_sans_exception() -> None:
    page = await _fetch(_html(page_html()), url="http://[::1/x.pdf")
    assert page.status is None and "mal formee" in page.error


@pytest.mark.parametrize(("content_type", "lu"), [("text/html", False), ("application/pdf", True)])
async def test_budget_des_textes_ne_coupe_pas_un_pdf_long(content_type: str, lu: bool) -> None:
    class Lent(httpx.AsyncByteStream):
        async def __aiter__(self):  # type: ignore[no-untyped-def]
            yield b"%PDF-1.4 debut"
            await asyncio.sleep(0.3)
            yield b" fin"

    page = await _fetch(
        lambda r: httpx.Response(200, stream=Lent(), headers={"content-type": content_type}),
        text_budget_s=0.1,
    )
    assert page.data == (b"%PDF-1.4 debut fin" if lu else b"")
    assert (page.error is None) is lu


async def test_date_conservee_malgre_une_declaration_xml() -> None:
    """XHTML : lxml refuse un texte qui annonce son encodage."""
    corps = "<p>Le lancement a lieu le <time>25 décembre 2021</time> au centre spatial.</p>"
    html = '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE html>\n' + page_html(corps=corps)
    res = await extract_static(await _fetch(_html(html)))
    assert res is not None
    assert "25 décembre 2021" in res.content


@pytest.mark.parametrize("content_type", ["application/pdf", "application/octet-stream"])
async def test_pdf_precede_d_octets_parasites(content_type: str) -> None:
    page = await _fetch(_html(b"\r\n\n" + make_pdf(), content_type), url="https://site.test/doc")
    assert page.is_pdf


async def test_page_html_citant_la_signature_pdf_reste_du_texte() -> None:
    page = await _fetch(_html("<p>Un PDF commence par %PDF-1.7</p>"))
    assert page.is_text and not page.is_pdf


@pytest.mark.parametrize(
    ("panne", "injoignable"),
    [(httpx.ConnectTimeout, True), (httpx.ReadTimeout, False), (httpx.ConnectError, False)],
)
async def test_site_sans_connexion_distingue_d_un_site_lent(panne: Any, injoignable: bool) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise panne("panne", request=request)

    assert (await _fetch(handler)).unreachable is injoignable


async def test_pages_analysees_l_une_apres_l_autre_dans_un_seul_fil(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """lxml et trafilatura corrompent la memoire du processus si plusieurs fils
    analysent en meme temps : l'API s'est arretee net le 24/12/2026."""
    import threading
    import time

    import trafilatura
    from app.extractors.direct_extractor import DirectExtractor
    from helpers_extractors import FakePage, page_factory_for

    fils: set[int] = set()
    actifs = pic = 0
    verrou = threading.Lock()
    extraire = trafilatura.extract

    def observe(*args: Any, **kwargs: Any) -> Any:
        nonlocal actifs, pic
        with verrou:
            actifs += 1
            pic = max(pic, actifs)
            fils.add(threading.get_ident())
        time.sleep(0.02)
        try:
            return extraire(*args, **kwargs)
        finally:
            with verrou:
                actifs -= 1

    monkeypatch.setattr(trafilatura, "extract", observe)
    page = await _fetch(_html(page_html()))
    navigateur = page_factory_for(FakePage(html=page_html()))
    resultats = await asyncio.gather(
        *(extract_static(page) for _ in range(6)),
        *(DirectExtractor().extract(URL, page_factory=navigateur, resolver=make_resolver())
          for _ in range(3)),
    )
    assert all(r is not None and r.success for r in resultats)
    assert pic == 1
    assert len(fils) == 1
    assert threading.get_ident() not in fils  # la boucle d'evenements reste libre
