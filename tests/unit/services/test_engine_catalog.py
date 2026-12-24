"""Tests de app.services.engine_catalog (constat C78). Aucun appel reseau."""

from typing import Any

import pytest
from app.services.engine_catalog import (
    AXIS_PREFERENCE,
    FAILURE_COOLDOWN_SECONDS,
    EngineCatalog,
)


def _engine(name: str, *cats: str, enabled: bool = True) -> dict[str, Any]:
    return {"name": name, "categories": list(cats), "enabled": enabled}


CONFIG: dict[str, Any] = {
    "engines": [
        _engine("wikipedia search", "general"),
        _engine("duckduckgo", "general", "web"),
        _engine("brave", "general"),
        _engine("startpage", "general"),
        _engine("google scholar", "science"),
        _engine("arxiv", "science"),
        _engine("pubmed", "science"),
        _engine("semantic scholar", "science"),
        _engine("github", "it", "repos"),
        _engine("stackoverflow", "it", "q&a"),
        _engine("pypi", "packages"),
        _engine("google news", "news"),
        _engine("wikipedia", "wikimedia"),
        _engine("wikidata", "wikimedia"),
        _engine("bing images", "images"),
        _engine("soundcloud", "music"),
        _engine("deepl", "general"),
        _engine("pirate", "files", enabled=True),
        _engine("desactive", "general", enabled=False),
        {"categories": ["general"], "enabled": True},
    ]
}


class Horloge:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def horloge() -> Horloge:
    return Horloge()


@pytest.fixture
def catalogue(horloge: Horloge) -> EngineCatalog:
    cat = EngineCatalog(clock=horloge)
    assert cat.ingest(CONFIG) is True
    return cat


# --- ingest ---------------------------------------------------------------


def test_ingest_filtre_categories_et_moteurs_exclus(catalogue: EngineCatalog) -> None:
    noms = set(catalogue._engines)
    assert "bing images" not in noms
    assert "soundcloud" not in noms
    assert "deepl" not in noms
    assert "pirate" not in noms
    assert "desactive" not in noms
    assert "github" in noms
    assert catalogue.available is True


def test_ingest_vide_ou_sans_moteur() -> None:
    cat = EngineCatalog()
    assert cat.ingest({}) is False
    assert cat.ingest({"engines": []}) is False
    assert cat.available is False


def test_ingest_vide_l_etat_avant_remplissage() -> None:
    cat = EngineCatalog()
    cat.ingest(CONFIG)
    cat.ingest({"engines": [_engine("arxiv", "science")]})
    assert list(cat._engines) == ["arxiv"]


def test_ingest_vide_apres_un_chargement_reussi_rend_indisponible() -> None:
    cat = EngineCatalog()
    cat.ingest(CONFIG)
    assert cat.ingest({"engines": []}) is False
    assert cat.available is False
    assert cat.cascade() == []


# --- load ------------------------------------------------------------------


class FauxSearxng:
    def __init__(self, reponses: list[Any]) -> None:
        self.reponses = list(reponses)
        self.appels = 0

    async def __call__(self, base_url: str, timeout: float) -> dict[str, Any]:
        self.appels += 1
        rep = self.reponses.pop(0)
        if isinstance(rep, Exception):
            raise rep
        return rep


async def _sans_attente(_: float) -> None:
    return None


async def test_load_reussit_du_premier_coup(monkeypatch: pytest.MonkeyPatch) -> None:
    cat = EngineCatalog()
    faux = FauxSearxng([CONFIG])
    monkeypatch.setattr(cat, "_fetch_config", faux)
    assert await cat.load("http://searxng:8080", sleep=_sans_attente) is True
    assert faux.appels == 1
    assert cat.available


async def test_load_retente_quand_searxng_n_est_pas_pret(monkeypatch: pytest.MonkeyPatch) -> None:
    cat = EngineCatalog()
    faux = FauxSearxng([ConnectionError("pas pret"), ConnectionError("pas pret"), CONFIG])
    monkeypatch.setattr(cat, "_fetch_config", faux)
    attentes: list[float] = []

    async def sleep(s: float) -> None:
        attentes.append(s)

    assert await cat.load("http://searxng:8080", retries=3, delay=2.0, sleep=sleep) is True
    assert faux.appels == 3
    assert attentes == [2.0, 4.0]
    assert cat.available


async def test_load_abandonne_apres_les_tentatives(monkeypatch: pytest.MonkeyPatch) -> None:
    cat = EngineCatalog()
    faux = FauxSearxng([ConnectionError("x")] * 3)
    monkeypatch.setattr(cat, "_fetch_config", faux)
    assert await cat.load("http://searxng:8080", retries=3, sleep=_sans_attente) is False
    assert faux.appels == 3
    assert cat.available is False
    assert cat.cascade() == []


