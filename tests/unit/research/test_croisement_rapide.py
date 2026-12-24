"""Croisement des sources vectorise, plongements calcules pendant la collecte.

Mesure du 24/12/2026 : le croisement en Python pur figeait l'API entiere
jusqu'a 124 s par section (901 passages)."""

import asyncio
import os
import random
import subprocess
import sys
import time
from typing import Any

import pytest
from app.agents.intelligent_orchestrator import IntelligentOrchestrator
from app.research.context import ExecutionContext, extract_domain
from app.research.embedding_cache import EMBED_BATCH_SIZE, embed_with_cache, prefetch
from app.research.pipeline_config import PipelineConfig
from app.research.stages.collect import collect_section_data
from app.research.stages.crossref import cross_reference_data
from tests.fakes import FakeExtractorManager, FakeLLM, FakeSearch, make_result

DIM = 24


class ClusteredLLM(FakeLLM):
    """Vecteurs ressemblants par groupe : les similarites couvrent 0 a 1."""

    delay = 0.0
    active = peak = 0

    async def embed(self, texts: list, model: str = "x") -> list:
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
            return [self._vector(t) for t in texts]
        finally:
            self.active -= 1
            await FakeLLM.embed(self, texts, model)

    @staticmethod
    def _vector(text: str) -> list[float]:
        if "nul" in text:
            return [0.0] * DIM
        group = random.Random(text.split()[0])
        own = random.Random(text)
        return [group.uniform(-1, 1) + own.uniform(-0.6, 0.6) for _ in range(DIM)]


def _svc(llm: FakeLLM) -> Any:
    return IntelligentOrchestrator(
        llm, search_client=FakeSearch(), extractor_manager=FakeExtractorManager()
    ).services()


def _items(seed: int, n: int) -> list[dict[str, Any]]:
    r = random.Random(seed)
    return [
        {
            "source": r.choice(["https://a.org/1", "https://www.a.org/2", "https://b.org/1", "https://c.org/x"]),
            "content": f"groupe{r.randrange(3)} passage {r.randrange(n)}" + (" nul" if r.random() < 0.05 else ""),
        }
        for _ in range(n)
    ]


def _reference(section: str, data: list[dict], sections: dict, prior: list[dict]) -> list[dict]:
    """Ancien calcul, passage par passage."""

    def cosine(a: list, b: list) -> float:
        dot = sum(x * y for x, y in zip(a, b))
        na, nb = sum(x * x for x in a) ** 0.5, sum(y * y for y in b) ** 0.5
        return 0.0 if na == 0 or nb == 0 else max(0.0, dot / (na * nb))

    out = []
    for item in data:
        refs: list[dict] = []
        for other, raw in sections.items():
            if other != section:
                refs += [
                    {"section": other, "type": "meme_source", "note": "Même source utilisée"}
                    for x in raw if x.get("source") == item.get("source")
                ]
        domain, vec, seen = extract_domain(item["source"]), ClusteredLLM._vector(item["content"]), set()
        for p in prior:
            if p["domain"] == domain:
                continue
            sim = cosine(vec, p["vec"])
            if 0.75 <= sim <= 0.92:
                seen.add(p["domain"])
                refs.append({
                    "section": p["section"], "type": "corroboration_semantique",
                    "note": f"Confirmé indépendamment par {p['domain']} (similarité {sim:.2f})",
                })
        out.append({**item, "cross_references": refs, "corroboration_count": len(seen)})
        prior.append({"domain": domain, "section": section, "vec": vec})
    return out


async def test_croisement_vectorise_identique_a_l_ancien_calcul() -> None:
    ctx = ExecutionContext("q", config=PipelineConfig())
    svc, sections, prior = _svc(ClusteredLLM()), {}, []
    trouves = 0
    for number, name in enumerate(("A", "B", "C")):
        data = _items(number, 70)
        expected = _reference(name, data, sections, prior)
        got = await cross_reference_data(svc, name, data, ctx)
        assert got == expected
        trouves += sum(e["corroboration_count"] for e in expected)
        sections[name] = got
        ctx.final_content["sections"][name] = {"raw_data": got}
    assert trouves > 50  # le jeu couvre bien des corroborations


async def test_croisement_de_nombreux_passages_ne_fige_pas_le_service() -> None:
    class Big(FakeLLM):
        async def embed(self, texts: list, model: str = "x") -> list:
            return [[random.random() for _ in range(1024)] for _ in texts]

    ctx = ExecutionContext("q", config=PipelineConfig(corroboration_min_similarity=0.99, corroboration_max_similarity=1.0))
    data = [{"source": f"https://s{i % 9}.org/{i}", "content": f"p{i}"} for i in range(700)]
    await embed_with_cache(Big(), ctx.embedding_cache, [d["content"] for d in data])
    lag, stop = 0.0, False

    async def watch() -> None:
        nonlocal lag
        while not stop:
            t = time.perf_counter()
            await asyncio.sleep(0.01)
            lag = max(lag, time.perf_counter() - t)

    watcher = asyncio.create_task(watch())
    started = time.perf_counter()
    await cross_reference_data(_svc(FakeLLM()), "A", data, ctx)
    stop = True
    await watcher
    assert time.perf_counter() - started < 5  # 25 s en Python pur
    assert lag < 1


