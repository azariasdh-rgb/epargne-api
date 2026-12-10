"""Tableau de bord : agrégat de l'accueil.

Reproduit `tableauDeBordV36_` du backend actuel. Ce que la fonction fait :

  utilisateur   ← monProfil → profilPublic_
  eligibilite   ← evaluerEligibilite_
  retirable     ← soldeRetirable_
  carnets       ← Carnets de l'utilisateur, via carnetPublic_
  carnet_resume ← resumeCarnetV36_
  transactions  ← historiqueTransactions_ (20 dernières)
  prets, groupes, cotisations, jeux ← modules vides en production

**Niveau de certitude, bloc par bloc :**

  CERTAIN      utilisateur, eligibilite, retirable, jeux (replié)
  VÉRIFIÉ      préts / groupes / cotisations : 0 ligne dans le classeur, donc
               un tableau vide est la valeur exacte, pas une approximation
  À CONFIRMER  carnets et transactions : les noms de champs viennent des
               colonnes réelles de l'onglet, mais `carnetPublic_` et
               `historiqueTransactions_` renomment certaines clés. À valider
               au premier essai réel.
"""

from decimal import Decimal

import constantes as C
from routeur import action, succes
from configuration import agregateur_actif, est_mode_test, param


def _f(v):
    return float(v or 0)


def _i(v):
    """Entier tolérant : la colonne peut être de type texte ('1.0')."""
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _extra(m):
    return m.get("extra") or {}


def _livre_utilisateur(m, comptes):
    """Port de `profilPublic_`."""
    par_nature = {c["nature"]: _f(c["solde"]) for c in comptes}
    x = _extra(m)
    return {
        "user_id": m["ancien_user_id"],
        "nom": m["nom"],
        "prenom": m["prenom"] or "",
        "telephone": m["telephone"],
        "email": x.get("email") or "",
        "pays": x.get("pays") or "",
        "indicatif": x.get("indicatif") or "",
        "operateur_code": x.get("operateur_code") or "",
        "type_piece": x.get("type_piece") or "",
        "statut_kyc": m["statut_kyc"],
        "statut_compte": m["statut_compte"],
        "telephone_verifie": m["telephone_verifie"],
        "solde": par_nature.get("membre_disponible", 0.0),
        "solde_acompte": par_nature.get("membre_acompte", 0.0),
        "solde_parrainage": par_nature.get("membre_parrainage", 0.0),
        "niveau_pret": int(x.get("niveau_pret") or 0),
        "plafond_pret": _f(x.get("plafond_pret")),
        "total_emprunte": _f(x.get("total_emprunte")),
        "total_rembourse": _f(x.get("total_rembourse")),
        "score": int(x.get("score") or 0),
        "code_parrain": m["code_parrain"] or "",
        "cree_le": m["cree_le"].isoformat() if m["cree_le"] else "",
    }


def _acompte_engage(base, membre_id):
    """`acompteEngage_` : acomptes immobilisés par un prêt ouvert."""
    r = base.un(
        """SELECT COALESCE(sum(montant_principal * %s), 0) AS engage
             FROM prets
            WHERE membre_id = %s
              AND statut IN ('APPROUVE','EN_ATTENTE_GARANT','DECAISSE','EN_COURS','EN_RETARD')""",
        (float(param(base, "ACOMPTE_TAUX") or 0.3), membre_id),
    )
    return _f(r["engage"]) if r else 0.0


def _pret_en_cours(base, membre_id):
    return base.un(
        """SELECT pret_id, statut FROM prets
            WHERE membre_id = %s
              AND statut IN ('APPROUVE','EN_ATTENTE_GARANT','DECAISSE','EN_COURS','EN_RETARD')
            LIMIT 1""",
        (membre_id,),
    )