async def test_load_reponse_sans_moteur_est_un_echec(monkeypatch: pytest.MonkeyPatch) -> None:
    cat = EngineCatalog()
    faux = FauxSearxng([{"engines": []}, CONFIG])
    monkeypatch.setattr(cat, "_fetch_config", faux)
    assert await cat.load("http://s", retries=2, sleep=_sans_attente) is True
    assert faux.appels == 2


async def test_ensure_loaded_ne_recharge_pas_un_catalogue_charge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cat = EngineCatalog()
    faux = FauxSearxng([CONFIG])
    monkeypatch.setattr(cat, "_fetch_config", faux)
    await cat.load("http://s", sleep=_sans_attente)
    assert await cat.ensure_loaded(sleep=_sans_attente) is True
    assert faux.appels == 1


async def test_ensure_loaded_retente_un_catalogue_vide(monkeypatch: pytest.MonkeyPatch) -> None:
    cat = EngineCatalog()
    faux = FauxSearxng([ConnectionError("x"), CONFIG])
    monkeypatch.setattr(cat, "_fetch_config", faux)
    assert await cat.load("http://s", retries=1, sleep=_sans_attente) is False
    assert await cat.ensure_loaded(sleep=_sans_attente) is True
    assert cat.available


async def test_ensure_loaded_sans_url_connue() -> None:
    assert await EngineCatalog().ensure_loaded() is False


def test_catalogue_non_charge() -> None:
    cat = EngineCatalog()
    assert cat.available is False
    assert cat.cascade() == []


# --- axes et cascade ----------------------------------------------------------


def test_axis_of(catalogue: EngineCatalog) -> None:
    assert catalogue.axis_of("duckduckgo") == "generaliste"
    assert catalogue.axis_of("arxiv") == "academique"
    assert catalogue.axis_of("github") == "technique"
    assert catalogue.axis_of("wikipedia") == "encyclopedique"
    assert catalogue.axis_of("google news") == "actualite"
    assert catalogue.axis_of("moteur inconnu") == "generaliste"


def test_cascade_respecte_l_ordre_de_preference_et_le_plafond(catalogue: EngineCatalog) -> None:
    sel = catalogue.cascade(per_axis=2)
    generaliste = [n for n in sel if catalogue.axis_of(n) == "generaliste"]
    assert generaliste == ["wikipedia search", "brave"]
    academique = [n for n in sel if catalogue.axis_of(n) == "academique"]
    assert academique == ["google scholar", "semantic scholar"]
    technique = [n for n in sel if catalogue.axis_of(n) == "technique"]
    assert technique == ["github", "stackoverflow"]


def test_cascade_filtre_par_axes(catalogue: EngineCatalog) -> None:
    sel = catalogue.cascade(per_axis=5, axes=["academique"])
    assert set(sel) == {"google scholar", "semantic scholar", "pubmed", "arxiv"}


def test_cascade_moteur_hors_preference_passe_apres(horloge: Horloge) -> None:
    cat = EngineCatalog(clock=horloge)
    cat.ingest(
        {
            "engines": [
                _engine("zzz", "science"),
                _engine("aaa", "science"),
                _engine("arxiv", "science"),
            ]
        }
    )
    assert cat.cascade(per_axis=3) == ["arxiv", "aaa", "zzz"]


# --- mise a l'ecart et rehabilitation ---------------------------------------


def test_moteur_en_echec_est_ecarte_et_remplace(catalogue: EngineCatalog) -> None:
    avant = catalogue.cascade(per_axis=2, axes=["generaliste"])
    assert avant[0] == "wikipedia search"
    catalogue.mark_failure("Wikipedia Search", "suspendu")
    apres = catalogue.cascade(per_axis=2, axes=["generaliste"])
    assert "wikipedia search" not in apres
    assert len(apres) == 2


def test_rehabilitation_apres_cooldown(catalogue: EngineCatalog, horloge: Horloge) -> None:
    catalogue.mark_failure("wikipedia search")
    horloge.t += FAILURE_COOLDOWN_SECONDS - 1
    assert "wikipedia search" not in catalogue.cascade(per_axis=1, axes=["generaliste"])
    horloge.t += 2
    assert catalogue.cascade(per_axis=1, axes=["generaliste"]) == ["wikipedia search"]
    assert "wikipedia search" not in catalogue._failures


def test_rehabilitation_immediate_sur_succes(catalogue: EngineCatalog) -> None:
    catalogue.mark_failure("wikipedia search")
    catalogue.mark_success("WIKIPEDIA SEARCH")
    assert catalogue.cascade(per_axis=1, axes=["generaliste"]) == ["wikipedia search"]


