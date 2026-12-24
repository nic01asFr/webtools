"""Extracteur RSS : flux nominal et redirection vers une adresse interne."""

import asyncio

import httpx
from app.extractors.http_fetcher import FetchedPage
from app.extractors.rss_extractor import RssExtractor
from helpers_extractors import make_resolver

FEED = (
    '<?xml version="1.0"?><rss version="2.0"><channel>'
    "<item><title>Premier</title><link>https://site.test/1</link></item></channel></rss>"
)
RSS_HEADERS = {"content-type": "application/rss+xml"}


async def test_flux_trouve() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/feed":
            return httpx.Response(200, text=FEED, headers=RSS_HEADERS)
        return httpx.Response(404)

    res = await RssExtractor().try_extract(
        "https://site.test/page", transport=httpx.MockTransport(handler), resolver=make_resolver()
    )
    assert res is not None and res.success
    assert res.metadata["items_count"] == 1


async def test_redirection_interne_ignoree() -> None:
    appels_internes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "site.test":
            return httpx.Response(302, headers={"location": "http://interne.test/feed"})
        appels_internes.append(str(request.url))
        return httpx.Response(200, text=FEED, headers=RSS_HEADERS)

    res = await RssExtractor().try_extract(
        "https://site.test/page",
        transport=httpx.MockTransport(handler),
        resolver=make_resolver({"interne.test": "10.1.2.3"}),
    )
    assert res is None
    assert appels_internes == []


def _page(content_type: str, texte: str, url: str = "https://site.test/") -> FetchedPage:
    return FetchedPage(url=url, status=200, content_type=content_type, data=texte.encode())


async def test_url_d_un_flux_lue_sans_autre_requete() -> None:
    demandes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        demandes.append(request.url.path)
        return httpx.Response(404)

    url = "https://site.test/news/atom.xml"
    res = await RssExtractor().try_extract(
        url, page=_page("application/rss+xml", FEED, url),
        transport=httpx.MockTransport(handler), resolver=make_resolver(),
    )
    assert res is not None and res.metadata["feed_url"] == url
    assert demandes == []


async def test_flux_declare_par_la_page_essaye_seul() -> None:
    demandes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        demandes.append(request.url.path)
        return httpx.Response(200, text=FEED, headers=RSS_HEADERS)

    html = '<link rel="alternate" type="application/rss+xml" href="/actus/flux.xml">'
    res = await RssExtractor().try_extract(
        "https://site.test/", page=_page("text/html", html),
        transport=httpx.MockTransport(handler), resolver=make_resolver(),
    )
    assert res is not None and res.metadata["feed_url"] == "https://site.test/actus/flux.xml"
    assert demandes == ["/actus/flux.xml"]


async def test_chemins_usuels_essayes_ensemble() -> None:
    actifs = maximum = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal actifs, maximum
        actifs += 1
        maximum = max(maximum, actifs)
        await asyncio.sleep(0.02)
        actifs -= 1
        return httpx.Response(404)

    res = await RssExtractor().try_extract(
        "https://site.test/", transport=httpx.MockTransport(handler), resolver=make_resolver()
    )
    assert res is None
    assert maximum > 1


async def test_flux_demesure_abandonne_sans_etre_charge() -> None:
    envoyes = 0

    async def corps():  # type: ignore[no-untyped-def]
        nonlocal envoyes
        for _ in range(1000):
            envoyes += 1
            yield b" " * 100_000

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=corps(), headers=RSS_HEADERS)

    html = '<link rel="alternate" type="application/rss+xml" href="/flux.xml">'
    res = await RssExtractor().try_extract(
        "https://site.test/", page=_page("text/html", html),
        transport=httpx.MockTransport(handler), resolver=make_resolver(),
    )
    assert res is None
    assert envoyes < 100


async def test_flux_goutte_a_goutte_borne_en_duree() -> None:
    async def corps():  # type: ignore[no-untyped-def]
        for _ in range(100):
            await asyncio.sleep(0.05)
            yield b" "

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=corps(), headers=RSS_HEADERS)

    async with asyncio.timeout(2):
        res = await RssExtractor().try_extract(
            "https://site.test/x", timeout=0.2,
            transport=httpx.MockTransport(handler), resolver=make_resolver(),
        )
    assert res is None
