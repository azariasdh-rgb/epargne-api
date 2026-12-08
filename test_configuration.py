"""Parité de `config` et `pays_operateurs` avec le backend actuel."""

import pytest

from conftest import appel

CHAMPS = {
    "application", "carnets_modeles", "agregateur", "mode", "pays", "frais",
    "paliers", "types_piece", "verification_sms", "frequences_tontine",
    "redondance", "kkiapay", "securite",
}

FRAIS = {
    "commission_plateforme_taux", "frais_retrait_taux", "acompte_taux",
    "taux_interet_cycle", "duree_cycle_jours", "montant_min_depot",
    "montant_max_depot", "montant_min_retrait", "multiple_montant",
    "penalite_retard_jour",
}


def _config(client):
    code, corps = appel(client, "config")
    assert code == 200 and corps["ok"] is True
    return corps["data"]


def test_config_contient_tous_les_blocs(client):
    d = _config(client)
    assert set(d.keys()) == CHAMPS, set(d.keys()) ^ CHAMPS


def test_application_reprend_les_constantes(client):
    d = _config(client)
    assert d["application"]["devise"] == "XOF"
    assert d["application"]["nom"]


def test_frais_a_dix_entrees(client):
    assert set(_config(client)["frais"].keys()) == FRAIS


def test_frais_viennent_de_la_table_parametres(client):
    """0.04 et 0.01 sont les valeurs réelles du classeur, pas les défauts."""
    f = _config(client)["frais"]
    assert f["commission_plateforme_taux"] == pytest.approx(0.04)
    assert f["frais_retrait_taux"] == pytest.approx(0.01)
    assert f["acompte_taux"] == pytest.approx(0.3)


def test_paliers_et_types_piece(client):
    d = _config(client)
    assert [p["plafond"] for p in d["paliers"]] == [1000, 5000, 20000]
    assert d["types_piece"] == ["CNI", "PASSEPORT", "CARTE_ELECTEUR", "PERMIS"]


def test_pays_filtres_par_agregateur(client):
    """Sous FedaPay (XOF, GNF), aucun pays hors de ces devises ne doit sortir."""
    d = _config(client)
    devises = {"XOF", "GNF"}
    assert d["pays"], "au moins un pays doit être proposé"
    assert all(p["devise"] in devises for p in d["pays"])
    assert all(p["operateurs"] for p in d["pays"])


def test_carnets_actifs_seulement(client):
    modeles = _config(client)["carnets_modeles"]
    assert modeles, "les modèles de carnet doivent être servis"
    for m in modeles:
        assert m["nb_cases"] > 0
        assert m["montant_total_a_verser"] == pytest.approx(m["mise"] * m["nb_cases"])


def test_verification_sms_structure(client):
    v = _config(client)["verification_sms"]
    for cle in ("demande", "obligatoire", "strict", "livre", "modalite",
                "chaine", "preuve_telephone", "passerelle_configuree",
                "longueur_code", "validite_minutes", "max_tentatives",
                "max_demandes", "fenetre_minutes", "avertissement"):
        assert cle in v, cle
    assert 4 <= v["longueur_code"] <= 8


def test_redondance_fermee_par_defaut(client):
    """Le verrou v7.18.11 : pas de bascule silencieuse vers un secours."""
    r = _config(client)["redondance"]
    assert r["active"] is False
    assert r["agregateur"] == ""


def test_pays_operateurs_identique_a_config(client):
    """Les deux routes renvoient le même payload — comportement à préserver."""
    _, a = appel(client, "config")
    _, b = appel(client, "pays_operateurs")
    assert a["data"] == b["data"]


def test_config_accessible_sans_session(client):
    """`config` est publique dans le backend actuel : le site l'appelle avant
    la connexion."""
    code, corps = appel(client, "config")
    assert code == 200 and corps["ok"] is True
