"""Lot dépôt : contrat du site, idempotence, crédit, webhook.

Aucun appel réseau réel : `paiements.requete` est remplacé par un faux FedaPay
qui enregistre les appels reçus. On vérifie donc exactement ce qui partirait
vers https://api.fedapay.com, y compris le corps de la création et le second
appel `/token`.
"""

import hmac
import json

import psycopg
import pytest

import db
import paiements

from conftest import appel, TEL_TEST, PIN_TEST

CLE_LIVE = "sk_live_" + "x" * 30
CLE_TEST = "sk_test_" + "x" * 30
SECRET = "whsec_test_123"


# --------------------------------------------------------------- outillage --

class FauxFedaPay:
    """Remplace paiements.requete. Enregistre tout, ne sort jamais du process."""

    def __init__(self):
        self.appels = []
        self.statut = "pending"
        self.creation_ok = True
        self.token_ok = True
        self.montant_recu = None

    def __call__(self, methode, url, entetes, corps=None, delai=20):
        self.appels.append({"methode": methode, "url": url,
                            "entetes": dict(entetes or {}),
                            "corps": json.loads(corps) if corps else None})
        if methode == "POST" and url.endswith("/transactions"):
            if not self.creation_ok:
                return 402, {"message": "Compte marchand non validé"}, "{}"
            return 201, {"v1/transaction": {"id": 987654, "status": "pending"}}, "{}"
        if methode == "POST" and url.endswith("/token"):
            if not self.token_ok:
                return 500, None, ""
            return 200, {"token": {"id": 55, "token": "tok_abc",
                                   "url": "https://process.fedapay.com/abc"}}, "{}"
        if methode == "GET" and "/transactions/" in url:
            return 200, {"v1/transaction": {"id": 987654,
                                            "status": self.statut,
                                            "amount": self.montant_recu}}, "{}"
        if methode == "GET" and "/transactions?" in url:
            return 200, {"v1/transaction": []}, "{}"
        return 404, None, ""

    @property
    def creations(self):
        return [a for a in self.appels if a["methode"] == "POST"
                and a["url"].endswith("/transactions")]


@pytest.fixture()
def faux(monkeypatch):
    faux = FauxFedaPay()
    monkeypatch.setattr(paiements, "requete", faux)
    monkeypatch.setenv("FEDAPAY_SECRET_KEY_TEST", CLE_TEST)
    monkeypatch.setenv("FEDAPAY_SECRET_KEY_LIVE", CLE_LIVE)
    monkeypatch.setenv("FEDAPAY_WEBHOOK_SECRET_TEST", SECRET)
    monkeypatch.setenv("FEDAPAY_WEBHOOK_SECRET_LIVE", SECRET)
    monkeypatch.delenv("MODE_TEST", raising=False)
    return faux


@pytest.fixture()
def connecte(client):
    _, c = appel(client, "connexion", {"telephone": TEL_TEST, "pin": PIN_TEST})
    return client, c["data"]["token"]


def solde(dsn, nature="membre_disponible"):
    with psycopg.connect(dsn) as cn:
        r = cn.execute(
            "SELECT c.solde FROM comptes c JOIN membres m ON m.membre_id=c.membre_id "
            "WHERE m.ancien_user_id='U-TEST' AND c.nature=%s", (nature,)).fetchone()
        return float(r[0]) if r else 0.0


def operations(dsn):
    with psycopg.connect(dsn) as cn:
        return cn.execute(
            "SELECT reference, statut, montant, agregateur, reference_externe "
            "FROM operations WHERE type='depot' ORDER BY operation_id").fetchall()


def equilibre(dsn):
    with psycopg.connect(dsn) as cn:
        return float(cn.execute(
            "SELECT COALESCE(sum(montant),0) FROM ecritures").fetchone()[0])


def depot(cli, jeton, montant=5000, cle="PAY-abcdef123456", **extra):
    donnees = {"montant": montant, "pays": "TG", "operateur_code": "TG_TMONEY",
               "idempotency_key": cle}
    donnees.update(extra)
    return appel(cli, "initier_depot", donnees, jeton)


# ------------------------------------------------------- ouverture guichet --

