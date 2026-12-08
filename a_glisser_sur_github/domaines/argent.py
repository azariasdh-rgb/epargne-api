"""Argent : dépôt, retrait, idempotence, annulation.

Deux principes :

1. Une action exposée au navigateur ne fait qu'INITIER. Elle ne crédite rien.
   Le crédit n'a lieu qu'après confirmation par le prestataire (`finaliser_depot`),
   qui n'est pas exposée : c'est l'adaptateur FedaPay qui l'appellera, après
   avoir vérifié la signature.

2. Un retrait RÉSERVE le montant : le membre est débité tout de suite, l'argent
   part sur le compte d'attente. Si le prestataire échoue, `annuler_retrait`
   rend exactement ce qui a été pris. C'est la correction du défaut constaté
   en production, où trois retraits échoués avaient débité les membres.
"""

from decimal import Decimal, InvalidOperation

from routeur import action, Metier, succes

PLAFOND_DEPOT = Decimal("1000000")
PLAFOND_RETRAIT = Decimal("500000")


def _montant(valeur, plafond):
    try:
        m = Decimal(str(valeur)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        raise Metier("MONTANT_INVALIDE", "Montant illisible.")
    if m <= 0:
        raise Metier("MONTANT_INVALIDE", "Le montant doit être supérieur à zéro.")
    if m > plafond:
        raise Metier("MONTANT_TROP_ELEVE",
                     "Montant au-delà du plafond autorisé.")
    return m


def _cle(d):
    cle = str((d or {}).get("cle_idempotence") or "").strip()
    if len(cle) < 8:
        raise Metier("CLE_MANQUANTE",
                     "Clé d'idempotence obligatoire (8 caractères minimum) : "
                     "sans elle, une opération peut être rejouée.")
    return cle


def _compte_membre(base, membre_id, nature):
    r = base.un(
        "SELECT compte_id, solde FROM comptes "
        "WHERE membre_id = %s AND nature = %s FOR UPDATE",
        (membre_id, nature),
    )
    if not r:
        raise Metier("COMPTE_ABSENT", "Ce compte n'existe pas.")
    return r


def _compte_plateforme(base, nature):
    r = base.un("SELECT compte_id FROM comptes WHERE code = %s", ("PLATEFORME-" + nature.upper(),))
    if r:
        return r["compte_id"]
    base.executer(
        "INSERT INTO comptes (code, nature, devise) VALUES (%s, %s, 'XOF')",
        ("PLATEFORME-" + nature.upper(), nature),
    )
    return base.un("SELECT compte_id FROM comptes WHERE code = %s",
                   ("PLATEFORME-" + nature.upper(),))["compte_id"]


def _ecrire(base, operation_id, compte_id, montant, libelle):
    base.executer(
        "INSERT INTO ecritures (operation_id, compte_id, montant, libelle) "
        "VALUES (%s, %s, %s, %s)",
        (operation_id, compte_id, montant, libelle),
    )


def _deja_faite(base, cle):
    r = base.un(
        """SELECT o.operation_id, o.reference, o.statut, o.montant, o.type
             FROM cles_idempotence k
             JOIN operations o ON o.operation_id = k.operation_id
            WHERE k.cle = %s""",
        (cle,),
    )
    return r


def _nouvelle_operation(base, reference, type_, sens, montant, membre_id, libelle):
    base.executer(
        """INSERT INTO operations (reference, type, sens, statut, montant,
                                   membre_id, libelle)
           VALUES (%s, %s, %s, 'EN_ATTENTE', %s, %s, %s)""",
        (reference, type_, sens, montant, membre_id, libelle),
    )
    return base.un("SELECT operation_id FROM operations WHERE reference = %s",
                   (reference,))["operation_id"]


# ------------------------------------------------------------------ dépôt ---

@action("initier_depot")
def initier_depot(base, d, session, jeton):
    """Crée une intention de dépôt. NE CRÉDITE RIEN."""
    montant = _montant((d or {}).get("montant"), PLAFOND_DEPOT)
    cle = _cle(d)
    agregateur = str((d or {}).get("agregateur") or "FEDAPAY").upper()

    deja = _deja_faite(base, cle)
    if deja:
        return succes({
            "reference": deja["reference"],
            "statut": deja["statut"],
            "montant": float(deja["montant"]),
            "rejoue": True,
        }, "Opération déjà enregistrée.")

    reference = "DEP-" + cle[:24]
    op = _nouvelle_operation(base, reference, "depot", "ENTREE", montant,
                             session["membre_id"], "Dépôt " + agregateur)
    base.executer("INSERT INTO cles_idempotence (cle, operation_id) VALUES (%s, %s)",
                  (cle, op))
    base.executer("UPDATE operations SET agregateur = %s WHERE operation_id = %s",
                  (agregateur, op))
    base.conn.commit()

    return succes({
        "reference": reference,
        "statut": "EN_ATTENTE",
        "montant": float(montant),
        "agregateur": agregateur,
        "rejoue": False,
    }, "Dépôt initié. Le solde ne sera crédité qu'après confirmation.")


def finaliser_depot(base, reference, montant_recu, commission=Decimal("0")):
    """Crédite un dépôt CONFIRMÉ par le prestataire.

    Non exposée comme action : seul l'adaptateur de paiement, après vérification
    de la signature, doit l'appeler.
    """
    op = base.un(
        "SELECT operation_id, statut, montant, membre_id FROM operations "
        "WHERE reference = %s FOR UPDATE", (reference,))
    if not op:
        raise Metier("OPERATION_INCONNUE", "Référence inconnue : " + str(reference))

    # Idempotence : un dépôt déjà crédité ne l'est pas une seconde fois.
    if op["statut"] == "REUSSIE":
        return {"reference": reference, "deja_finalisee": True,
                "montant": float(op["montant"])}

    recu = Decimal(str(montant_recu)).quantize(Decimal("0.01"))
    comm = Decimal(str(commission)).quantize(Decimal("0.01"))
    if recu <= 0:
        raise Metier("MONTANT_INVALIDE", "Montant reçu invalide.")
    if comm < 0 or comm >= recu:
        raise Metier("COMMISSION_INVALIDE", "Commission incohérente.")

    net = recu - comm
    compte_membre = _compte_membre(base, op["membre_id"], "membre_disponible")["compte_id"]
    caisse = _compte_plateforme(base, "caisse_plateforme")
    commissions = _compte_plateforme(base, "commissions")

    # Convention signée, somme nulle :
    #   un compte de membre POSITIF = ce que la plateforme lui doit ;
    #   `commissions` POSITIF = gain de la plateforme (réduit sa dette nette) ;
    #   `caisse_plateforme` NÉGATIF = contrepartie de la dette envers les membres.
    # Dépôt de 10 000, commission 500 : membre +9 500, commissions +500, caisse −10 000.
    _ecrire(base, op["operation_id"], compte_membre, net, "dépôt crédité")
    if comm > 0:
        _ecrire(base, op["operation_id"], commissions, comm, "commission")
    _ecrire(base, op["operation_id"], caisse, -recu, "dépôt reçu")

    base.executer(
        "UPDATE operations SET statut='REUSSIE', montant=%s, frais=%s, "
        "commission=%s, finalise_le=now(), maj_le=now() WHERE operation_id=%s",
        (recu, comm, comm, op["operation_id"]))
    base.executer(
        "INSERT INTO journal_audit (acteur, action, cible_type, cible_id, operation_id) "
        "VALUES ('systeme', 'depot_finalise', 'operation', %s, %s)",
        (reference, op["operation_id"]))
    return {"reference": reference, "deja_finalisee": False, "montant": float(recu),
            "net_credite": float(net)}


# ---------------------------------------------------------------- retrait ---

@action("initier_retrait")
def initier_retrait(base, d, session, jeton):
    """Réserve le montant : le membre est débité immédiatement."""
    montant = _montant((d or {}).get("montant"), PLAFOND_RETRAIT)
    cle = _cle(d)

    deja = _deja_faite(base, cle)
    if deja:
        return succes({
            "reference": deja["reference"],
            "statut": deja["statut"],
            "montant": float(deja["montant"]),
            "rejoue": True,
        }, "Opération déjà enregistrée.")

    compte = _compte_membre(base, session["membre_id"], "membre_disponible")
    if compte["solde"] < montant:
        raise Metier("SOLDE_INSUFFISANT",
                     "Solde insuffisant : disponible %.0f F." % compte["solde"])

    reference = "RET-" + cle[:24]
    op = _nouvelle_operation(base, reference, "retrait", "SORTIE", montant,
                             session["membre_id"], "Retrait")
    attente = _compte_plateforme(base, "attente_verification")

    # membre −montant ; attente +montant
    _ecrire(base, op, compte["compte_id"], -montant, "retrait réservé")
    _ecrire(base, op, attente, montant, "en attente de décaissement")

    base.executer("INSERT INTO cles_idempotence (cle, operation_id) VALUES (%s, %s)",
                  (cle, op))
    base.conn.commit()

    return succes({
        "reference": reference,
        "statut": "EN_ATTENTE",
        "montant": float(montant),
        "nouveau_solde": float(compte["solde"] - montant),
        "rejoue": False,
    }, "Retrait réservé. Le solde sera restitué si le décaissement échoue.")


def annuler_retrait(base, reference, motif="échec du décaissement"):
    """Rend au membre ce qui a été réservé. À appeler sur tout échec.

    C'est la correction du défaut constaté : en production, trois retraits
    échoués avaient débité les membres sans restitution.
    """
    op = base.un(
        "SELECT operation_id, statut, montant, membre_id FROM operations "
        "WHERE reference = %s FOR UPDATE", (reference,))
    if not op:
        raise Metier("OPERATION_INCONNUE", "Référence inconnue : " + str(reference))
    if op["statut"] in ("ECHOUEE", "ANNULEE"):
        return {"reference": reference, "deja_annulee": True}
    if op["statut"] == "REUSSIE":
        raise Metier("DEJA_REUSSIE",
                     "Un retrait réussi ne s'annule pas : passez par une écriture inverse.")

    montant = op["montant"]
    compte = _compte_membre(base, op["membre_id"], "membre_disponible")
    attente = _compte_plateforme(base, "attente_verification")

    # On inverse : membre +montant ; attente −montant
    _ecrire(base, op["operation_id"], compte["compte_id"], montant, "restitution " + motif)
    _ecrire(base, op["operation_id"], attente, -montant, "attente libérée")

    base.executer(
        "UPDATE operations SET statut='ECHOUEE', finalise_le=now(), maj_le=now(), "
        "meta = jsonb_set(meta, '{motif}', to_jsonb(%s::text)) WHERE operation_id=%s",
        (motif, op["operation_id"]))
    base.executer(
        "INSERT INTO journal_audit (acteur, action, cible_type, cible_id, operation_id, detail) "
        "VALUES ('systeme', 'retrait_annule', 'operation', %s, %s, jsonb_build_object('motif', %s::text))",
        (reference, op["operation_id"], motif))
    return {"reference": reference, "deja_annulee": False,
            "montant_rendu": float(montant)}


def finaliser_retrait(base, reference):
    """Le prestataire a payé : l'argent quitte le compte d'attente."""
    op = base.un(
        "SELECT operation_id, statut, montant, membre_id FROM operations "
        "WHERE reference = %s FOR UPDATE", (reference,))
    if not op:
        raise Metier("OPERATION_INCONNUE", "Référence inconnue : " + str(reference))
    if op["statut"] == "REUSSIE":
        return {"reference": reference, "deja_finalisee": True}
    if op["statut"] in ("ECHOUEE", "ANNULEE"):
        raise Metier("OPERATION_CLOSE", "Cette opération est déjà clôturée.")

    montant = op["montant"]
    attente = _compte_plateforme(base, "attente_verification")
    caisse = _compte_plateforme(base, "caisse_plateforme")

    _ecrire(base, op["operation_id"], attente, -montant, "décaissement effectué")
    _ecrire(base, op["operation_id"], caisse, montant, "sortie de caisse")

    base.executer(
        "UPDATE operations SET statut='REUSSIE', finalise_le=now(), maj_le=now() "
        "WHERE operation_id=%s", (op["operation_id"],))
    base.executer(
        "INSERT INTO journal_audit (acteur, action, cible_type, cible_id, operation_id) "
        "VALUES ('systeme', 'retrait_finalise', 'operation', %s, %s)",
        (reference, op["operation_id"]))
    return {"reference": reference, "deja_finalisee": False, "montant": float(montant)}
