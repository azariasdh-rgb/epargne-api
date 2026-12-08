"""Routeur : une seule porte d'entrée, le même contrat que le backend actuel.

Le frontend envoie  POST /api  {action, token, data}  et reçoit
{ok, api, version, message, data}  ou  {ok:false, error:{code,message}}.

C'est ce contrat qui permet de basculer sans toucher au site.
"""

API = "epargne-api"
VERSION = "0.1.0"

ROUTES = {}


class Metier(Exception):
    """Erreur métier : devient une enveloppe d'erreur, pas une 500."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def action(nom, acces="session"):
    """Déclare une action. `acces` : public | session."""

    def enregistrer(fn):
        if nom in ROUTES:
            raise RuntimeError(f"action déjà déclarée : {nom}")
        ROUTES[nom] = (fn, acces)
        return fn

    return enregistrer


def succes(data=None, message=""):
    return {"ok": True, "api": API, "version": VERSION,
            "message": message, "data": data}


def echec(message, code="ERREUR"):
    return {"ok": False, "api": API, "version": VERSION,
            "error": {"code": code, "message": message}}