def test_guichet_retourne_le_contrat_du_site(faux, connecte, dsn):
    cli, jeton = connecte
    avant = solde(dsn)
    _, r = depot(cli, jeton)

    assert r["ok"] is True, r
    d = r["data"]
    # Ce que le site lit réellement : ouvrirPaiement(data) + Store.attentePaiement
    for champ in ("tx_id", "mode_paiement", "payment_url", "montant"):
        assert d.get(champ), "champ manquant pour le site : " + champ
    assert d["mode_paiement"] == "REDIRECT"
    assert d["payment_url"].startswith("https://process.fedapay.com/")
    assert d["tx_id"].startswith("TX")
    assert solde(dsn) == avant, "ouvrir un guichet ne doit RIEN créditer"
    assert equilibre(dsn) == 0, "aucune écriture ne doit exister avant paiement"


def test_creation_envoie_le_bon_corps(faux, connecte):
    cli, jeton = connecte
    depot(cli, jeton, montant=5000)

    corps = faux.creations[0]["corps"]
    assert corps["amount"] == 5000
    assert corps["currency"] == {"iso": "XOF"}
    assert corps["mode"] == "togocel"          # mapping TG_TMONEY → FedaPay
    assert corps["custom_metadata"]["tx_id"].startswith("TX")
    assert corps["merchant_reference"].startswith("DEP-")
    assert corps["customer"]["phone_number"]["country"] == "tg"
    # Deux appels : la transaction puis son jeton de paiement.
    assert len(faux.appels) == 2
    assert faux.appels[1]["url"].endswith("/transactions/987654/token")
    assert faux.appels[0]["entetes"]["Authorization"] == "Bearer " + CLE_TEST


def test_cle_privee_jamais_dans_les_journaux(faux, connecte, caplog):
    cli, jeton = connecte
    depot(cli, jeton)
    assert CLE_TEST not in caplog.text


def test_refus_du_prestataire_ne_debite_rien(faux, connecte, dsn):
    faux.creation_ok = False
    cli, jeton = connecte
    avant = solde(dsn)
    _, r = depot(cli, jeton)

    assert r["ok"] is False
    assert r["error"]["code"] == "ERREUR_AGREGATEUR"
    # Le message public ne contient pas le détail technique du prestataire.
    assert "402" not in r["error"]["message"]
    assert solde(dsn) == avant
    assert [o[1] for o in operations(dsn)] == ["ECHOUEE"]


def test_lien_indisponible_marque_echec(faux, connecte, dsn):
    faux.token_ok = False
    cli, jeton = connecte
    _, r = depot(cli, jeton)
    assert r["ok"] is False
    assert r["error"]["code"] == "ERREUR_AGREGATEUR"
    assert [o[1] for o in operations(dsn)] == ["ECHOUEE"]


def test_rejeu_ne_cree_quun_guichet(faux, connecte, dsn):
    cli, jeton = connecte
    _, a = depot(cli, jeton, cle="PAY-rejeu-000001")
    _, b = depot(cli, jeton, cle="PAY-rejeu-000001")

    assert a["data"]["tx_id"] == b["data"]["tx_id"]
    assert b["data"]["rejoue"] is True
    assert a["data"]["payment_url"] == b["data"]["payment_url"]
    assert len(faux.creations) == 1, "un rejeu ne doit pas rouvrir de guichet"
    assert len(operations(dsn)) == 1


def test_rejeu_montant_different_refuse(faux, connecte):
    cli, jeton = connecte
    depot(cli, jeton, montant=5000, cle="PAY-rejeu-000002")
    _, r = depot(cli, jeton, montant=9000, cle="PAY-rejeu-000002")
    assert r["ok"] is False
    assert r["error"]["code"] == "IDEMPOTENCE_INCOHERENTE"


def test_cle_obligatoire(faux, connecte):
    cli, jeton = connecte
    _, r = appel(cli, "initier_depot", {"montant": 5000, "pays": "TG",
                                        "operateur_code": "TG_TMONEY"}, jeton)
    assert r["ok"] is False
    assert r["error"]["code"] == "CLE_MANQUANTE"


