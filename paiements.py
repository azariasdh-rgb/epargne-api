"""Encaissements Mobile Money — FedaPay en production.

LOT DÉPÔT. Porte ce que le site appelle réellement quand un membre clique sur
« Déposer ». Le contrat a été relevé dans le site (v7.28 → v7.30), pas supposé :

    initier_depot {montant, pays, operateur_code, idempotency_key}
        → {tx_id, mode_paiement, payment_url, montant, …}
          (`ouvrirPaiement` lit mode_paiement, kkiapay, payment_url, tx_id)
    verifier_paiement {tx_id}          ← sondé toutes les 3 s, 40 fois de suite
        → {statut, statut_agregateur, montant, solde}
          (`statut === "REUSSIE"` déclenche le rafraîchissement de l'écran)

Règles de l'ancien backend conservées à l'identique :
  · une action exposée au navigateur N'ENCAISSE RIEN : elle ouvre un guichet ;
  · la clé d'idempotence est obligatoire, un rejeu ne crée pas d'opération ;
  · un rejeu avec un montant différent est refusé (IDEMPOTENCE_INCOHERENTE) ;
  · le crédit n'a lieu qu'après une réponse « approved » obtenue AUPRÈS DE
    FEDAPAY, jamais sur la parole du navigateur ni sur le contenu d'un webhook ;
  · opérateur et devise sont vérifiés AVANT tout appel réseau.

Rien de tout cela ne dépend d'Apps Script : le jour où l'on bascule le site,
seul `ACTIONS_NEON` change.
"""

import hmac
import json
import logging
import os
import secrets
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation

import argent
import configuration
import constantes as K
from routeur import action, Metier, succes

journal = logging.getLogger("epargne.paiements")

PROD = "https://api.fedapay.com/v1"
SABLE = "https://sandbox-api.fedapay.com/v1"

# Statuts FedaPay → vocabulaire du ledger (port de statutNormalise_).
STATUTS = {
    "approved": "REUSSIE",
    "declined": "ECHOUEE",
    "canceled": "ANNULEE",
    "cancelled": "ANNULEE",
    "refunded": "REMBOURSEE",
    "expired": "EXPIREE",
}
TERMINAUX = ("ECHOUEE", "ANNULEE", "EXPIREE")

DELAI = 20  # secondes : FedaPay répond en moins de 5 s en pratique


# --------------------------------------------------------------- réglages ---

def _env(nom):
    return str(os.environ.get(nom) or "").strip()


def mode_test(base):
    """Production sauf preuve du contraire.

    `configuration.est_mode_test` consulte déjà la base puis MODE_TEST ; ici on
    ne fait que rappeler l'ordre pour que le diagnostic et le paiement ne
    puissent pas diverger.
    """
    return configuration.est_mode_test(base)


def url_base(base):
    return SABLE if mode_test(base) else PROD


def cle_privee(base):
    """Clé secrète de l'environnement courant.

    Cas réel : beaucoup de comptes FedaPay n'ont QU'UNE clé, la clé LIVE. Si le
    service est malgré tout en mode TEST, il ne doit pas basculer tout seul sur
    la clé de production (cela débiterait de vrais clients « pour tester ») :
    il refuse, mais en disant exactement quoi corriger.
    """
    suffixe = "TEST" if mode_test(base) else "LIVE"
    cle = _env("FEDAPAY_SECRET_KEY_" + suffixe) or _env("FEDAPAY_SECRET_KEY")
    if cle:
        return cle

    autre = "LIVE" if suffixe == "TEST" else "TEST"
    if _env("FEDAPAY_SECRET_KEY_" + autre):
        if suffixe == "TEST":
            raise Metier(
                "CLE_MANQUANTE",
                "Le service tourne en mode TEST, mais seule une clé LIVE est "
                "configurée. FedaPay n'a pas d'environnement de test sur ce "
                "compte : réglez MODE_TEST=false dans Render (ou la ligne "
                "MODE_TEST de la table parametres) pour encaisser réellement.",
            )
        raise Metier(
            "CLE_MANQUANTE",
            "Le service tourne en PRODUCTION, mais la clé configurée est une "
            "clé de TEST : FedaPay refusera tous les paiements. Renseignez "
            "FEDAPAY_SECRET_KEY_LIVE.",
        )

    raise Metier(
        "CLE_MANQUANTE",
        "Clé privée FedaPay %s absente du service (variable "
        "FEDAPAY_SECRET_KEY_%s). Aucun paiement ne peut être ouvert."
        % (suffixe, suffixe),
    )