async def test_plongements_anticipes_partages_avec_la_redaction() -> None:
    """Un texte deja en route n'est pas renvoye : l'appelant attend le lot."""
    llm = ClusteredLLM()
    llm.delay = 0.05
    ctx = ExecutionContext("q", config=PipelineConfig())
    texts = [f"groupe1 t{i}" for i in range(EMBED_BATCH_SIZE + 10)]
    early = asyncio.create_task(prefetch(llm, ctx.embedding_cache, texts))
    await asyncio.sleep(0.01)
    vectors = await embed_with_cache(llm, ctx.embedding_cache, texts[:5] + ["groupe2 nouveau"])
    await early
    assert len(vectors) == 6
    sent = [t for c in llm.calls_for(kind="embed") for t in c.texts]
    assert sorted(sent) == sorted([*texts, "groupe2 nouveau"])


async def test_lots_simultanes_bornes() -> None:
    llm = ClusteredLLM()
    llm.delay = 0.02
    ctx = ExecutionContext("q", config=PipelineConfig())
    await embed_with_cache(llm, ctx.embedding_cache, [f"g t{i}" for i in range(EMBED_BATCH_SIZE * 8)])
    assert llm.peak == 3


@pytest.mark.parametrize("cause", ["echec", "annulation"])
async def test_anticipation_perdue_reprise_par_la_redaction(cause: str) -> None:
    class Flaky(ClusteredLLM):
        first = True

        async def embed(self, texts: list, model: str = "x") -> list:
            if self.first:
                self.first = False
                await asyncio.sleep(0.03)
                raise RuntimeError("incident passager")
            return await super().embed(texts, model)

    llm, ctx = Flaky(), ExecutionContext("q", config=PipelineConfig())
    early = asyncio.create_task(prefetch(llm, ctx.embedding_cache, ["g a", "g b"]))
    await asyncio.sleep(0.01)
    wanted = asyncio.create_task(embed_with_cache(llm, ctx.embedding_cache, ["g a"]))
    await asyncio.sleep(0)
    if cause == "annulation":
        early.cancel()
    assert len(await wanted) == 1
    await asyncio.gather(early, return_exceptions=True)
    assert ctx.embedding_cache.failure is None  # l'anticipation ne condamne pas la suite


async def test_annuler_la_recherche_arrete_les_plongements_anticipes() -> None:
    llm, ctx = ClusteredLLM(), ExecutionContext("q", config=PipelineConfig())
    llm.delay = 30
    ctx.embedding_cache.prefetch_later(llm, ["g a"])
    await asyncio.sleep(0)
    await ctx.embedding_cache.close()
    assert ctx.embedding_cache.tasks == set()
    assert llm.active == 0


async def test_la_collecte_lance_les_plongements_sans_les_attendre() -> None:
    llm = ClusteredLLM()
    llm.delay = 30
    page = "Solar energy passage de fond. " * 40
    orch = IntelligentOrchestrator(
        llm,
        search_client=FakeSearch(default=[make_result("https://ex.org/a", "T", "s")]),
        extractor_manager=FakeExtractorManager({"https://ex.org/a": page}),
    )
    ctx = ExecutionContext("solar energy", config=PipelineConfig())
    config = {"objectives": ["solar"], "key_questions": ["solar"], "depth": "light"}
    plan = {"search_strategy": {"sources_per_section": 1}, "section_targets": {"A": config}}
    data = await asyncio.wait_for(
        collect_section_data(orch.services(), ctx, "solar energy", plan, {"sources": []}), 10
    )
    await asyncio.sleep(0)
    assert data["A"]
    assert llm.active == 1
    await ctx.embedding_cache.close()


async def test_fin_de_requete_arrete_les_plongements(monkeypatch: pytest.MonkeyPatch) -> None:
    llm = ClusteredLLM()
    llm.delay = 30
    orch = IntelligentOrchestrator(
        llm, search_client=FakeSearch(), extractor_manager=FakeExtractorManager()
    )
    ctx = ExecutionContext("q", config=PipelineConfig())

    async def stages(*_args: Any) -> dict:
        ctx.embedding_cache.prefetch_later(llm, ["g a"])
        await asyncio.sleep(0)
        raise RuntimeError("panne")

    monkeypatch.setattr(orch, "_run_stages", stages)
    with pytest.raises(RuntimeError, match="panne"):
        await orch._run_pipeline("q", None, ctx)
    assert ctx.embedding_cache.tasks == set() and llm.active == 0


async def test_nombre_de_vecteurs_inattendu_est_un_echec() -> None:
    class Short(FakeLLM):
        async def embed(self, texts: list, model: str = "x") -> list:
            return []

    ctx = ExecutionContext("q", config=PipelineConfig())
    with pytest.raises(ValueError, match="0 vecteur"):
        await embed_with_cache(Short(), ctx.embedding_cache, ["a"])
    assert ctx.embedding_cache.failure


def test_numpy_est_regle_avant_son_chargement_par_le_service() -> None:
    """numpy lit ces variables a son import : un module qui l'importerait plus
    tot rendrait le reglage de vectors.py sans effet."""
    script = (
        "import os, sys\n"
        "class Hook:\n"
        "    def find_spec(self, name, path, target=None):\n"
        "        if name == 'numpy':\n"
        "            print('REGLAGE', os.environ.get('NUMPY_MADVISE_HUGEPAGE'),"
        " os.environ.get('OPENBLAS_NUM_THREADS'))\n"
        "            sys.meta_path.remove(self)\n"
        "sys.meta_path.insert(0, Hook())\n"
        "import app.main\n"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("NUMPY_MADVISE_HUGEPAGE", "OPENBLAS_NUM_THREADS")}
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, env=env, timeout=60, check=True
    )
    assert "REGLAGE 0 1" in done.stdout