@pytest.mark.parametrize("mauvais", [0, -100, "abc", None, 100, 1000000, 5003])
def test_montants_refuses(faux, connecte, mauvais):
    cli, jeton = connecte
    _, r = depot(cli, jeton, montant=mauvais, cle="PAY-montant-" + str(mauvais))
    assert r["ok"] is False
    assert r["error"]["code"] in ("MONTANT_INVALIDE", "MONTANT_TROP_ELEVE")


def test_operateur_non_couvert(faux, connecte):
    cli, jeton = connecte
    _, r = depot(cli, jeton, operateur_code="XX_INCONNU")
    assert r["ok"] is False
    assert r["error"]["code"] == "OPERATEUR_NON_SUPPORTE"
    assert faux.appels == [], "aucun appel réseau si l'opérateur est invalide"


def test_pays_inconnu(faux, connecte):
    cli, jeton = connecte
    _, r = depot(cli, jeton, pays="ZZ")
    assert r["ok"] is False
    assert r["error"]["code"] == "PAYS_INCONNU"


# ------------------------------------------------------------ vérification --

def test_approved_credite_le_net(faux, connecte, dsn):
    cli, jeton = connecte
    avant = solde(dsn)
    _, r = depot(cli, jeton, montant=10000)

    faux.statut = "approved"
    faux.montant_recu = 10000
    _, v = appel(cli, "verifier_paiement", {"tx_id": r["data"]["tx_id"]}, jeton)

    assert v["ok"] is True
    assert v["data"]["statut"] == "REUSSIE"
    assert solde(dsn) == avant + 9900          # 1 % de commission
    assert equilibre(dsn) == 0


def test_pending_ne_credite_pas(faux, connecte, dsn):
    cli, jeton = connecte
    avant = solde(dsn)
    _, r = depot(cli, jeton, montant=10000)

    faux.statut = "pending"
    _, v = appel(cli, "verifier_paiement", {"tx_id": r["data"]["tx_id"]}, jeton)

    assert v["data"]["statut"] == "EN_ATTENTE"
    assert solde(dsn) == avant


def test_declined_marque_echec_sans_crediter(faux, connecte, dsn):
    cli, jeton = connecte
    avant = solde(dsn)
    _, r = depot(cli, jeton, montant=10000)

    faux.statut = "declined"
    _, v = appel(cli, "verifier_paiement", {"tx_id": r["data"]["tx_id"]}, jeton)

    assert v["data"]["statut"] == "ECHOUEE"
    assert solde(dsn) == avant
    assert operations(dsn)[0][1] == "ECHOUEE"


def test_sondage_repete_ne_credite_quune_fois(faux, connecte, dsn):
    cli, jeton = connecte
    _, r = depot(cli, jeton, montant=10000)
    faux.statut = "approved"
    faux.montant_recu = 10000

    for _ in range(5):     # le site sonde 40 fois
        appel(cli, "verifier_paiement", {"tx_id": r["data"]["tx_id"]}, jeton)

    assert solde(dsn) == 2500 + 9900
    assert equilibre(dsn) == 0


def test_statut_prestataire_indisponible_reste_en_attente(faux, connecte, monkeypatch):
    cli, jeton = connecte
    _, r = depot(cli, jeton, montant=10000)

    def panne(*a, **k):
        return 0, None, "réseau indisponible"

    monkeypatch.setattr(paiements, "requete", panne)
    _, v = appel(cli, "verifier_paiement", {"tx_id": r["data"]["tx_id"]}, jeton)

    # Surtout pas d'erreur : le site afficherait « action impossible » et le
    # membre paierait une seconde fois.
    assert v["ok"] is True
    assert v["data"]["statut"] == "EN_ATTENTE"


def test_transaction_dun_autre_membre_refusee(faux, connecte, dsn):
    cli, jeton = connecte
    _, r = depot(cli, jeton)
    with psycopg.connect(dsn) as cn:
        cn.execute("UPDATE operations SET membre_id = membre_id WHERE reference LIKE 'DEP-%'")
        cn.execute("UPDATE operations SET ancien_tx_id = 'TX-AUTRE' "
                   "WHERE ancien_tx_id = %s", (r["data"]["tx_id"],))
        cn.commit()
    _, v = appel(cli, "verifier_paiement", {"tx_id": r["data"]["tx_id"]}, jeton)
    assert v["ok"] is False
    assert v["error"]["code"] == "INTROUVABLE"