def secret_webhook(base):
    suffixe = "TEST" if mode_test(base) else "LIVE"
    return (_env("FEDAPAY_WEBHOOK_SECRET_" + suffixe)
            or _env("FEDAPAY_WEBHOOK_SECRET"))


def site_public():
    return (_env("SITE_PUBLIQUE")
            or "https://epargne-pour-tous.netlify.app").rstrip("/")


def url_webhook():
    """Adresse à déclarer dans le tableau de bord FedaPay (hors mode test)."""
    base_api = _env("URL_PUBLIQUE_API")
    if base_api:
        return base_api.rstrip("/") + "/webhook/fedapay"
    return "/webhook/fedapay"


# ------------------------------------------------------------------ HTTP ----

def requete(methode, url, entetes, corps=None, delai=DELAI):
    """Appel HTTP minimal, sans dépendance : (code, objet|None, texte).

    Isolé dans une seule fonction pour que les tests puissent le remplacer
    sans réseau ni argent réel.
    """
    donnees = corps.encode("utf-8") if isinstance(corps, str) else corps
    demande = urllib.request.Request(url, data=donnees, method=methode)
    for nom, valeur in (entetes or {}).items():
        demande.add_header(nom, valeur)
    try:
        with urllib.request.urlopen(demande, timeout=delai) as reponse:
            texte = reponse.read().decode("utf-8", "replace")
            code = reponse.status
    except urllib.error.HTTPError as e:
        try:
            texte = e.read().decode("utf-8", "replace")
        except Exception:
            texte = ""
        return e.code, _lire(texte), texte
    except Exception as e:            # réseau, DNS, TLS, délai
        return 0, None, str(e)[:300]
    return code, _lire(texte), texte


def _lire(texte):
    try:
        return json.loads(texte) if texte else None
    except ValueError:
        return None


def _objet(reponse):
    """Port de fedapay_Objet_ : la transaction peut être enveloppée."""
    if not isinstance(reponse, dict):
        return {}
    if reponse.get("status") not in (None, ""):
        return reponse
    for cle in ("v1/transaction", "transaction", "data", "object", "entity", "result"):
        valeur = reponse.get(cle)
        if isinstance(valeur, dict) and valeur.get("status") not in (None, ""):
            return valeur
    for cle in ("v1/transaction", "transaction", "data", "object", "entity", "result"):
        valeur = reponse.get(cle)
        if isinstance(valeur, dict) and valeur.get("id") is not None:
            return valeur
    return reponse


