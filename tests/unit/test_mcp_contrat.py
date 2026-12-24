"""Outils MCP : memes bornes et memes possibilites que l'API, rien de perdu."""

import asyncio
import json
import os
from typing import Any, get_args, get_type_hints

import pytest

pytest.importorskip("fastmcp")

import httpx

os.environ.setdefault("MCP_ACCESS_TOKEN", "test-access-token")

import mcp_server
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.testclient import TestClient

from tests.unit.test_mcp_server import DEEP_PAYLOAD, _fn, api  # noqa: F401


def _limit(tool: Any, field: str) -> int:
    hint = get_type_hints(_fn(tool), include_extras=True)[field]
    for meta in get_args(hint)[1].metadata:
        if hasattr(meta, "max_length"):
            return meta.max_length
    raise AssertionError(field)


def test_bornes_de_texte_de_l_api():
    assert _limit(mcp_server.webtools_research_quick, "query") == 2000
    assert _limit(mcp_server.webtools_research_deep, "topic") == 4000
    assert _limit(mcp_server.webtools_research_deep_start, "topic") == 4000


async def test_page_longue_rendue_par_parties(api):  # noqa: F811
    text = "abcdefghij" * 10
    api["handler"] = lambda r: httpx.Response(200, json={"success": True, "content": text})
    extract = _fn(mcp_server.webtools_extract)
    first = await extract(url="https://ex.test", max_chars=60)
    assert first["content"] == text[:60]
    assert (first["total_chars"], first["next_start"]) == (100, 60)
    rest = await extract(url="https://ex.test", max_chars=60, start=60)
    assert rest["content"] == text[60:]
    assert rest["next_start"] is None


async def test_quick_rend_les_sources_ecartees(api):  # noqa: F811
    api["handler"] = lambda r: httpx.Response(200, json={
        "success": True, "answer": "R [1]", "sources": [], "sources_attempted": 3,
        "sources_extracted": 2, "discarded": [{"url": "https://x.test", "reason": "contenu_vide"}],
        "verification": {"verifiee": True},
    })
    out = await _fn(mcp_server.webtools_research_quick)(query="Une question", source_count=3)
    assert json.loads(api["requests"][0].content) == {"query": "Une question", "max_sources": 3}
    assert out["sources_attempted"] == 3
    assert out["sources_extracted"] == 2
    assert out["discarded"] == [{"url": "https://x.test", "reason": "contenu_vide"}]
    assert out["verification"] == {"verifiee": True}


async def test_search_langue(api):  # noqa: F811
    await _fn(mcp_server.webtools_search)(query="q", language="en")
    assert json.loads(api["requests"][0].content)["language"] == "en"


OPTIONS = {
    "language": "en",
    "sections": ["A", "B"],
    "required_urls": ["https://a.test/x"],
    "only_domains": ["a.test"],
    "excluded_domains": ["b.test"],
}
CORPS = {
    "context": {"language": "en"},
    "output_format": {"sections": ["A", "B"]},
    "sources": {
        "required": ["https://a.test/x"],
        "domains_whitelist": ["a.test"],
        "exclusions": ["b.test"],
    },
}


async def test_options_de_recherche_approfondie(api):  # noqa: F811
    api["handler"] = lambda r: httpx.Response(200, json=DEEP_PAYLOAD)
    await _fn(mcp_server.webtools_research_deep)(topic="Sujet", ctx=None, **OPTIONS)
    body = json.loads(api["requests"][0].content)
    assert {k: body[k] for k in CORPS} == CORPS


async def test_options_de_recherche_en_arriere_plan(api):  # noqa: F811
    api["handler"] = lambda r: httpx.Response(200, json=DEEP_PAYLOAD)
    await _fn(mcp_server.webtools_research_deep_start)(topic="Sujet", **OPTIONS)
    for _ in range(50):
        if api["requests"]:
            break
        await asyncio.sleep(0.01)
    body = json.loads(api["requests"][0].content)
    assert {k: body[k] for k in CORPS} == CORPS


@pytest.mark.parametrize("cle", ["clé-é", "fausse"])
def test_cle_refusee_proprement(cle, monkeypatch):
    async def no_wait(_s: float) -> None:
        return None

    monkeypatch.setattr(mcp_server.asyncio, "sleep", no_wait)
    app = Starlette(middleware=[Middleware(mcp_server.AuthorizeGateMiddleware)])
    response = TestClient(app).post("/authorize", data={"key": cle})
    assert response.status_code == 401