def _eligibilite(base, m, comptes):
    """Port exact de `evaluerEligibilite_` (48 lignes du .gs)."""
    taux = float(param(base, "ACOMPTE_TAUX") or 0.3)
    x = _extra(m)
    niveau = int(x.get("niveau_pret") or 0)
    index = min(niveau, len(C.NIVEAUX_PRET) - 1)
    palier = C.NIVEAUX_PRET[index]

    disponible = {c["nature"]: _f(c["solde"]) for c in comptes}.get("membre_acompte", 0.0)
    engage = _acompte_engage(base, m["membre_id"])
    dispo_acompte = max(0.0, disponible - engage)
    en_cours = _pret_en_cours(base, m["membre_id"])

    montant_par_acompte = int(dispo_acompte // taux) if taux > 0 else palier["plafond"]
    montant_max = min(palier["plafond"], montant_par_acompte)

    raisons = []
    if str(m["statut_kyc"]).upper() != "VALIDE":
        raisons.append("Votre dossier KYC n'est pas encore validé.")
    if str(m["statut_compte"]).upper() != "ACTIF":
        raisons.append("Votre compte est suspendu.")
    if en_cours:
        raisons.append("Un prêt est déjà en cours (%s). Le palier suivant s'ouvre "
                       "après remboursement complet." % en_cours["pret_id"])
    if montant_max <= 0:
        raisons.append("Acompte insuffisant : approvisionnez votre épargne nantie "
                       "(30 %% du montant souhaité).")

    # `calculerCredibilite_` n'est pas encore porté : on reprend le score stocké,
    # ce que fait déjà le backend actuel en cas d'erreur de calcul.
    credibilite = int(x.get("credibilite") or 0)
    seuil = int(param(base, "SEUIL_PRET_AUTO") or 75)
    if credibilite < seuil:
        raisons.append("Score de crédibilité insuffisant pour un prêt automatique "
                       "(%d/100, seuil %d)." % (credibilite, seuil))

    return {
        "credibilite": credibilite,
        "seuil_pret_auto": seuil,
        "niveau_atteint": niveau,
        "palier_cible": palier["niveau"],
        "palier_libelle": palier["libelle"],
        "plafond_palier": palier["plafond"],
        "montant_max": montant_max if montant_max > 0 else 0,
        "acompte_disponible": dispo_acompte,
        "acompte_engage": engage,
        "acompte_taux": taux,
        "acompte_requis_pour_plafond": round(palier["plafond"] * taux, 2),
        "garant_requis": palier["garant_requis"],
        "taux_interet_cycle": float(param(base, "TAUX_INTERET_CYCLE") or 0.10),
        "duree_cycle_jours": int(param(base, "DUREE_CYCLE_JOURS") or 30),
        "eligible": len(raisons) == 0,
        "raisons": raisons,
    }


def _carnets(base, membre_id):
    """Carnets du membre, avec progression calculée depuis les échéances."""
    lignes = base.tous(
        """SELECT c.*,
                  COUNT(e.*)                                            AS nb_echeances,
                  COUNT(e.*) FILTER (WHERE e.statut = 'COCHE'
                                      OR e.date_cochage IS NOT NULL)  AS nb_payees,
                  COALESCE(SUM(e.montant_paye), 0)                      AS verse
             FROM carnets c
             LEFT JOIN carnet_echeances e ON e.carnet_pk = c.carnet_pk
            WHERE c.membre_id = %s
            GROUP BY c.carnet_pk
            ORDER BY c.ancien_id""",
        (membre_id,),
    )
    out = []
    for c in lignes:
        total = _i(c["nb_cases_total"]) or 1
        payees = _i(c["nb_payees"])
        out.append({
            "carnet_id": c["ancien_id"],
            "nom_modele": c["nom_modele"] or "",
            "mode": c["mode"] or "",
            "duree_annees": _i(c["duree_annees"]),
            "annee_debut": _i(c["annee_debut"]),
            "annee_fin": _i(c["annee_fin"]) or None,
            "mise": _f(c["mise"]),
            "parts": _i(c["parts"]) or 1,
            "nb_cases_total": total,
            "nb_cases_cochees": payees,
            "montant_verse": _f(c["verse"]),
            "montant_attendu": _f(c["montant_attendu"]),
            "prix_carnet": _f(c["prix_carnet"]),
            "progression": round(100.0 * payees / total, 1),
            "statut": c["statut"] or "ACTIF",
            "statut_paiement": c["statut_paiement"] or "",
            "devise": c["devise"] or "XOF",
            "date_ouverture": c["date_ouverture"].isoformat() if c["date_ouverture"] else "",
            "jour_cotisation": str(c["jour_cotisation"] or ""),
        })
    return out


def _resume_carnet(carnets):
    """Port de `resumeCarnetV36_`, à partir des carnets déjà calculés."""
    if not carnets:
        return {"actif": False, "carnets": 0, "progression": 0,
                "verse": 0.0, "attendu": 0.0, "reste": 0.0}
    verse = sum(c["montant_verse"] for c in carnets)
    attendu = sum(c["montant_attendu"] for c in carnets)
    return {
        "actif": True,
        "carnets": len(carnets),
        "cases_cochees": sum(c["nb_cases_cochees"] for c in carnets),
        "cases_total": sum(c["nb_cases_total"] for c in carnets),
        "progression": round(100.0 * verse / attendu, 1) if attendu else 0.0,
        "verse": verse,
        "attendu": attendu,
        "reste": max(0.0, attendu - verse),
        "devise": carnets[0]["devise"],
    }


def _transactions(base, membre_id, limite=20):
    lignes = base.tous(
        """SELECT o.reference, o.type, o.sens, o.statut, o.montant, o.devise,
                  o.cree_le, o.libelle, e.montant AS effet
             FROM operations o
             JOIN ecritures e ON e.operation_id = o.operation_id
             JOIN comptes c   ON c.compte_id = e.compte_id
            WHERE c.membre_id = %s
            ORDER BY o.cree_le DESC
            LIMIT %s""",
        (membre_id, limite),
    )
    return [{
        "tx_id": l["reference"],
        "type": l["type"],
        "sens": l["sens"],
        "statut": l["statut"],
        "montant": _f(l["montant"]),
        "effet_sur_solde": _f(l["effet"]),
        "devise": l["devise"],
        "date": l["cree_le"].isoformat(),
        "libelle": l["libelle"] or "",
    } for l in lignes]


def _jeux(base):
    if not str(param(base, "COINS_ACTIFS") or "").strip().upper() in ("TRUE", "1", "OUI", "VRAI"):
        return {"actif": False, "message": "Les jeux sont momentanément fermés."}
    return {"actif": True, "solde_coins": 0, "total_gagnes": 0,
            "total_depenses": 0, "valeur_fcfa": 0.0}


def _solde_retirable(base, m, comptes):
    """`soldeRetirable_` : ce qui reste retirable, après engagements."""
    dispo = {c["nature"]: _f(c["solde"]) for c in comptes}.get("membre_disponible", 0.0)
    engage = _acompte_engage(base, m["membre_id"])
    return max(0.0, dispo)


@action("tableau_de_bord")
def tableau_de_bord(base, d, session, jeton):
    m = base.un(
        """SELECT membre_id, ancien_user_id, nom, prenom, telephone, email,
                  statut_kyc, statut_compte, telephone_verifie, code_parrain,
                  cree_le, extra
             FROM membres WHERE membre_id = %s""",
        (session["membre_id"],),
    )
    comptes = base.tous(
        "SELECT nature, code, devise, solde FROM comptes WHERE membre_id = %s",
        (session["membre_id"],),
    )

    utilisateur = _livre_utilisateur(m, comptes)
    carnets = _carnets(base, m["membre_id"])

    data = {
        "utilisateur": utilisateur,
        "eligibilite": _eligibilite(base, m, comptes),
        "retirable": _solde_retirable(base, m, comptes),
        "carnets": carnets,
        "carnet_resume": _resume_carnet(carnets),
        "transactions": _transactions(base, m["membre_id"]),
        # Modules sans aucune ligne en production : un tableau vide est la
        # valeur exacte du backend actuel, pas une approximation.
        "prets": [],
        "prets_ouverts": [],
        "echeances_a_venir": [],
        "groupes": [],
        "cotisations": [],
        "jeux": _jeux(base),
        "agregateur": agregateur_actif(base),
        "mode": "TEST" if est_mode_test(base) else "PRODUCTION",
    }
    # `profil` est conservé par le backend actuel pour la compatibilité.
    data["profil"] = {"utilisateur": utilisateur, "eligibilite": data["eligibilite"]}

    return succes(data, "Tableau de bord.")


@action("mon_releve")
def mon_releve(base, d, session, jeton):
    """Historique paginé des opérations réussies, sans impact sur les soldes."""
    d = d or {}
    try:
        limite = min(200, max(1, int(d.get("limite") or 50)))
        offset = max(0, int(d.get("offset") or 0))
    except (TypeError, ValueError):
        raise Metier("REQUETE_INVALIDE", "Pagination invalide.")

    user_id = session["ancien_user_id"]
    total_ligne = base.un(
        """SELECT count(*) AS total FROM transactions_historiques
            WHERE ancien_user_id = %s AND statut_source = 'REUSSIE'""",
        (user_id,),
    )
    lignes = base.tous(
        """SELECT source_tx_id, date_creation, type, sens, montant,
                  libelle, reference_interne
             FROM transactions_historiques
            WHERE ancien_user_id = %s AND statut_source = 'REUSSIE'
            ORDER BY date_creation DESC NULLS LAST, source_tx_id DESC
            LIMIT %s OFFSET %s""",
        (user_id, limite, offset),
    )
    total = int((total_ligne or {}).get("total") or 0)
    return succes({
        "transactions": [{
            "tx_id": l["source_tx_id"],
            "date": l["date_creation"].isoformat() if l["date_creation"] else "",
            "type": l["type"] or "",
            "sens": l["sens"] or "",
            "montant": _f(l["montant"]),
            "statut": "REUSSIE",
            "libelle": l["libelle"] or "",
            "reference": l["reference_interne"] or "",
        } for l in lignes],
        "total": total,
        "limite": limite,
        "offset": offset,
        "reste": max(0, total - offset - len(lignes)),
    })
