"""Dépôt, retrait, idempotence, restitution sur échec.

Le test central est `test_retrait_echoue_rend_exactement_le_montant` :
il reproduit le défaut constaté en production, où trois retraits échoués
avaient débité les membres sans rien rendre.
"""

import os

import psycopg
import pytest

import db

from conftest import appel, TEL_TEST, PIN_TEST


@pytest.fixture()
def connecte(client):
    _, c = appel(client, "connexion", {"telephone": TEL_TEST, "pin": PIN_TEST})
    return client, c["data"]["token"]


def solde(dsn, ancien="U-TEST", nature="membre_disponible"):
    with psycopg.connect(dsn) as cn:
        return float(cn.execute(
            "SELECT c.solde FROM comptes c JOIN membres m ON m.membre_id=c.membre_id "
            "WHERE m.ancien_user_id=%s AND c.nature=%s", (ancien, nature)).fetchone()[0])


def solde_plateforme(dsn, nature):
    with psycopg.connect(dsn) as cn:
        r = cn.execute("SELECT solde FROM comptes WHERE code=%s",
                       ("PLATEFORME-" + nature.upper(),)).fetchone()
        return float(r[0]) if r else 0.0


# --------------------------------------------------------------- dépôt ---

def test_depot_initie_ne_credite_pas(connecte, dsn):
    cli, jeton = connecte
    avant = solde(dsn)
    _, r = appel(cli, "initier_depot", {"montant": 5000, "cle_idempotence": "dep-cle-0001"}, jeton)
    assert r["ok"] is True
    assert r["data"]["statut"] == "EN_ATTENTE"
    assert solde(dsn) == avant, "un dépôt initié ne doit pas créditer"


def test_depot_rejoue_ne_cree_quune_operation(connecte, dsn):
    cli, jeton = connecte
    _, a = appel(cli, "initier_depot", {"montant": 5000, "cle_idempotence": "dep-cle-0002"}, jeton)
    _, b = appel(cli, "initier_depot", {"montant": 5000, "cle_idempotence": "dep-cle-0002"}, jeton)
    assert a["data"]["reference"] == b["data"]["reference"]
    assert b["data"]["rejoue"] is True
    with psycopg.connect(dsn) as cn:
        n = cn.execute("SELECT count(*) FROM operations WHERE reference=%s",
                       (a["data"]["reference"],)).fetchone()[0]
    assert n == 1


def test_cle_idempotence_obligatoire(connecte):
    cli, jeton = connecte
    _, r = appel(cli, "initier_depot", {"montant": 5000}, jeton)
    assert r["ok"] is False
    assert r["error"]["code"] == "CLE_MANQUANTE"


def test_montant_invalide(connecte):
    cli, jeton = connecte
    for mauvais in (0, -100, "abc", None):
        _, r = appel(cli, "initier_depot",
                     {"montant": mauvais, "cle_idempotence": "dep-cle-0003"}, jeton)
        assert r["ok"] is False
        assert r["error"]["code"] == "MONTANT_INVALIDE"


def test_finalisation_credite_le_net(connecte, dsn):
    from domaines import argent
    cli, jeton = connecte
    avant = solde(dsn)
    _, r = appel(cli, "initier_depot", {"montant": 10000, "cle_idempotence": "dep-cle-0004"}, jeton)
    ref = r["data"]["reference"]

    with db.connecter() as cn:
        argent.finaliser_depot(db.Base(cn), ref, 10000, 500)
        cn.commit()

    assert solde(dsn) == avant + 9500, "le membre doit recevoir le montant net"
    assert solde_plateforme(dsn, "commissions") == 500
    assert solde_plateforme(dsn, "caisse_plateforme") == -10000


