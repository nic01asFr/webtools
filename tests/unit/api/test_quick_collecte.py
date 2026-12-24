"""Recherche rapide : extractions simultanees, remplacement des echecs, echeance."""

import asyncio
from typing import Any

import pytest
from app.api.models import WebResult
from app.api.v1.endpoints import research_quick
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.fakes import FakeLLM, FakeSearch, make_result

QUERY = "Quelle est la reponse ?"


def _url(i: int) -> str:
    return f"https://exemple.org/{i}"


class SlowManager:
    """Extracteur dont chaque page a sa duree ; compte les appels simultanes."""

    def __init__(self, delays: dict[str, float], failing: set[str] | None = None) -> None:
        self.delays = delays
        self.failing = failing or set()
        self.running = 0
        self.peak = 0
        self.requested: list[str] = []

    async def extract(self, url: str, **kwargs: Any) -> WebResult:
        self.requested.append(url)
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            await asyncio.sleep(self.delays.get(url, 0.0))
        finally:
            self.running -= 1
        if url in self.failing:
            return WebResult.from_error(url=url, error_message="Erreur HTTP 403")
        return WebResult.from_success(
            url=url, content_type="webpage", title=url, content=f"contenu de {url}"
        )


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(research_quick.router, prefix="/api/v1")
    return TestClient(app, raise_server_exceptions=False)


def _setup(monkeypatch: pytest.MonkeyPatch, manager: SlowManager, results: int,
           llm: FakeLLM | None = None) -> None:
    llm = llm or FakeLLM().on_text("Question", "Reponse [1].")

    async def get_llm() -> FakeLLM:
        return llm

    search = FakeSearch().add(QUERY, [make_result(_url(i), f"T{i}") for i in range(results)])
    monkeypatch.setattr(research_quick, "searxng_client", search)
    monkeypatch.setattr(research_quick, "manager", manager)
    monkeypatch.setattr(research_quick, "get_llm_client", get_llm)


def _post(client: TestClient, max_sources: int) -> Any:
    return client.post("/api/v1/research/quick", json={"query": QUERY, "max_sources": max_sources})


def test_extractions_simultanees_dans_l_ordre_des_resultats(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # La premiere source finit en dernier : elle reste la source [1].
    manager = SlowManager({_url(0): 0.2, _url(1): 0.1, _url(2): 0.0})
    _setup(monkeypatch, manager, 3)
    body = _post(client, 3).json()
    assert manager.peak == 3
    assert [s["url"] for s in body["sources"]] == [_url(0), _url(1), _url(2)]


def test_source_en_echec_remplacee_par_le_resultat_suivant(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = SlowManager({}, failing={_url(0)})
    _setup(monkeypatch, manager, 4)
    body = _post(client, 2).json()
    assert [s["url"] for s in body["sources"]] == [_url(1), _url(2)]
    assert body["sources_attempted"] == 3
    assert body["discarded"] == [{"url": _url(0), "reason": "extraction_echouee"}]


def test_source_trop_lente_ecartee_et_signalee(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(research_quick, "QUICK_COLLECT_SECONDS", 0.2)
    manager = SlowManager({_url(0): 30.0})
    _setup(monkeypatch, manager, 2)
    body = _post(client, 2).json()
    assert body["success"] is True
    assert [s["url"] for s in body["sources"]] == [_url(1)]
    assert body["discarded"] == [{"url": _url(0), "reason": "delai_depasse"}]
    assert manager.running == 0, "l'extraction abandonnee doit etre annulee"


def test_modele_trop_lent_rend_504_avant_l_echeance_du_client(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    class SlowLLM(FakeLLM):
        async def generate(self, *args: Any, **kwargs: Any) -> str:
            await asyncio.sleep(30)
            return "trop tard"

    monkeypatch.setattr(research_quick, "QUICK_TOTAL_SECONDS", 0.3)
    _setup(monkeypatch, SlowManager({}), 1, SlowLLM())
    r = _post(client, 1)
    assert r.status_code == 504
    assert r.json()["detail"] == research_quick.MSG_LLM_TIMEOUT