def test_mark_failure_et_success_sur_nom_inconnu(catalogue: EngineCatalog) -> None:
    catalogue.mark_failure("inconnu")
    catalogue.mark_success("inconnu")
    assert catalogue._failures == {}


def test_tous_les_moteurs_d_un_axe_en_echec_vide_l_axe(catalogue: EngineCatalog) -> None:
    for n in ("google scholar", "semantic scholar", "pubmed", "arxiv"):
        catalogue.mark_failure(n)
    assert catalogue.cascade(per_axis=3, axes=["academique"]) == []


def test_preferences_ne_contiennent_pas_de_doublons() -> None:
    for axe, noms in AXIS_PREFERENCE.items():
        assert len(noms) == len(set(noms)), axe


# --- index web de l'axe generaliste ------------------------------------------

WEB_CONFIG: dict[str, Any] = {
    "engines": [
        _engine(n, "general")
        for n in ("wikipedia search", "wiby", "wikibooks", "yahoo", "naver", "seznam", "google", "bing")
    ]
    + [_engine("arxiv", "science")]
}


@pytest.fixture
def web(horloge: Horloge) -> EngineCatalog:
    cat = EngineCatalog(clock=horloge)
    cat.ingest(WEB_CONFIG)
    return cat


def test_axe_generaliste_interroge_des_index_web(web: EngineCatalog) -> None:
    sel = web.cascade(per_axis=3, axes=["generaliste"], web=3)
    assert sel == ["wikipedia search", "yahoo", "naver", "seznam"]


def test_index_web_en_panne_remplace_par_le_suivant(web: EngineCatalog) -> None:
    web.mark_failure("seznam", "suspendu")
    sel = web.cascade(per_axis=3, axes=["generaliste"], web=3)
    assert sel == ["wikipedia search", "yahoo", "naver", "google"]


def test_bing_jamais_choisi(web: EngineCatalog) -> None:
    for name in ("yahoo", "naver", "seznam", "google"):
        web.mark_failure(name)
    assert "bing" not in web.cascade(per_axis=3, axes=["generaliste"], web=3)


def test_sans_index_web_disponible_l_axe_reste_servi(web: EngineCatalog) -> None:
    for name in ("yahoo", "naver", "seznam", "google"):
        web.mark_failure(name)
    sel = web.cascade(per_axis=3, axes=["generaliste"], web=3)
    assert sel == ["wikipedia search", "wiby", "wikibooks"]


def test_index_web_ne_touche_pas_les_autres_axes(web: EngineCatalog) -> None:
    assert web.cascade(per_axis=3, axes=["academique"], web=3) == ["arxiv"]


def test_axe_specialise_accompagne_d_un_index_web(web: EngineCatalog) -> None:
    """Google Scholar, PubMed et les moteurs d'actualite refusent souvent : sans
    index du web, la section n'avait qu'arxiv et crossref (24/12/2026)."""
    assert web.cascade(per_axis=3, axes=["academique"], web=3, web_beside=1) == ["arxiv", "yahoo"]
    web.mark_failure("arxiv")
    assert web.cascade(per_axis=3, axes=["academique"], web=3, web_beside=1) == ["yahoo"]


def test_tous_les_axes_ensemble_ne_repetent_pas_les_index(web: EngineCatalog) -> None:
    sel = web.cascade(per_axis=3, web=3, web_beside=1)
    assert len(sel) == len(set(sel)) == 5  # wikipedia search, trois index, arxiv


def test_index_web_occupe_laisse_la_place_aux_libres(web: EngineCatalog) -> None:
    """Un moteur a 20 s d'attente ne retarde pas une recherche servie par d'autres."""
    waits = {"yahoo": 20.0}
    sel = web.cascade(per_axis=3, axes=["generaliste"], web=2, wait=lambda n: waits.get(n, 0.0))
    assert sel == ["wikipedia search", "naver", "seznam"]
    sel = web.cascade(per_axis=3, axes=["generaliste"], web=3, wait=lambda n: waits.get(n, 0.0))
    assert "yahoo" not in sel


def test_trois_sections_simultanees_gardent_les_meilleurs_index(web: EngineCatalog) -> None:
    """Attendre 8 s vaut mieux qu'une section servie par le seul index faible."""
    waits = {"yahoo": 8.0, "naver": 8.0}
    sel = web.cascade(per_axis=3, axes=["generaliste"], web=2, wait=lambda n: waits.get(n, 0.0))
    assert sel == ["wikipedia search", "yahoo", "naver"]