# ----------------------------------------------------------------- webhook --

def signature(corps, secret=SECRET, t="1700000000"):
    s = hmac.new(secret.encode(), (t + "." + corps).encode(), "sha256").hexdigest()
    return "t=%s,s=%s" % (t, s)


def test_signature_verifiee(faux):
    # `faux` installe aussi FEDAPAY_WEBHOOK_SECRET_TEST : sans secret, la
    # fonction refuse toute signature, ce qui est le comportement voulu.
    corps = '{"name":"transaction.approved"}'
    with db.connecter() as cn:
        base = db.Base(cn)
        assert paiements.signature_valide(base, corps, signature(corps)) is True
        assert paiements.signature_valide(base, corps, "t=1,s=deadbeef") is False
        assert paiements.signature_valide(base, corps, "") is False
        mauvais = hmac.new(b"autre", b"1700000000." + corps.encode(), "sha256").hexdigest()
        assert paiements.signature_valide(base, corps, "t=1700000000,s=" + mauvais) is False


def test_webhook_credite_une_seule_fois(faux, connecte, dsn):
    cli, jeton = connecte
    _, r = depot(cli, jeton, montant=10000)
    faux.statut = "approved"
    faux.montant_recu = 10000

    corps = json.dumps({
        "name": "transaction.approved",
        "object": {"id": 987654,
                   "custom_metadata": {"tx_id": r["data"]["tx_id"]},
                   "status": "approved"},
    })
    entete = signature(corps)

    with db.connecter() as cn:
        base = db.Base(cn)
        ok = paiements.signature_valide(base, corps, entete)
        premier = paiements.traiter_webhook(base, corps, ok)
        cn.commit()
        second = paiements.traiter_webhook(base, corps, ok)
        cn.commit()

    assert premier["statut"] == "REUSSIE" and premier["deja"] is False
    assert second["deja"] is True
    assert solde(dsn) == 2500 + 9900


def test_webhook_transaction_inconnue(faux, connecte):
    corps = json.dumps({"name": "transaction.approved",
                        "object": {"id": 1, "custom_metadata": {"tx_id": "TX-INCONNU"}}})
    with db.connecter() as cn:
        r = paiements.traiter_webhook(db.Base(cn), corps, True)
    assert r["statut"] == "TX_INTROUVABLE"


def test_webhook_corps_illisible(faux, connecte):
    with db.connecter() as cn:
        assert paiements.traiter_webhook(db.Base(cn), "<html>", False)["statut"] == "CORPS_INVALIDE"


# ------------------------------------------------------------ diagnostic ----

def test_diagnostic_ne_divulgue_aucune_cle(faux, connecte):
    cli, jeton = connecte
    code, r = appel(cli, "diagnostic_paiement", {})
    texte = json.dumps(r)
    assert CLE_TEST not in texte and CLE_LIVE not in texte
    assert r["data"]["cles"]["fedapay_cle_test"]["presente"] is True
    assert r["data"]["cles"]["fedapay_cle_test"]["debut"] == "sk_test_"
    assert r["data"]["verification_cle"]["resultat"] == "cle_acceptee"


def test_diagnostic_signale_cle_live_ignoree_en_mode_test(faux, connecte, monkeypatch):
    """Cas réel : une seule clé LIVE, mais le service est resté en mode TEST."""
    monkeypatch.delenv("FEDAPAY_SECRET_KEY_TEST", raising=False)
    cli, jeton = connecte
    _, r = appel(cli, "diagnostic_paiement", {})
    assert r["data"]["cles"]["fedapay_cle_test"]["presente"] is False
    assert r["data"]["cles"]["fedapay_cle_live"]["presente"] is True
    assert any("MODE_TEST=false" in a for a in r["data"]["alertes"])


