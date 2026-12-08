"""Contrat d'API : enveloppe, session, soldes, relevé, échecs."""

from conftest import appel, TEL_TEST, PIN_TEST


def test_sante(client):
    code, corps = appel(client, "sante")
    assert code == 200
    assert corps["ok"] is True
    assert corps["data"]["base"] is True


def test_action_inconnue(client):
    code, corps = appel(client, "action_qui_nexiste_pas")
    assert code == 404
    assert corps["ok"] is False
    assert corps["error"]["code"] == "ACTION_INCONNUE"


def test_connexion_reussie(client):
    code, corps = appel(client, "connexion", {"telephone": TEL_TEST, "pin": PIN_TEST})
    assert code == 200
    assert corps["ok"] is True
    assert corps["data"]["token"]
    assert corps["data"]["membre"]["user_id"] == "U-TEST"


def test_connexion_mauvais_pin(client):
    code, corps = appel(client, "connexion", {"telephone": TEL_TEST, "pin": "0000"})
    assert corps["ok"] is False
    assert corps["error"]["code"] == "IDENTIFIANTS"


def test_connexion_numero_inconnu_ne_divulgue_rien(client):
    code, corps = appel(client, "connexion",
                        {"telephone": "+22800000000", "pin": "1234"})
    assert corps["ok"] is False
    assert corps["error"]["code"] == "IDENTIFIANTS"


def test_connexion_champs_manquants(client):
    code, corps = appel(client, "connexion", {"telephone": TEL_TEST})
    assert corps["error"]["code"] == "CHAMPS_MANQUANTS"


def test_blocage_apres_cinq_tentatives(client):
    for _ in range(5):
        appel(client, "connexion", {"telephone": TEL_TEST, "pin": "0000"})
    code, corps = appel(client, "connexion", {"telephone": TEL_TEST, "pin": PIN_TEST})
    assert corps["ok"] is False
    assert corps["error"]["code"] == "COMPTE_BLOQUE"


def test_sans_jeton(client):
    code, corps = appel(client, "soldes")
    assert corps["ok"] is False
    assert corps["error"]["code"] == "SESSION_MANQUANTE"


def test_jeton_bidon(client):
    code, corps = appel(client, "soldes", token="jeton-invente")
    assert corps["ok"] is False
    assert corps["error"]["code"] == "SESSION_INVALIDE"


def test_soldes_apres_connexion(client):
    _, c = appel(client, "connexion", {"telephone": TEL_TEST, "pin": PIN_TEST})
    jeton = c["data"]["token"]
    code, corps = appel(client, "soldes", token=jeton)
    assert corps["ok"] is True
    assert corps["data"]["disponible"] == 2500.0
    assert corps["data"]["devise"] == "XOF"


def test_releve_contient_louverture(client):
    _, c = appel(client, "connexion", {"telephone": TEL_TEST, "pin": PIN_TEST})
    code, corps = appel(client, "releve", token=c["data"]["token"])
    assert corps["ok"] is True
    refs = [o["reference"] for o in corps["data"]["operations"]]
    assert "OUV-T" in refs
    assert all(o["effet_sur_solde"] != 0 for o in corps["data"]["operations"])


def test_deconnexion_invalide_le_jeton(client):
    _, c = appel(client, "connexion", {"telephone": TEL_TEST, "pin": PIN_TEST})
    jeton = c["data"]["token"]
    appel(client, "deconnexion", token=jeton)
    code, corps = appel(client, "soldes", token=jeton)
    assert corps["ok"] is False
    assert corps["error"]["code"] == "SESSION_INVALIDE"


def test_connexion_tracee_dans_le_journal(client):
    import os
    import psycopg
    appel(client, "connexion", {"telephone": TEL_TEST, "pin": PIN_TEST})
    with psycopg.connect(os.environ["DATABASE_URL"]) as cn:
        n = cn.execute("SELECT count(*) FROM journal_audit WHERE action='connexion'").fetchone()[0]
    assert n >= 1