def test_finalisation_deux_fois_ne_credite_quune(connecte, dsn):
    from domaines import argent
    cli, jeton = connecte
    _, r = appel(cli, "initier_depot", {"montant": 7000, "cle_idempotence": "dep-cle-0005"}, jeton)
    ref = r["data"]["reference"]

    with db.connecter() as cn:
        base = db.Base(cn)
        argent.finaliser_depot(base, ref, 7000, 0)
        cn.commit()
        apres_1 = solde(dsn)
        argent.finaliser_depot(base, ref, 7000, 0)
        cn.commit()
        apres_2 = solde(dsn)

    assert apres_1 == apres_2, "un dépôt déjà crédité ne doit pas l'être deux fois"


# -------------------------------------------------------------- retrait ---

def test_retrait_reserve_le_montant(connecte, dsn):
    cli, jeton = connecte
    avant = solde(dsn)
    _, r = appel(cli, "initier_retrait", {"montant": 1000, "cle_idempotence": "ret-cle-0001"}, jeton)
    assert r["ok"] is True
    assert r["data"]["statut"] == "EN_ATTENTE"
    assert solde(dsn) == avant - 1000
    assert solde_plateforme(dsn, "attente_verification") == 1000


def test_retrait_solde_insuffisant(connecte, dsn):
    cli, jeton = connecte
    _, r = appel(cli, "initier_retrait",
                 {"montant": 400000, "cle_idempotence": "ret-cle-0002"}, jeton)
    assert r["ok"] is False
    assert r["error"]["code"] == "SOLDE_INSUFFISANT"


def test_retrait_echoue_rend_exactement_le_montant(connecte, dsn):
    """Le défaut de production ne doit pas être reproduit."""
    from domaines import argent
    cli, jeton = connecte
    avant = solde(dsn)

    _, r = appel(cli, "initier_retrait", {"montant": 1500, "cle_idempotence": "ret-cle-0003"}, jeton)
    ref = r["data"]["reference"]
    assert solde(dsn) == avant - 1500

    with db.connecter() as cn:
        base = db.Base(cn)
        argent.annuler_retrait(base, ref, "opérateur indisponible")
        cn.commit()

    assert solde(dsn) == avant, "le montant réservé doit être intégralement rendu"
    assert solde_plateforme(dsn, "attente_verification") == 0


def test_annulation_deux_fois_ne_rend_quune(connecte, dsn):
    from domaines import argent
    cli, jeton = connecte
    avant = solde(dsn)
    _, r = appel(cli, "initier_retrait", {"montant": 800, "cle_idempotence": "ret-cle-0004"}, jeton)
    ref = r["data"]["reference"]

    with db.connecter() as cn:
        base = db.Base(cn)
        argent.annuler_retrait(base, ref)
        cn.commit()
        argent.annuler_retrait(base, ref)
        cn.commit()

    assert solde(dsn) == avant


def test_retrait_reussi_sort_de_caisse(connecte, dsn):
    from domaines import argent
    cli, jeton = connecte
    avant = solde(dsn)
    _, r = appel(cli, "initier_retrait", {"montant": 600, "cle_idempotence": "ret-cle-0005"}, jeton)
    ref = r["data"]["reference"]

    with db.connecter() as cn:
        base = db.Base(cn)
        argent.finaliser_retrait(base, ref)
        cn.commit()

    assert solde(dsn) == avant - 600
    assert solde_plateforme(dsn, "attente_verification") == 0
    assert solde_plateforme(dsn, "caisse_plateforme") == 600


# ------------------------------------------------------- invariants ---

def test_journal_toujours_equilibre(connecte, dsn):
    cli, jeton = connecte
    appel(cli, "initier_depot", {"montant": 3000, "cle_idempotence": "dep-cle-0010"}, jeton)
    appel(cli, "initier_retrait", {"montant": 500, "cle_idempotence": "ret-cle-0010"}, jeton)
    with psycopg.connect(dsn) as cn:
        total = cn.execute("SELECT coalesce(sum(montant),0) FROM ecritures").fetchone()[0]
        desq = cn.execute("SELECT count(*) FROM operations_desequilibrees").fetchone()[0]
        ecarts = cn.execute("SELECT count(*) FROM soldes_verifies WHERE ecart <> 0").fetchone()[0]
    assert float(total) == 0.0
    assert desq == 0
    assert ecarts == 0