def test_diagnostic_alerte_aucune_cle(faux, connecte, monkeypatch):
    monkeypatch.delenv("FEDAPAY_SECRET_KEY_TEST", raising=False)
    monkeypatch.delenv("FEDAPAY_SECRET_KEY_LIVE", raising=False)
    cli, jeton = connecte
    _, r = appel(cli, "diagnostic_paiement", {})
    assert r["data"]["cles"]["fedapay_cle_test"]["presente"] is False
    assert any("Aucune clé" in a for a in r["data"]["alertes"])
    assert r["data"]["verification_cle"]["tentee"] is False


def test_une_seule_cle_live_suffit_en_production(faux, connecte, dsn, monkeypatch):
    """Cas réel : FedaPay n'a délivré qu'une clé LIVE, aucune clé de test."""
    monkeypatch.delenv("FEDAPAY_SECRET_KEY_TEST", raising=False)
    cli, jeton = connecte
    with psycopg.connect(dsn) as cn:
        cn.execute("INSERT INTO parametres (cle, valeur, type) "
                   "VALUES ('MODE_TEST', 'false', 'booleen')")
        cn.commit()

    _, r = depot(cli, jeton, cle="PAY-live-seule-0001")
    assert r["ok"] is True, r
    assert r["data"]["payment_url"].startswith("https://process.fedapay.com/")
    assert r["data"]["mode"] == "PRODUCTION"
    # La clé envoyée à FedaPay doit être la LIVE, pas une clé vide.
    assert faux.creations[0]["entetes"]["Authorization"] == "Bearer " + CLE_LIVE


def test_cle_live_ne_sert_jamais_en_mode_test(faux, connecte, dsn, monkeypatch):
    """Jamais de repli silencieux sur la clé de production « pour tester »."""
    monkeypatch.delenv("FEDAPAY_SECRET_KEY_TEST", raising=False)
    cli, jeton = connecte
    _, r = depot(cli, jeton, cle="PAY-live-refusee-0001")

    assert r["ok"] is False
    assert r["error"]["code"] == "CLE_MANQUANTE"
    assert "MODE_TEST=false" in r["error"]["message"]
    assert faux.appels == [], "aucun appel réseau avec la mauvaise clé"
    assert operations(dsn) == [], "aucune opération fantôme ne doit rester"


def test_diagnostic_dit_quelle_cle_est_utilisee(faux, connecte, dsn, monkeypatch):
    monkeypatch.delenv("FEDAPAY_SECRET_KEY_TEST", raising=False)
    cli, jeton = connecte
    with psycopg.connect(dsn) as cn:
        cn.execute("INSERT INTO parametres (cle, valeur, type) "
                   "VALUES ('MODE_TEST', 'false', 'booleen')")
        cn.commit()

    _, r = appel(cli, "diagnostic_paiement", {})
    d = r["data"]
    assert d["cle_utilisee"] == "live"
    assert d["cles"]["fedapay_cle_live"]["debut"] == "sk_live_"
    assert d["cles"]["fedapay_cle_test"]["presente"] is False
    assert d["verification_cle"]["resultat"] == "cle_acceptee"


def test_diagnostic_alerte_cle_de_test_en_live(faux, connecte, dsn, monkeypatch):
    monkeypatch.setenv("FEDAPAY_SECRET_KEY_LIVE", CLE_TEST)
    cli, jeton = connecte
    # L'alerte ne concerne que la production : on y place le service.
    with psycopg.connect(dsn) as cn:
        cn.execute("INSERT INTO parametres (cle, valeur, type) "
                   "VALUES ('MODE_TEST', 'false', 'booleen')")
        cn.commit()

    _, r = appel(cli, "diagnostic_paiement", {})
    assert r["data"]["environnement"] == "PRODUCTION"
    assert any("TEST" in a and "LIVE" in a for a in r["data"]["alertes"])


# ------------------------------------------------------ non porté assumé ----

def test_instructions_paiement_refus_explicite(faux, connecte):
    cli, jeton = connecte
    _, r = appel(cli, "instructions_paiement", {"cible_type": "CARNET_CASES",
                                                "cible_ids": ["L1"]}, jeton)
    assert r["ok"] is False
    assert r["error"]["code"] == "NON_PORTE"
    assert "dépôt" in r["error"]["message"]
