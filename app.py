"""ÉPARGNE POUR TOUS — API métier, Flask + PostgreSQL.

    DATABASE_URL=postgresql://… gunicorn -b :8080 app:app

Contrat inchangé : POST /api {action, token, data} → {ok, …}.
"""

import logging
import os

import env_local

env_local.charger()

from flask import Flask, jsonify, request  # noqa: E402

import db
import routeur
from routeur import ROUTES, Metier, succes, echec

# L'import enregistre les actions. Ajouter un domaine = ajouter une ligne.
import comptes  # noqa: F401
import argent  # noqa: F401
import configuration  # noqa: F401
import paiements  # noqa: F401
import tableau_de_bord  # noqa: F401

journal = logging.getLogger("epargne")
logging.basicConfig(level=logging.INFO,
                    format='{"niveau":"%(levelname)s","ou":"%(name)s","msg":"%(message)s"}')


def creer_app():
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024

    # Le site est servi par Netlify et appelle cette API depuis une autre
    # origine : sans ces en-têtes, le navigateur bloque tout, y compris le
    # pré-vol OPTIONS. `ORIGINES_AUTORISEES` (séparées par des virgules)
    # restreint l'accès ; vide = toutes origines, comme le faisait le relais
    # Netlify avec `Access-Control-Allow-Origin: *`.
    origines = [o.strip() for o in
                (os.environ.get("ORIGINES_AUTORISEES") or "").split(",") if o.strip()]

    @app.after_request
    def _cors(reponse):
        venue = request.headers.get("Origin")
        if venue and (not origines or venue in origines):
            reponse.headers["Access-Control-Allow-Origin"] = venue
            reponse.headers["Vary"] = "Origin"
            reponse.headers["Access-Control-Allow-Headers"] = "Content-Type"
            reponse.headers["Access-Control-Allow-Methods"] = "POST, GET, OPTIONS"
            reponse.headers["Access-Control-Max-Age"] = "600"
        return reponse

    @app.route("/api", methods=["OPTIONS"])
    def api_prevol():
        return ("", 204)

    @app.get("/sante")
    def sante():
        return jsonify({"ok": True, "api": routeur.API, "version": routeur.VERSION})

    # ------------------------------------------------------ webhook FedaPay ---
    # FedaPay teste l'adresse par un GET avant de l'accepter : il faut répondre
    # 200 sans toucher la base. La vraie notification arrive en POST.
    @app.route("/webhook/fedapay", methods=["GET", "HEAD"])
    def webhook_fedapay_verification():
        return ("OK", 200, {"Content-Type": "text/plain; charset=utf-8"})

    @app.post("/webhook/fedapay")
    def webhook_fedapay():
        brut = request.get_data(as_text=True) or ""
        entete = request.headers.get("X-FEDAPAY-SIGNATURE", "")

        try:
            conn = db.connecter()
        except Exception:
            journal.exception("webhook fedapay : base injoignable")
            # 503 : FedaPay réessaiera, rien n'est perdu.
            return jsonify({"ok": False, "statut": "BASE_INDISPONIBLE"}), 503

        try:
            base = db.Base(conn)
            try:
                signature_ok = paiements.signature_valide(base, brut, entete)
            except Exception:
                journal.exception("webhook fedapay : vérification de signature")
                signature_ok = False

            resultat = paiements.traiter_webhook(base, brut, signature_ok)

            # Le contenu du webhook ne sert qu'à retrouver la transaction : le
            # crédit repose sur un appel serveur à FedaPay. Une transaction
            # inconnue peut simplement être un commit non encore visible.
            if resultat.get("statut") == "TX_INTROUVABLE":
                return jsonify(resultat), 404
            if resultat.get("statut") == "STATUT_INDISPONIBLE":
                return jsonify(resultat), 502
            return jsonify(resultat), 200

        except Exception:
            conn.rollback()
            journal.exception("webhook fedapay")
            return jsonify({"ok": False, "statut": "ERREUR_INTERNE"}), 500

        finally:
            conn.close()

    @app.post("/api")
    def api():
        # Le site envoie `Content-Type: text/plain` (pour éviter le pre-vol CORS).
        # Sans force=True, Flask refuse le corps et toute action devient inconnue.
        corps = request.get_json(silent=True, force=True) or {}
        nom = str(corps.get("action") or "").strip()
        jeton = corps.get("token")
        donnees = corps.get("data") or {}

        if nom not in ROUTES:
            return jsonify(echec("Action inconnue : " + nom, "ACTION_INCONNUE")), 404

        fonction, acces = ROUTES[nom]

        # La connexion est ouverte AVANT le try : une base injoignable
        # renvoyait une page HTML 500 au lieu d'une réponse JSON lisible.
        try:
            conn = db.connecter()
        except Exception:
            journal.exception("connexion a la base impossible")
            return jsonify(echec("Base de donnees indisponible.", "BASE_INDISPONIBLE")), 503

        try:
            base = db.Base(conn)

            if acces == "public":
                resultat = fonction(base, donnees)
            else:
                session = comptes._session(base, jeton)
                resultat = fonction(base, donnees, session, jeton)

            conn.commit()
            return jsonify(resultat)

        except Metier as e:
            conn.rollback()
            journal.info("metier %s : %s", e.code, e.message)
            return jsonify(echec(e.message, e.code)), 200

        except Exception:
            conn.rollback()
            journal.exception("erreur sur l'action %s", nom)
            return jsonify(echec("Erreur interne. Réessayez.", "ERREUR_INTERNE")), 500

        finally:
            conn.close()

    return app


app = creer_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), debug=True)