def _entetes(base):
    return {
        "Authorization": "Bearer " + cle_privee(base),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


# ------------------------------------------------------------- référentiel --

def _pays(code):
    cible = str(code or "").strip().upper()
    for pays in K.PAYS:
        if str(pays.get("code")).upper() == cible:
            return pays
    return None


def _operateur(pays, code):
    cible = str(code or "").strip().upper()
    for operateur in (pays or {}).get("operateurs", []):
        if str(operateur.get("code")).upper() == cible:
            return operateur
    return None


def code_fedapay(pays, code_operateur):
    operateur = _operateur(pays, code_operateur)
    return (operateur or {}).get("fedapay") or None


# ---------------------------------------------------------------- montants --

def _param(base, cle, defaut=None):
    valeur = configuration.param(base, cle)
    return defaut if valeur in (None, "") else valeur


def montant_depot(base, valeur):
    """Port de `verifierMontant_` : bornes, multiple, montant positif."""
    try:
        montant = Decimal(str(valeur)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        raise Metier("MONTANT_INVALIDE", "Montant illisible.")

    mini = Decimal(str(_param(base, "MONTANT_MIN_DEPOT",
                               K.DEFAUTS.get("MONTANT_MIN_DEPOT", 200))))
    maxi = Decimal(str(_param(base, "MONTANT_MAX_DEPOT",
                              K.DEFAUTS.get("MONTANT_MAX_DEPOT", 500000))))
    multiple = Decimal(str(_param(base, "MULTIPLE_MONTANT",
                                  K.DEFAUTS.get("MULTIPLE_MONTANT", 5)) or 1))

    if montant <= 0:
        raise Metier("MONTANT_INVALIDE", "Le montant doit être supérieur à zéro.")
    if montant < mini:
        raise Metier("MONTANT_INVALIDE",
                     "Le dépôt minimum est de %.0f F CFA." % mini)
    if montant > maxi:
        raise Metier("MONTANT_TROP_ELEVE",
                     "Le dépôt maximum est de %.0f F CFA par opération." % maxi)
    if multiple > 1 and montant % multiple != 0:
        raise Metier("MONTANT_INVALIDE",
                     "Le montant doit être un multiple de %.0f F CFA." % multiple)
    return montant


def _cle(d):
    cle = str((d or {}).get("idempotency_key")
              or (d or {}).get("cle_idempotence") or "").strip()
    if len(cle) < 8:
        raise Metier("CLE_MANQUANTE",
                     "Clé d'idempotence obligatoire (8 caractères minimum) : "
                     "sans elle, un paiement peut être rejoué et débité deux fois.")
    return cle[:120]


def _id(prefixe, taille=12):
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return prefixe + "".join(secrets.choice(alphabet) for _ in range(taille))


def _meta(ligne):
    brut = ligne.get("meta")
    if isinstance(brut, dict):
        return brut
    try:
        return json.loads(brut or "{}")
    except (ValueError, TypeError):
        return {}


def _solde(base, membre_id):
    ligne = base.un(
        "SELECT COALESCE(sum(solde), 0) AS s FROM comptes "
        "WHERE membre_id = %s AND nature = 'membre_disponible'",
        (membre_id,),
    )
    return float((ligne or {}).get("s") or 0)


def _compte_disponible(base, membre_id):
    """Le compte du membre, créé au besoin — un compte vide ne change rien."""
    ligne = base.un(
        "SELECT compte_id FROM comptes WHERE membre_id = %s "
        "AND nature = 'membre_disponible' AND devise = 'XOF'",
        (membre_id,),
    )
    if ligne:
        return ligne["compte_id"]
    base.executer(
        "INSERT INTO comptes (code, nature, membre_id, devise) "
        "VALUES (%s, 'membre_disponible', %s, 'XOF')",
        ("MEM-%s-DISPO" % membre_id, membre_id),
    )
    return base.un(
        "SELECT compte_id FROM comptes WHERE membre_id = %s "
        "AND nature = 'membre_disponible' AND devise = 'XOF'",
        (membre_id,),
    )["compte_id"]


# ----------------------------------------------------------- FedaPay appels --

def creer_guichet(base, tx_id, reference, montant, devise, libelle,
                  mode_operateur, client):
    """POST /transactions puis POST /transactions/{id}/token.

    Rend {ok, payment_url, token, reference} ou {ok:False, message}.
    Aucun secret n'est écrit dans la réponse ni dans les journaux.
    """
    corps = {
        "description": libelle,
        "amount": int(Decimal(str(montant))),
        "currency": {"iso": devise},
        "callback_url": site_public() + "/?paiement=retour",
        "merchant_reference": reference,
        "custom_metadata": {"tx_id": tx_id},
        "customer": client,
    }
    if mode_operateur:
        corps["mode"] = mode_operateur

    code, reponse, texte = requete(
        "POST", url_base(base) + "/transactions", _entetes(base),
        json.dumps(corps),
    )
    if code not in (200, 201) or not isinstance(reponse, dict):
        journal.warning("fedapay creation HTTP %s : %s", code, texte[:300])
        return {"ok": False,
                "message": "FedaPay : création refusée (HTTP %s) %s"
                           % (code, texte[:240])}

    objet = _objet(reponse)
    identifiant = objet.get("id") or reponse.get("id")
    if not identifiant:
        return {"ok": False,
                "message": "FedaPay : identifiant de transaction absent de la réponse."}

    code2, reponse2, texte2 = requete(
        "POST", url_base(base) + "/transactions/%s/token" % identifiant,
        _entetes(base), "{}",
    )
    lien = None
    jeton = ""
    if isinstance(reponse2, dict):
        bloc = reponse2.get("token")
        if isinstance(bloc, dict):
            lien = bloc.get("url") or bloc.get("payment_url")
            jeton = str(bloc.get("token") or bloc.get("id") or "")
        else:
            lien = reponse2.get("url") or reponse2.get("payment_url")
            jeton = str(reponse2.get("token") or "") if isinstance(bloc, str) else jeton
        if not lien:
            objet2 = _objet(reponse2)
            lien = objet2.get("url") or objet2.get("payment_url")

    if not lien:
        journal.warning("fedapay token HTTP %s : %s", code2, texte2[:300])
        return {"ok": False,
                "message": "FedaPay : lien de paiement indisponible (HTTP %s)." % code2}

    return {"ok": True, "payment_url": lien, "token": jeton,
            "reference": str(identifiant)}


def statut_guichet(base, reference_externe):
    """GET /transactions/{id} — la seule source de vérité pour créditer."""
    if not reference_externe:
        return {"ok": False, "message": "FedaPay : aucune référence de transaction."}

    code, reponse, texte = requete(
        "GET", url_base(base) + "/transactions/%s" % reference_externe,
        _entetes(base),
    )
    if code != 200 or not isinstance(reponse, dict):
        return {"ok": False,
                "message": "FedaPay : statut indisponible (HTTP %s)." % code}

    objet = _objet(reponse)
    brut = objet.get("status")
    if brut in (None, ""):
        return {"ok": False,
                "message": "FedaPay : réponse sans statut lisible (HTTP %s)." % code}

    brut = str(brut).strip()
    normalise = STATUTS.get(brut.lower(), "EN_ATTENTE")
    return {"ok": True, "statut": normalise, "statut_brut": brut,
            "montant": objet.get("amount"), "id": objet.get("id")}


# ------------------------------------------------------------ les actions ---

@action("initier_depot")
def initier_depot(base, d, session, jeton):
    """Ouvre un guichet FedaPay. NE CRÉDITE RIEN."""
    d = d or {}
    montant = montant_depot(base, d.get("montant"))
    cle = _cle(d)
    membre_id = session["membre_id"]

    membre = base.un(
        "SELECT membre_id, ancien_user_id, nom, prenom, email, telephone, "
        "telephone_e164, pays, operateur_code, statut_kyc "
        "FROM membres WHERE membre_id = %s",
        (membre_id,),
    )
    if not membre:
        raise Metier("MEMBRE_INCONNU", "Compte introuvable.")

    if str(_param(base, "KYC_OBLIGATOIRE", 0)).strip() in ("1", "true", "True", "OUI"):
        if str(membre["statut_kyc"] or "").upper() != "VALIDE":
            raise Metier("KYC_REQUIS",
                         "Votre dossier doit être validé avant tout dépôt "
                         "(statut actuel : %s)." % membre["statut_kyc"])

    agregateur = configuration.agregateur_actif(base)
    if agregateur != "FEDAPAY":
        raise Metier("AGREGATEUR_NON_PORTE",
                     "L'agrégateur actif est %s : ce service ne porte encore que "
                     "FedaPay. Basculez AGGREGATEUR_ACTIF sur FEDAPAY." % agregateur)

    pays = _pays(d.get("pays") or membre["pays"])
    if not pays:
        raise Metier("PAYS_INCONNU", "Pays inconnu : %s" % (d.get("pays"),))

    code_operateur = str(d.get("operateur_code") or membre["operateur_code"] or "").upper()
    mode_operateur = code_fedapay(pays, code_operateur)
    if not mode_operateur:
        raise Metier(
            "OPERATEUR_NON_SUPPORTE",
            "L'opérateur « %s » n'est pas disponible via FedaPay pour %s."
            % (code_operateur or "?", pays.get("nom")),
        )

    devise = str(pays.get("devise") or "XOF").upper()
    if devise not in K.DEVISES_AGREGATEUR.get("FEDAPAY", []):
        raise Metier("DEVISE_NON_SUPPORTEE",
                     "La devise %s n'est pas supportée par FedaPay." % devise)

    # Vérifié AVANT toute écriture : une clé absente ne doit pas laisser
    # derrière elle une opération fantôme en INITIEE.
    cle_privee(base)

    # --- idempotence : un rejeu ne doit jamais créer un second guichet -------
    existante = base.un(
        """SELECT o.operation_id, o.reference, o.ancien_tx_id, o.montant, o.statut,
                  o.devise, o.membre_id, o.meta
             FROM cles_idempotence k
             JOIN operations o ON o.operation_id = k.operation_id
            WHERE k.cle = %s""",
        (cle,),
    )
    if existante:
        if (existante["membre_id"] != membre_id
                or Decimal(str(existante["montant"])) != montant
                or str(existante["devise"]).upper() != devise):
            raise Metier("IDEMPOTENCE_INCOHERENTE",
                         "Cette clé a déjà servi pour un autre montant ou une "
                         "autre devise. Rechargez la page avant de réessayer.")
        meta = _meta(existante)
        return succes({
            "tx_id": existante["ancien_tx_id"],
            "type": "DEPOT",
            "statut": existante["statut"],
            "mode_paiement": "REDIRECT",
            "payment_url": meta.get("payment_url", ""),
            "redirection": meta.get("payment_url", ""),
            "kkiapay": None,
            "reference_operateur": existante["reference"],
            "montant": float(existante["montant"]),
            "commission": float(meta.get("commission") or 0),
            "montant_net": float(existante["montant"]) - float(meta.get("commission") or 0),
            "devise": str(existante["devise"]),
            "agregateur": "FEDAPAY",
            "mode": "TEST" if mode_test(base) else "PRODUCTION",
            "rejoue": True,
        }, "Demande déjà enregistrée : aucune seconde opération ne sera créée.")

    # --- création de l'intention, avant tout appel réseau -------------------
    tx_id = _id("TX")
    reference = "DEP-" + tx_id
    taux = Decimal(str(_param(base, "COMMISSION_DEPOT_TAUX",
                              K.DEFAUTS.get("COMMISSION_DEPOT_TAUX", 0.01))))
    commission = (montant * taux).quantize(Decimal("0.01"))
    libelle = "Dépôt %s" % _argent(montant)

    meta = {
        "tx_id": tx_id,
        "operateur_fedapay": mode_operateur,
        "operateur_code": code_operateur,
        "commission": float(commission),
        "idempotency_key": cle,
        "client": {},
    }
    operation_id = base.un(
        """INSERT INTO operations (reference, ancien_tx_id, type, sens, statut,
                                   montant, devise, commission, membre_id,
                                   agregateur, operateur_code, mode, libelle, meta)
           VALUES (%s, %s, 'depot', 'ENTREE', 'INITIEE', %s, %s, %s, %s,
                   'FEDAPAY', %s, %s, %s, %s::jsonb)
           RETURNING operation_id""",
        (reference, tx_id, montant, devise, commission, membre_id,
         code_operateur, "test" if mode_test(base) else "live", libelle,
         json.dumps(meta)),
    )["operation_id"]
    base.executer(
        "INSERT INTO cles_idempotence (cle, operation_id) VALUES (%s, %s)",
        (cle, operation_id),
    )
    base.conn.commit()

    client = {
        "firstname": (membre["prenom"] or "Client").strip() or "Client",
        "lastname": (membre["nom"] or "Mobile").strip() or "Mobile",
        "email": (membre["email"] or "").strip()
                 or ("%s@exemple.invalid" % "".join(
                     c for c in str(membre["telephone"] or "") if c.isdigit())),
        "phone_number": {
            "number": _e164(membre, pays),
            "country": str(pays.get("code")).lower(),
        },
    }
    meta["client"] = {"nom": client["firstname"], "pays": pays.get("code")}

    try:
        creation = creer_guichet(base, tx_id, reference, montant, devise,
                                 libelle, mode_operateur, client)
    except Metier:
        raise
    except Exception as e:                       # panne réseau imprévue
        creation = {"ok": False, "message": str(e)[:240]}

    if not creation.get("ok"):
        base.executer(
            "UPDATE operations SET statut = 'ECHOUEE', meta = meta || %s::jsonb, "
            "maj_le = now() WHERE operation_id = %s",
            (json.dumps({"motif": creation.get("message", "")}), operation_id),
        )
        base.executer(
            "INSERT INTO journal_audit (acteur, action, cible_type, cible_id, "
            "operation_id, detail) VALUES ('systeme', 'depot_refuse', 'operation', "
            "%s, %s, jsonb_build_object('motif', %s::text))",
            (reference, operation_id, creation.get("message", "")[:300]),
        )
        base.conn.commit()
        # Message public : jamais le détail technique de l'agrégateur.
        raise Metier("ERREUR_AGREGATEUR",
                     "Le guichet de paiement n'a pas pu être ouvert. Aucun "
                     "montant n'a été débité. Réessayez dans un instant.")

    meta["payment_url"] = creation["payment_url"]
    meta["provider_token"] = creation.get("token", "")
    base.executer(
        "UPDATE operations SET statut = 'EN_ATTENTE', reference_externe = %s, "
        "meta = meta || %s::jsonb, maj_le = now() WHERE operation_id = %s",
        (creation["reference"],
         json.dumps({"payment_url": creation["payment_url"],
                     "provider_token": creation.get("token", "")}),
         operation_id),
    )
    base.executer(
        "INSERT INTO journal_audit (acteur, action, cible_type, cible_id, "
        "operation_id) VALUES (%s, 'depot_ouvert', 'operation', %s, %s)",
        (membre["ancien_user_id"], reference, operation_id),
    )
    base.conn.commit()

    return succes({
        "tx_id": tx_id,
        "type": "DEPOT",
        "statut": "EN_ATTENTE",
        "mode_paiement": "REDIRECT",
        "payment_url": creation["payment_url"],
        "redirection": creation["payment_url"],
        "note_redirection": "",
        "kkiapay": None,
        "reference_operateur": "",
        "montant": float(montant),
        "commission": float(commission),
        "montant_net": float(montant - commission),
        "devise": devise,
        "agregateur": "FEDAPAY",
        "redondance_utilisee": False,
        "mode": "TEST" if mode_test(base) else "PRODUCTION",
        "operateur_code": code_operateur,
        "message_utilisateur": "Ouvrez le guichet pour valider le paiement "
                               "avec votre code PIN Mobile Money.",
        "rejoue": False,
    }, "Guichet de paiement prêt.")


@action("verifier_paiement")
def verifier_paiement(base, d, session, jeton):
    """Sondé par le site toutes les 3 s. Crédite UNIQUEMENT sur « approved »."""
    tx_id = str((d or {}).get("tx_id") or "").strip()
    if not tx_id:
        raise Metier("CHAMPS_MANQUANTS", "Référence de paiement manquante.")

    operation = base.un(
        """SELECT operation_id, reference, ancien_tx_id, statut, montant, devise,
                  commission, membre_id, agregateur, reference_externe, meta
             FROM operations
            WHERE ancien_tx_id = %s AND membre_id = %s
            FOR UPDATE""",
        (tx_id, session["membre_id"]),
    )
    if not operation:
        raise Metier("INTROUVABLE", "Transaction introuvable.")

    statut = str(operation["statut"])
    montant = float(operation["montant"])
    solde = _solde(base, operation["membre_id"])

    if statut == "REUSSIE":
        return succes({"tx_id": tx_id, "statut": "REUSSIE", "montant": montant,
                       "solde": solde, "libelle": "Paiement confirmé."},
                      "Paiement déjà confirmé.")

    if statut in TERMINAUX:
        meta = _meta(operation)
        return succes({"tx_id": tx_id, "statut": statut,
                       "statut_agregateur": meta.get("statut_brut", ""),
                       "motif": meta.get("motif", ""), "montant": montant,
                       "solde": solde},
                      "Ce paiement n'a pas abouti.")

    if str(operation["agregateur"] or "").upper() != "FEDAPAY":
        raise Metier("AGREGATEUR_NON_PORTE",
                     "Cette transaction a été ouverte par %s : sa vérification "
                     "reste assurée par l'ancien service."
                     % operation["agregateur"])

    resultat = statut_guichet(base, operation["reference_externe"])
    if not resultat.get("ok"):
        # Une indisponibilité passagère ne doit ni inquiéter le membre ni
        # interrompre le sondage : on répond « en attente », sans erreur.
        journal.info("statut fedapay indisponible %s : %s", tx_id,
                     resultat.get("message"))
        return succes({"tx_id": tx_id, "statut": "EN_ATTENTE",
                       "statut_agregateur": "vérification en cours",
                       "montant": montant, "solde": solde},
                      "Vérification en cours — ne payez pas deux fois.")

    if resultat["statut"] == "REUSSIE":
        _crediter(base, operation, resultat)
        base.conn.commit()
        return succes({"tx_id": tx_id, "statut": "REUSSIE", "montant": montant,
                       "solde": _solde(base, operation["membre_id"]),
                       "libelle": "Paiement confirmé."},
                      "Paiement confirmé, solde crédité.")

    if resultat["statut"] in TERMINAUX:
        base.executer(
            "UPDATE operations SET statut = %s, meta = meta || %s::jsonb, "
            "maj_le = now() WHERE operation_id = %s",
            (resultat["statut"],
             json.dumps({"statut_brut": resultat["statut_brut"]}),
             operation["operation_id"]),
        )
        base.conn.commit()
        return succes({"tx_id": tx_id, "statut": resultat["statut"],
                       "statut_agregateur": resultat["statut_brut"],
                       "montant": montant, "solde": solde},
                      "Paiement non abouti (%s)." % resultat["statut_brut"])

    base.executer(
        "UPDATE operations SET meta = meta || %s::jsonb, maj_le = now() "
        "WHERE operation_id = %s",
        (json.dumps({"statut_brut": resultat["statut_brut"]}),
         operation["operation_id"]),
    )
    base.conn.commit()
    return succes({"tx_id": tx_id, "statut": "EN_ATTENTE",
                   "statut_agregateur": resultat["statut_brut"],
                   "montant": montant, "solde": solde},
                  "Paiement en attente de validation par l'opérateur.")


def _crediter(base, operation, resultat):
    """Crédite une opération confirmée. Idempotent (porté par argent)."""
    _compte_disponible(base, operation["membre_id"])
    recu = Decimal(str(resultat.get("montant") or operation["montant"]))
    if recu <= 0:
        recu = Decimal(str(operation["montant"]))
    if recu > Decimal(str(operation["montant"])) * Decimal("2"):
        # FedaPay ne renvoie jamais deux fois le montant : refus de sécurité.
        raise Metier("MONTANT_INCOHERENT",
                     "Le montant confirmé par le prestataire est incohérent.")
    argent.finaliser_depot(base, operation["reference"], recu,
                           Decimal(str(operation["commission"] or 0)))


@action("instructions_paiement")
def instructions_paiement(base, d, session, jeton):
    """Paiement marchand manuel (code USSD).

    Volontairement NON PORTÉ : le numéro marchand et les modèles USSD vivent
    encore dans les propriétés Apps Script, et le rapprochement des
    encaissements manuels n'existe pas dans le schéma PostgreSQL. Mieux vaut un
    refus explicite en français qu'un guichet fantôme. Cette action n'est pas
    routée vers Neon : Apps Script continue de la servir.
    """
    raise Metier(
        "NON_PORTE",
        "Le paiement marchand manuel (code USSD) reste assuré par l'ancien "
        "service : utilisez le dépôt Mobile Money, qui est instantané.",
    )


# ---------------------------------------------------------------- webhook ---

def signature_valide(base, corps_brut, entete):
    """X-FEDAPAY-SIGNATURE: t=<horodatage>,s=<hmac_sha256(secret, t.corps)>."""
    secret = secret_webhook(base)
    if not secret:
        return False
    morceaux = {}
    for partie in str(entete or "").split(","):
        if "=" in partie:
            nom, valeur = partie.split("=", 1)
            morceaux[nom.strip()] = valeur.strip()
    horodatage = morceaux.get("t")
    signature = morceaux.get("s")
    if not horodatage or not signature:
        return False
    attendu = hmac.new(
        secret.encode("utf-8"),
        (horodatage + "." + corps_brut).encode("utf-8"),
        "sha256",
    ).hexdigest()
    return hmac.compare_digest(attendu, signature)


def traiter_webhook(base, corps_brut, signature_ok):
    """Notification FedaPay : on RÉ-INTERROGE l'API, on ne croit pas le corps.

    Le corps sert uniquement à retrouver la transaction. Le crédit repose sur
    un appel serveur à FedaPay, avec notre clé privée.
    """
    corps = _lire(corps_brut)
    if not isinstance(corps, dict):
        return {"ok": False, "statut": "CORPS_INVALIDE"}

    nom = str(corps.get("name") or corps.get("type") or "")
    objet = corps.get("object") or corps.get("entity") or {}
    if not isinstance(objet, dict):
        objet = {}

    meta = objet.get("custom_metadata") or objet.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = {}
    tx_id = meta.get("tx_id")
    if not tx_id:
        racine = corps.get("custom_metadata") or {}
        if isinstance(racine, dict):
            tx_id = racine.get("tx_id")
    reference_marchand = objet.get("merchant_reference")
    identifiant = objet.get("id")

    operation = None
    if tx_id:
        operation = base.un(
            "SELECT * FROM operations WHERE ancien_tx_id = %s FOR UPDATE",
            (str(tx_id),))
    if not operation and reference_marchand:
        operation = base.un(
            "SELECT * FROM operations WHERE reference = %s FOR UPDATE",
            (str(reference_marchand),))
    if not operation and identifiant:
        operation = base.un(
            "SELECT * FROM operations WHERE reference_externe = %s FOR UPDATE",
            (str(identifiant),))

    if not operation:
        return {"ok": False, "statut": "TX_INTROUVABLE"}

    base.executer(
        "INSERT INTO journal_audit (acteur, action, cible_type, cible_id, "
        "operation_id, detail) VALUES ('fedapay', 'webhook', 'operation', %s, %s, "
        "jsonb_build_object('evenement', %s::text, 'signature', %s::text))",
        (operation["reference"], operation["operation_id"], nom,
         "VALIDE" if signature_ok else "NON_VERIFIEE"),
    )

    if nom.startswith("customer."):
        base.conn.commit()
        return {"ok": True, "statut": "IGNORE", "tx_id": operation["ancien_tx_id"]}

    if str(operation["statut"]) == "REUSSIE":
        base.conn.commit()
        return {"ok": True, "statut": "REUSSIE", "deja": True,
                "tx_id": operation["ancien_tx_id"]}

    resultat = statut_guichet(base, operation["reference_externe"])
    if not resultat.get("ok"):
        base.conn.commit()
        return {"ok": False, "statut": "STATUT_INDISPONIBLE"}

    if resultat["statut"] == "REUSSIE":
        _crediter(base, operation, resultat)
        base.conn.commit()
        return {"ok": True, "statut": "REUSSIE", "deja": False,
                "tx_id": operation["ancien_tx_id"]}

    base.executer(
        "UPDATE operations SET statut = %s, meta = meta || %s::jsonb, "
        "maj_le = now() WHERE operation_id = %s",
        (resultat["statut"],
         json.dumps({"statut_brut": resultat["statut_brut"]}),
         operation["operation_id"]),
    )
    base.conn.commit()
    return {"ok": True, "statut": resultat["statut"],
            "tx_id": operation["ancien_tx_id"]}


# ------------------------------------------------------------- diagnostic ---

def _etat_variable(nom):
    valeur = _env(nom)
    if not valeur:
        return {"presente": False, "longueur": 0, "debut": ""}
    debut = ""
    for prefixe in ("sk_live_", "sk_test_", "sk_sandbox_", "whsec_"):
        if valeur.startswith(prefixe):
            debut = prefixe
    return {"presente": True, "longueur": len(valeur), "debut": debut}


@action("diagnostic_paiement", acces="public")
def diagnostic_paiement(base, d):
    """Dit si les clés sont VUES par le service — jamais leur valeur.

    Ajouté parce que la question « la clé est-elle bien arrivée sur Render ? »
    ne pouvait pas être tranchée autrement qu'en payant pour voir.
    """
    test = mode_test(base)
    suffixe = "TEST" if test else "LIVE"
    cle = _etat_variable("FEDAPAY_SECRET_KEY_" + suffixe)
    secret = _etat_variable("FEDAPAY_WEBHOOK_SECRET_" + suffixe)
    autre = "LIVE" if test else "TEST"
    cle_autre = _etat_variable("FEDAPAY_SECRET_KEY_" + autre)

    verification = {"tentee": False}
    if cle["presente"]:
        verification["tentee"] = True
        code, reponse, texte = requete(
            "GET", url_base(base) + "/transactions?limit=1", _entetes(base))
        verification["http"] = code
        if code == 200:
            verification["resultat"] = "cle_acceptee"
        elif code in (401, 403):
            verification["resultat"] = "cle_refusee"
            verification["message"] = ("FedaPay a refusé la clé %s : elle est "
                                       "absente, révoquée ou appartient à l'autre "
                                       "environnement." % suffixe)
        else:
            verification["resultat"] = "indetermine"
            verification["message"] = "Réponse inattendue de FedaPay (HTTP %s)." % code
            verification["extrait"] = texte[:160]

    alertes = []
    if cle["presente"] and not test and cle["debut"] == "sk_test_":
        alertes.append("La variable LIVE contient une clé de TEST : FedaPay "
                       "refusera tous les paiements réels.")
    if cle["presente"] and test and cle["debut"] == "sk_live_":
        alertes.append("MODE_TEST est actif mais la clé de test utilisée est une "
                       "clé LIVE.")
    if not cle["presente"] and cle_autre["presente"] and cle_autre["debut"] == "sk_live_":
        alertes.append(
            "Une clé LIVE est configurée, mais le service tourne en mode TEST : "
            "il ne l'utilisera PAS (pour ne pas débiter de vrais clients). "
            "Réglez MODE_TEST=false.")
    elif not cle["presente"]:
        alertes.append("Aucune clé %s : l'ouverture d'un guichet échouera avec "
                       "CLE_MANQUANTE." % suffixe)
    if not secret["presente"]:
        alertes.append("Aucun secret de webhook %s : les notifications seront "
                       "traitées sans vérification de signature (mais toujours "
                       "vérifiées auprès de FedaPay avant crédit)." % suffixe)

    return succes({
        "environnement": "TEST" if test else "PRODUCTION",
        "agregateur_actif": configuration.agregateur_actif(base),
        "api": url_base(base),
        "cle_utilisee": suffixe.lower(),
        "cles": {
            "fedapay_cle_" + suffixe.lower(): cle,
            "fedapay_cle_" + autre.lower(): cle_autre,
            "fedapay_secret_webhook_" + suffixe.lower(): secret,
        },
        "verification_cle": verification,
        "url_webhook_a_declarer": url_webhook(),
        "url_retour": site_public() + "/?paiement=retour",
        "alertes": alertes,
    }, "Diagnostic de paiement.")


# ------------------------------------------------------------------ outils --

def _argent(montant):
    entier = int(Decimal(str(montant)))
    return "{:,}".format(entier).replace(",", " ") + " F CFA"


def _e164(membre, pays):
    brut = str(membre["telephone_e164"] or "").strip()
    if brut.startswith("+"):
        return brut
    chiffres = "".join(c for c in str(membre["telephone"] or "") if c.isdigit())
    indicatif = str(pays.get("indicatif") or "").strip()
    if indicatif and chiffres.startswith(indicatif):
        return "+" + chiffres
    return "+" + indicatif + chiffres
