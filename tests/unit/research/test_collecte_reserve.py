"""Collecte approfondie : pages lues ensemble, echecs remplaces par la reserve."""

import asyncio
from typing import Any

import pytest
from app.api.models import WebResult
from app.research.context import ExecutionContext
from app.research.pipeline_config import PipelineConfig
from app.research.stages.collect import collect_section_data
from app.research.stages.extract import section_extraction_phase
from app.research.stages.search import section_research_phase, targeted_search
from app.research.stages.services import StageServices

from tests.fakes import FakeLLM, FakeSearch, make_result

SECTION = {"depth": "light", "key_questions": ["Q ?"], "search_terms": ["solar costs"]}


def _url(i: int) -> str:
    return f"https://ex.org/{i}"


class SlowPages:
    """Extracteur dont chaque page a sa duree ; compte les appels simultanes."""

    def __init__(self, delays: dict[str, float] | None = None, failing: set[str] | None = None):
        self.delays = delays or {}
        self.failing = failing or set()
        self.running = 0
        self.peak = 0
        self.requested: list[str] = []

    async def extract(self, url: str, options: Any = None) -> WebResult:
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
            url=url, content_type="webpage", title=url, content="Solar costs report. " * 40
        )


def _services(pages: SlowPages, search: FakeSearch | None = None,
              config: PipelineConfig | None = None) -> tuple[StageServices, ExecutionContext]:
    from app.agents.intelligent_orchestrator import IntelligentOrchestrator

    config = config or PipelineConfig()
    orch = IntelligentOrchestrator(
        FakeLLM(), search_client=search or FakeSearch(), extractor_manager=pages, config=config
    )
    return orch.services(), ExecutionContext("q", config=config)


def _origins(items: list[dict]) -> list[str]:
    seen: list[str] = []
    for item in items:
        url = item.get("source") or item.get("url")
        if url not in seen:
            seen.append(url)
    return seen


def _section_data(sources: int, reserve: int = 0) -> dict:
    return {
        "sources": [{"url": _url(i)} for i in range(sources)],
        "reserve": [{"url": _url(i)} for i in range(sources, sources + reserve)],
    }


async def test_pages_d_une_section_lues_ensemble_dans_l_ordre() -> None:
    pages = SlowPages({_url(0): 0.1, _url(1): 0.05})
    svc, ctx = _services(pages)
    found = await section_extraction_phase(svc, "S", _section_data(3), ctx)
    assert pages.peak == 3
    assert _origins(found) == [_url(0), _url(1), _url(2)]


async def test_nombre_de_pages_simultanees_borne() -> None:
    pages = SlowPages({_url(i): 0.02 for i in range(5)})
    svc, ctx = _services(pages, config=PipelineConfig(extraction_parallel_pages=2))
    await section_extraction_phase(svc, "S", _section_data(5), ctx)
    assert pages.peak == 2


async def test_page_en_echec_remplacee_par_la_reserve() -> None:
    pages = SlowPages(failing={_url(1)})
    svc, ctx = _services(pages)
    found = await section_extraction_phase(svc, "S", _section_data(3, reserve=2), ctx)
    assert _origins(found) == [_url(0), _url(2), _url(3)]
    assert ctx.diagnostics.count("collecte.extraction_url_echec") == 1


async def test_reserve_intacte_quand_tout_reussit() -> None:
    pages = SlowPages()
    svc, ctx = _services(pages)
    await section_extraction_phase(svc, "S", _section_data(3, reserve=3), ctx)
    assert sorted(pages.requested) == [_url(0), _url(1), _url(2)]


async def test_annulation_garde_les_pages_deja_lues() -> None:
    pages = SlowPages({_url(1): 30.0})
    svc, ctx = _services(pages)
    out: list[dict] = []
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            section_extraction_phase(svc, "S", _section_data(3), ctx, out=out), timeout=0.2
        )
    assert _origins(out) == [_url(0), _url(2)]
    assert pages.running == 0


async def test_la_recherche_rend_une_reserve() -> None:
    results = [make_result(_url(i), "Solar costs", "solar costs") for i in range(12)]
    search = FakeSearch(default=results)
    svc, ctx = _services(SlowPages(), search)
    data = await section_research_phase(svc, "q", "S", SECTION, {}, ctx)
    assert [s["url"] for s in data["sources"]] == [_url(0), _url(1), _url(2)]
    assert [s["url"] for s in data["reserve"]] == [_url(3), _url(4), _url(5)]
    assert search.queries[0].max_results > 6


async def test_recherche_ciblee_remplace_une_page_en_echec() -> None:
    results = [make_result(_url(i), "Solar costs", "solar costs") for i in range(4)]
    pages = SlowPages(failing={_url(0)})
    svc, ctx = _services(pages, FakeSearch(default=results))
    found = await targeted_search(svc, "solar", "Costs", ["price"], ctx)
    assert found is not None
    assert _origins(found["sources"]) == [_url(1), _url(2)]


async def test_complements_de_sections_menes_ensemble() -> None:
    """Deux sections sans source : leurs recherches de complement se recouvrent."""

    class Search(FakeSearch):
        running = 0
        peak = 0
        calls = 0

        async def search(self, query: str, *args: Any, **kwargs: Any) -> list:
            Search.calls += 1
            Search.running += 1
            Search.peak = max(Search.peak, Search.running)
            complement = Search.calls > 2
            await asyncio.sleep(0.05 if complement else 0)
            Search.running -= 1
            return [make_result(_url(Search.calls), "solar", "solar")] if complement else []

    config = PipelineConfig(search_zero_result_fallback=False, search_relevance_gate=False)
    svc, ctx = _services(SlowPages(), Search(), config)
    plan = {"section_targets": {"A": dict(SECTION), "B": dict(SECTION)}}
    data = await collect_section_data(svc, ctx, "solar", plan, {})
    assert Search.peak == 2
    assert data["A"] and data["B"]


async def test_moteur_en_panne_remplace_pendant_la_section(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.services.engine_catalog as catalog_module

    cat = catalog_module.EngineCatalog()
    cat.ingest({"engines": [
        {"name": n, "enabled": True, "categories": ["general"]}
        for n in ("wikipedia search", "naver", "seznam")
    ]})
    monkeypatch.setattr(catalog_module, "engine_catalog", cat)

    class Search(FakeSearch):
        async def search(self, query: str, *args: Any, **kwargs: Any) -> list:
            await super().search(query, *args, **kwargs)
            if "seznam" in (kwargs["engines"] or ""):
                return [make_result(_url(2), "solar", "solar")]
            cat.mark_failure("naver")
            return [make_result(_url(1), "solar", "solar")]

    search = Search()
    svc, ctx = _services(SlowPages(), search, PipelineConfig(cascade_web_engines=1))
    data = await section_research_phase(svc, "q", "S", SECTION, {}, ctx)
    assert [c.engines for c in search.queries] == ["wikipedia search,naver", "seznam"]
    assert [s["url"] for s in data["sources"]] == [_url(1), _url(2)]
