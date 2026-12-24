"""Aucun agent navigateur : ni paquet, ni import, ni champ d'API.

L'agent (browser-use) relancait une navigation sans garde SSRF apres un refus
de l'extraction directe, envoyait une telemetrie a un tiers, et n'a abouti
sur aucune des 9 pages ou il a ete lance en production.
"""

import re
from pathlib import Path

RACINE = Path(__file__).resolve().parents[3]
INTERDITS = re.compile(r"^\s*(?:from|import)\s+(browser_use|langchain\w*)", re.MULTILINE)


def test_aucun_import_de_l_agent_ni_de_langchain() -> None:
    fautifs = [
        str(p.relative_to(RACINE))
        for dossier in ("app", "scripts", "tests")
        for p in (RACINE / dossier).rglob("*.py")
        if INTERDITS.search(p.read_text(encoding="utf-8"))
    ]
    assert fautifs == []


def test_dependances_sans_agent_ni_telemetrie() -> None:
    for nom in ("pyproject.toml", "requirements.lock"):
        texte = (RACINE / nom).read_text(encoding="utf-8")
        paquets = re.findall(r'^\s*"?([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?\s*[=<>]=', texte, re.MULTILINE)
        interdits = {"browser-use", "mem0ai", "posthog", "torch", "langsmith"}
        fautifs = [p for p in paquets if p.lower() in interdits or p.lower().startswith("langchain")]
        assert fautifs == [], nom
