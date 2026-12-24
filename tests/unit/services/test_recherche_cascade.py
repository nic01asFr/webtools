"""Recherche par cascade : descente immediate, cache borne, resultats sans hote."""

import asyncio
from typing import Any

import httpx
import pytest
import app.services.engine_catalog as catalog_module
import app.services.search_service as service
from app.services.engine_catalog import EngineCatalog
from app.services.search_service import SearXNGClient, web_search


def _engine(name: str, cat: str = "general") -> dict[str, Any]:
    return {"name": name, "enabled": True, "categories": [cat]}


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch) -> EngineCatalog:
    cat = EngineCatalog()
    cat.ingest({"engines": [_engine(n) for n in ("wikipedia search", "yahoo", "s1search", "naver", "seznam")]})
    monkeypatch.setattr(catalog_module, "engine_catalog", cat)
    monkeypatch.setattr(SearXNGClient, "_min_interval", 0.0)
    monkeypatch.setattr(SearXNGClient, "_engine_last_at", {})
    monkeypatch.setattr(SearXNGClient, "_engine_lock", asyncio.Lock())
    monkeypatch.setattr(SearXNGClient, "ENGINE_INTERVALS", {})
    monkeypatch.setattr(SearXNGClient, "DEFAULT_ENGINE_INTERVAL", 0.0)
    return cat


class Searx:
    """SearXNG simule : resultats par moteur, moteurs en panne signales."""

    def __init__(self, results: dict[str, list[str]], down: set[str] | None = None) -> None:
        self.results = results
        self.down = down or set()
        self.asked: list[str | None] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> SearXNGClient:
        def handle(request: httpx.Request) -> httpx.Response:
            engines = request.url.params.get("engines")
            self.asked.append(engines)
            names = engines.split(",") if engines else list(self.results)
            return httpx.Response(200, json={
                "results": [
                    {"url": u, "title": "solar costs", "content": "", "engine": n, "engines": [n]}
                    for n in names if n not in self.down for u in self.results.get(n, [])
                ],
                "unresponsive_engines": [[n, "suspended"] for n in names if n in self.down],
            })

        real = httpx.AsyncClient
        monkeypatch.setattr(
            service.httpx, "AsyncClient",
            lambda **kw: real(transport=httpx.MockTransport(handle)),
        )
        return SearXNGClient("http://searx.invalid")


async def test_moteur_en_panne_remplace_dans_la_meme_recherche(
    catalog: EngineCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WEBTOOLS_PIPELINE_CASCADE_WEB_ENGINES", "2")
    searx = Searx({"wikipedia search": ["https://a.org/w"], "naver": ["https://b.org/1"],
                   "seznam": ["https://g.org/1"]}, down={"yahoo", "s1search"})
    client = searx.install(monkeypatch)
    found = await web_search(client, "solar", max_results=10)
    assert searx.asked == ["wikipedia search,yahoo,s1search", "naver,seznam"]
    assert [r.url for r in found] == ["https://a.org/w", "https://b.org/1", "https://g.org/1"]


async def test_sans_panne_une_seule_requete(
    catalog: EngineCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    searx = Searx({"naver": ["https://n.org/1"]})
    client = searx.install(monkeypatch)
    await web_search(client, "solar", max_results=10)
    assert len(searx.asked) == 1


async def test_catalogue_absent_recherche_sans_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catalog_module, "engine_catalog", EngineCatalog())
    monkeypatch.setattr(SearXNGClient, "_min_interval", 0.0)
    searx = Searx({"naver": ["https://n.org/1"]})
    client = searx.install(monkeypatch)
    found = await web_search(client, "solar", max_results=10)
    assert searx.asked == [None]
    assert len(found) == 1


async def test_url_sans_hote_ecartee(catalog: EngineCatalog, monkeypatch: pytest.MonkeyPatch) -> None:
    searx = Searx({"naver": ["http:///go/v1/x", "", "javascript:void(0)", "https://ok.org/1"]})
    client = searx.install(monkeypatch)
    found = await client.search("solar", engines="naver")
    assert [r.url for r in found] == ["https://ok.org/1"]


async def test_resultat_du_cache_independant_de_l_appelant(
    catalog: EngineCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    searx = Searx({"naver": ["https://ok.org/1", "https://ok.org/2"]})
    client = searx.install(monkeypatch)
    first = await client.search("solar", engines="naver")
    first.clear()
    second = await client.search("solar", engines="naver")
    assert len(second) == 2
    assert len(searx.asked) == 1


async def test_cache_borne(catalog: EngineCatalog, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "SEARCH_CACHE_ENTRIES", 3)
    searx = Searx({"naver": ["https://ok.org/1"]})
    client = searx.install(monkeypatch)
    for i in range(5):
        await client.search(f"solar {i}", engines="naver")
    assert len(client._cache) == 3
    await client.search("solar 4", engines="naver")
    assert len(searx.asked) == 5  # la plus recente est restee


async def test_attente_d_un_moteur(catalog: EngineCatalog, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SearXNGClient, "ENGINE_INTERVALS", {"bing": 8.0})
    assert SearXNGClient.engine_wait("bing") == 0.0
    await SearXNGClient._respect_rate_limit("bing")
    assert 7.0 < SearXNGClient.engine_wait("Bing") <= 8.0
    assert SearXNGClient.engine_wait("arxiv") == 0.0
