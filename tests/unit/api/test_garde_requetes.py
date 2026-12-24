"""Limite de taille des corps de requete, et sonde de vision."""

from collections.abc import Iterator
from typing import Any

import pytest
from app.api.body_limit import BodySizeLimitMiddleware
from app.api.v1.endpoints import vision
from app.main import app as service
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=1000)

    @app.post("/echo")
    async def echo(request: Request) -> dict[str, int]:
        return {"size": len(await request.body())}

    @app.get("/echo")
    async def lire() -> dict[str, bool]:
        return {"ok": True}

    return TestClient(app, raise_server_exceptions=False)


def _parts(count: int) -> Iterator[bytes]:
    for _ in range(count):
        yield b"x" * 100


def test_corps_annonce_trop_grand(client: TestClient) -> None:
    assert client.post("/echo", content=b"x" * 1001).status_code == 413


def test_corps_en_flux_trop_grand(client: TestClient) -> None:
    """Sans Content-Length (chunked), la limite etait contournee."""
    response = client.post("/echo", content=_parts(11))
    assert response.status_code == 413
    assert "volumineuse" in response.json()["detail"]


def test_corps_dans_la_limite_intact(client: TestClient) -> None:
    assert client.post("/echo", content=_parts(10)).json() == {"size": 1000}
    assert client.post("/echo", content=b"x" * 1000).json() == {"size": 1000}
    assert client.get("/echo").json() == {"ok": True}


def test_limite_en_place_dans_le_service() -> None:
    assert BodySizeLimitMiddleware in [m.cls for m in service.user_middleware]


@pytest.mark.parametrize("capable, attendu", [(True, "ok"), (False, "unavailable")])
def test_sonde_de_vision_lit_la_capacite_du_client(
    monkeypatch: pytest.MonkeyPatch, capable: bool, attendu: str
) -> None:
    class Llm:
        supports_vision = capable

    async def get_llm() -> Any:
        return Llm()

    monkeypatch.setattr(vision, "get_llm_client", get_llm)
    app = FastAPI()
    app.include_router(vision.router)
    assert TestClient(app).get("/vision/health").json()["vision"] == attendu
