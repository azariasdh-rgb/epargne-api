"""Tableau de bord : structure, soldes, carnets, éligibilité."""

import pytest

from conftest import appel, TEL_TEST, PIN_TEST

BLOCS = {
    "utilisateur", "eligibilite", "retirable", "carnets", "carnet_resume",
    "transactions", "prets", "prets_ouverts", "echeances_a_venir",
    "groupes", "cotisations", "jeux", "agregateur", "mode", "profil",
}


@pytest.fixture()
def connecte(client):
    _, c = appel(client, "connexion", {"telephone": TEL_TEST, "pin": PIN_TEST})
    return client, c["data"]["token"]


def _tdb(connecte):
    cli, jeton = connecte
    code, corps = appel(cli, "tableau_de_bord", token=jeton)
    assert code == 200 and corps["ok"] is True, corps
    return corps["data"]


def test_blocs_presents(connecte):
    d = _tdb(connecte)
    assert set(d.keys()) == BLOCS, set(d.keys()) ^ BLOCS


def test_exige_une_session(client):
    _, corps = appel(client, "tableau_de_bord")
    assert corps["ok"] is False
    assert corps["error"]["code"] == "SESSION_MANQUANTE"


def test_utilisateur_reflete_les_soldes(connecte):
    u = _tdb(connecte)["utilisateur"]
    assert u["solde"] == 2500.0
    assert u["solde_acompte"] == 0.0
    assert u["user_id"] == "U-TEST"


def test_retirable_egal_le_solde_disponible(connecte):
    d = _tdb(connecte)
    assert d["retirable"] == d["utilisateur"]["solde"]


def test_eligibilite_complete(connecte):
    e = _tdb(connecte)["eligibilite"]
    for cle in ("credibilite", "seuil_pret_auto", "niveau_atteint", "palier_cible",
                "palier_libelle", "plafond_palier", "montant_max",
                "acompte_disponible", "acompte_taux", "eligible", "raisons"):
        assert cle in e, cle
    assert isinstance(e["raisons"], list)


def test_eligibilite_refusee_sans_acompte(connecte):
    """Sans acompte, le montant atteignable est nul et la raison est dite."""
    e = _tdb(connecte)["eligibilite"]
    assert e["montant_max"] == 0
    assert e["eligible"] is False
    assert any("Acompte" in r for r in e["raisons"])


def test_carnets_et_progression(connecte, carnet):
    d = _tdb(connecte)
    assert len(d["carnets"]) == 1
    c = d["carnets"][0]
    assert c["carnet_id"] == "CAR-TEST"
    assert c["nb_cases_cochees"] == 3, "les cases COCHE doivent être comptées"
    assert c["nb_cases_total"] == 12
    assert c["progression"] == pytest.approx(25.0)


def test_resume_carnet(connecte, carnet):
    d = _tdb(connecte)
    r = d["carnet_resume"]
    assert r["actif"] is True
    assert r["carnets"] == 1
    assert r["cases_cochees"] == 3
    assert r["verse"] == 15000.0
    assert r["reste"] == 45000.0


def test_modules_vides_en_production(connecte):
    """Prêts, groupes et cotisations n'ont aucune ligne : tableau vide."""
    d = _tdb(connecte)
    for bloc in ("prets", "prets_ouverts", "echeances_a_venir", "groupes", "cotisations"):
        assert d[bloc] == [], bloc


def test_transactions_refletent_le_journal(connecte):
    d = _tdb(connecte)
    assert len(d["transactions"]) >= 1
    assert all("reference" in t or "tx_id" in t for t in d["transactions"])


def test_profil_conserve_pour_compatibilite(connecte):
    d = _tdb(connecte)
    assert d["profil"]["utilisateur"] == d["utilisateur"]
