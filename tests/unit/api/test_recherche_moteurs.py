"""/search et /research/quick : memes moteurs choisis que la recherche approfondie."""

from typing import Any

import app.services.engine_catalog as catalog_module
import pytest
from app.api.v1.endpoints import research_quick, search
from app.services.engine_catalog import EngineCatalog
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.fakes import FakeExtractorManager, FakeLLM, FakeSearch, make_result

URL = "https://ex.org/a"


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeSearch:
    cat = EngineCatalog()
    cat.ingest({"engines": [
        {"name": n, "enabled": True, "categories": ["general"]}
        for n in ("wikipedia search", "naver", "seznam", "wiby")
    ] + [{"name": "arxiv", "enabled": True, "categories": ["science"]}]})
    monkeypatch.setattr(catalog_module, "engine_catalog", cat)
    fake_search = FakeSearch(default=[make_result(URL, "cout solaire", "cout solaire")])
    llm = FakeLLM().on_text("Question", "Reponse [1].")

    async def get_llm() -> Any:
        return llm

    monkeypatch.setattr(search, "searxng_client", fake_search)
    monkeypatch.setattr(research_quick, "searxng_client", fake_search)
    monkeypatch.setattr(research_quick, "manager", FakeExtractorManager({URL: "texte"}))
    monkeypatch.setattr(research_quick, "get_llm_client", get_llm)
    return fake_search


@pytest.fixture
def client(fake: FakeSearch) -> TestClient:
    app = FastAPI()
    app.include_router(search.router, prefix="/api/v1")
    app.include_router(research_quick.router, prefix="/api/v1")
    return TestClient(app)


CHOISIS = "wikipedia search,naver,seznam"


def test_search_sans_moteur_impose(client: TestClient, fake: FakeSearch) -> None:
    body = client.post("/api/v1/search", json={"query": "cout solaire", "language": "en"}).json()
    assert body["total"] == 1
    assert [(c.engines, c.language) for c in fake.queries] == [(CHOISIS, "en")]


@pytest.mark.parametrize("champ, valeur", [("engines", "arxiv"), ("categories", "science")])
def test_search_respecte_le_choix_du_client(
    client: TestClient, fake: FakeSearch, champ: str, valeur: str
) -> None:
    client.post("/api/v1/search", json={"query": "cout solaire", champ: valeur})
    call = fake.queries[0]
    assert getattr(call, champ) == valeur
    assert call.engines in (None, valeur)


def test_search_sans_resultat_elargit_a_tous_les_moteurs(
    client: TestClient, fake: FakeSearch
) -> None:
    fake.default = []
    client.post("/api/v1/search", json={"query": "cout solaire"})
    assert [c.engines for c in fake.queries] == [CHOISIS, None]


def test_quick_sans_moteur_impose(client: TestClient, fake: FakeSearch) -> None:
    body = client.post("/api/v1/research/quick", json={"query": "cout solaire"}).json()
    assert body["success"] is True
    assert [c.engines for c in fake.queries] == [CHOISIS]


@pytest.mark.parametrize("requete", ["trait site:ecologie.gouv.fr", "rapport filetype:pdf", '"trait de cote"'])
def test_requete_a_operateur_sans_restriction(
    client: TestClient, fake: FakeSearch, requete: str
) -> None:
    """Meme regle que la recherche approfondie : l'operateur cible deja."""
    client.post("/api/v1/search", json={"query": requete})
    assert [c.engines for c in fake.queries] == [None]
