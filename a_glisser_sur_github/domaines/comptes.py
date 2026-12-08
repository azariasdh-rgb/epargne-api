"""Comptes : connexion par PIN, session, soldes, relevé.

Le PIN est vérifié avec l'empreinte et le compteur d'itérations DU MEMBRE,
pour que personne ne perde l'accès lors de la reprise.
"""

from datetime import datetime, timedelta, timezone

import securite
from routeur import action, Metier, succes

DUREE_SESSION = timedelta(days=7)
TENTATIVES_MAX = 5
BLOCAGE = timedelta(minutes=15)


def _maintenant():
    return datetime.now(timezone.utc)


def _session(base, jeton):
    """Rend (session, membre) ou lève une erreur métier."""
    if not jeton:
        raise Metier("SESSION_MANQUANTE", "Connectez-vous pour continuer.")
    ligne = base.un(
        """SELECT s.session_id, s.expire_le, s.statut,
                  m.membre_id, m.ancien_user_id, m.nom, m.prenom, m.telephone,
                  m.statut_kyc, m.statut_compte
             FROM sessions s
             JOIN membres m ON m.membre_id = s.membre_id
            WHERE s.jeton_hash = %s""",
        (securite.empreinte_jeton(jeton),),
    )
    if not ligne:
        raise Metier("SESSION_INVALIDE", "Session expirée ou invalide, reconnectez-vous.")
    if ligne["statut"] != "ACTIVE":
        raise Metier("SESSION_INVALIDE", "Session close, reconnectez-vous.")
    if ligne["expire_le"] <= _maintenant():
        raise Metier("SESSION_EXPIREE", "Session expirée, reconnectez-vous.")
    if ligne["statut_compte"] != "ACTIF":
        raise Metier("COMPTE_INACTIF", "Ce compte n'est pas actif.")
    return ligne


@action("connexion", acces="public")
def connexion(base, d):
    telephone = str((d or {}).get("telephone") or "").strip()
    pin = str((d or {}).get("pin") or "")

    if not telephone or not pin:
        raise Metier("CHAMPS_MANQUANTS", "Numéro et code PIN obligatoires.")

    m = base.un(
        """SELECT membre_id, ancien_user_id, nom, prenom, telephone, statut_kyc,
                  pin_hash, pin_salt, pin_iter, tentatives_pin, bloque_jusqua,
                  statut_compte
             FROM membres WHERE telephone = %s""",
        (telephone,),
    )

    # Message identique dans tous les cas d'échec : ne pas révéler si le
    # numéro existe.
    refus = Metier("IDENTIFIANTS", "Numéro ou code PIN incorrect.")

    if not m:
        raise refus
    if m["statut_compte"] != "ACTIF":
        raise Metier("COMPTE_INACTIF", "Ce compte n'est pas actif.")
    if m["bloque_jusqua"] and m["bloque_jusqua"] > _maintenant():
        raise Metier("COMPTE_BLOQUE",
                     "Trop de tentatives. Réessayez dans quelques minutes.")

    attendu = securite.hash_pin(pin, m["pin_salt"], m["pin_iter"])
    if not securite.egal_constant(attendu, m["pin_hash"]):
        n = (m["tentatives_pin"] or 0) + 1
        blocage = _maintenant() + BLOCAGE if n >= TENTATIVES_MAX else None
        base.executer(
            "UPDATE membres SET tentatives_pin = %s, bloque_jusqua = %s, maj_le = now() "
            "WHERE membre_id = %s",
            (n, blocage, m["membre_id"]),
        )
        base.conn.commit()
        raise refus

    jeton = securite.nouveau_jeton()
    base.executer(
        """INSERT INTO sessions (jeton_hash, membre_id, expire_le, statut)
           VALUES (%s, %s, %s, 'ACTIVE')""",
        (securite.empreinte_jeton(jeton), m["membre_id"],
         _maintenant() + DUREE_SESSION),
    )
    base.executer(
        "UPDATE membres SET tentatives_pin = 0, bloque_jusqua = NULL, "
        "derniere_connexion = now(), maj_le = now() WHERE membre_id = %s",
        (m["membre_id"],),
    )
    base.executer(
        "INSERT INTO journal_audit (acteur, action, cible_type, cible_id) "
        "VALUES (%s, 'connexion', 'membre', %s)",
        (m["ancien_user_id"], m["ancien_user_id"]),
    )
    base.conn.commit()

    return succes({
        "token": jeton,
        "membre": {
            "user_id": m["ancien_user_id"],
            "nom": m["nom"],
            "prenom": m["prenom"],
            "telephone": m["telephone"],
            "statut_kyc": m["statut_kyc"],
        },
        "expire_dans_jours": DUREE_SESSION.days,
    }, "Connexion réussie.")


@action("deconnexion")
def deconnexion(base, d, session, jeton):
    base.executer("UPDATE sessions SET statut = 'REVOQUEE' WHERE session_id = %s",
                  (session["session_id"],))
    base.conn.commit()
    return succes({"ok": True}, "Déconnecté.")


@action("moi")
def moi(base, d, session, jeton):
    return succes({
        "user_id": session["ancien_user_id"],
        "nom": session["nom"],
        "prenom": session["prenom"],
        "telephone": session["telephone"],
        "statut_kyc": session["statut_kyc"],
    }, "")


@action("soldes")
def soldes(base, d, session, jeton):
    lignes = base.tous(
        """SELECT nature, code, devise, solde
             FROM comptes WHERE membre_id = %s ORDER BY nature""",
        (session["membre_id"],),
    )
    par_nature = {l["nature"]: float(l["solde"]) for l in lignes}
    return succes({
        "disponible": par_nature.get("membre_disponible", 0.0),
        "parrainage": par_nature.get("membre_parrainage", 0.0),
        "acompte": par_nature.get("membre_acompte", 0.0),
        "devise": lignes[0]["devise"] if lignes else "XOF",
        "detail": par_nature,
    }, "")


@action("releve")
def releve(base, d, session, jeton):
    limite = max(1, min(200, int((d or {}).get("limite") or 50)))
    lignes = base.tous(
        """SELECT o.reference, o.type, o.sens, o.statut, o.montant, o.devise,
                  o.cree_le, o.finalise_le, o.libelle,
                  e.montant AS effet
             FROM operations o
             JOIN ecritures e ON e.operation_id = o.operation_id
             JOIN comptes c   ON c.compte_id = e.compte_id
            WHERE c.membre_id = %s
            ORDER BY o.cree_le DESC
            LIMIT %s""",
        (session["membre_id"], limite),
    )
    return succes({
        "operations": [{
            "reference": l["reference"],
            "type": l["type"],
            "sens": l["sens"],
            "statut": l["statut"],
            "montant": float(l["montant"]),
            "effet_sur_solde": float(l["effet"]),
            "devise": l["devise"],
            "date": l["cree_le"].isoformat(),
            "libelle": l["libelle"],
        } for l in lignes],
        "total": len(lignes),
    }, "")


@action("sante", acces="public")
def sante(base, d):
    un = base.un("SELECT 1 AS ok")
    base.un("SELECT count(*) FROM membres")
    return succes({"base": bool(un and un["ok"] == 1)}, "Service en ligne.")
