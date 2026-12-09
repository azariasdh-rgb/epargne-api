"""Configuration : `config` et `pays_operateurs`.

Dans le backend actuel, ces deux routes renvoient **le même payload** (elles
pointent toutes deux vers `apiConfig_`). On reproduit ce comportement tel quel :
le site appelle les deux, et changer la réponse de l'une le casserait.

Les valeurs viennent de trois sources, dans cet ordre :
  1. la table `parametres` (reprise de l'onglet du même nom, 481 lignes)
  2. les constantes extraites du .gs (`constantes.py`), pour les DEFAUTS
  3. les réglages de plateforme (équivalent des propriétés du script)
"""

import constantes as C
import os

from routeur import action, succes

VRAIS = {"TRUE", "1", "OUI", "VRAI", "YES", "ON"}


def _est_vrai(v):
    return str(v if v is not None else "").strip().upper() in VRAIS


def _typer(valeur, typ):
    t = str(typ or "").lower()
    if t in ("number", "decimal", "numeric"):
        try:
            return float(valeur)
        except (TypeError, ValueError):
            return valeur
    if t in ("entier", "integer", "int"):
        try:
            return int(float(valeur))
        except (TypeError, ValueError):
            return valeur
    if t in ("boolean", "booleen", "bool"):
        return _est_vrai(valeur)
    return valeur


def param(base, cle):
    """Équivalent de `getParam_` : la base d'abord, sinon DEFAUTS du .gs."""
    r = base.un("SELECT valeur, type FROM parametres WHERE cle = %s", (cle,))
    if r and r["valeur"] not in (None, ""):
        return _typer(r["valeur"], r["type"])
    return C.DEFAUTS.get(cle)


def reglage(base, cle, defaut):
    """Équivalent de `prop_` : les propriétés du script, désormais en base."""
    r = base.un("SELECT valeur FROM parametres WHERE cle = %s", (cle,))
    if r and r["valeur"] not in (None, ""):
        return r["valeur"]
    return defaut


def agregateur_actif(base):
    return str(reglage(base, "AGGREGATEUR_ACTIF", C.AGGREGATEUR_DEFAUT)).upper()


def est_mode_test(base):
    """TEST ou PRODUCTION — trois sources, dans cet ordre.

    1. une ligne MODE_TEST explicite dans `parametres` (le cas historique) ;
    2. la variable d'environnement MODE_TEST (Render) ;
    3. la constante du .gs.

    Sans l'étape 2, un service déployé sans ligne MODE_TEST restait en bac à
    sable : il utilisait la clé de TEST et refusait l'argent réel, sans que rien
    ne le signale. C'est exactement le genre de panne silencieuse qu'on veut
    rendre impossible.
    """
    ligne = base.un("SELECT valeur FROM parametres WHERE cle = %s", ("MODE_TEST",))
    if ligne and ligne["valeur"] not in (None, ""):
        return _est_vrai(ligne["valeur"])

    env = os.environ.get("MODE_TEST")
    if env not in (None, "") and str(env).strip():
        return str(env).strip().lower() in ("true", "1", "oui", "yes", "on")

    return C.MODE_TEST_DEFAUT


def agregateur_redondance(base):
    """Port de `agregateurRedondance_`, y compris le verrou v7.18.11.

    Par défaut la redondance est FERMÉE : sans autorisation explicite, aucune
    bascule vers un agrégateur de secours. C'est le correctif de production.
    """
    if not _est_vrai(reglage(base, "REDONDANCE_ACTIVE", "true")):
        return ""
    if not _est_vrai(reglage(base, "PAIEMENT_SECOURS_AUTORISE", "false")):
        return ""

    actif = agregateur_actif(base)
    defaut = "PAYDUNYA" if actif == "KKIAPAY" else "KKIAPAY"
    secours = str(reglage(base, "AGGREGATEUR_REDONDANCE", defaut) or "").upper()
    if not secours:
        secours = str(defaut).upper()
    if not secours or secours not in C.AGGREGATEURS_CONNUS:
        return ""
    if secours == actif:
        return ""
    return secours


def kkiapay_cle_publique(base):
    return str(reglage(base, "KKIAPAY_PUBLIC_KEY", "") or "")


def chaine_code(base):
    """Port de `chaineCode_`."""
    if str(param(base, "VERIFICATION_MODALITE") or "POPUP").upper() == "POPUP":
        return "AFFICHAGE_APP"
    if str(reglage(base, "SMS_GATEWAY_URL", "") or "").strip():
        return "PASSERELLE"
    if est_mode_test(base):
        return "JOURNAL_TEST"
    return ""


def verification_sms(base):
    """Port de `etatVerificationSms_` et `reglagesCodeSms_`."""
    demande = _est_vrai(param(base, "SMS_OBLIGATOIRE"))
    chaine = chaine_code(base)
    livre = chaine == "PASSERELLE"
    strict = _est_vrai(param(base, "SMS_STRICT"))
    passerelle = bool(str(reglage(base, "SMS_GATEWAY_URL", "") or "").strip())

    avertissement = ""
    if demande and chaine == "AFFICHAGE_APP":
        avertissement = (
            "Code de validation affiché dans l'application : le client ne peut pas "
            "créer son compte sans recopier le code, mais cela ne prouve PAS que le "
            "numéro lui appartient."
        )
    elif demande and not livre and strict:
        avertissement = (
            "SMS_STRICT est actif et aucune passerelle SMS n'est configurée : "
            "AUCUNE inscription ne peut aboutir."
        )
    elif demande and not livre:
        avertissement = (
            "Vérification du numéro par SMS SUSPENDUE : aucun SMS ne peut être envoyé, "
            "les inscriptions restent ouvertes et les comptes sont marqués « numéro non vérifié »."
        )

    def nombre(cle, mini, maxi, defaut):
        try:
            v = int(float(param(base, cle) or defaut))
        except (TypeError, ValueError):
            v = defaut
        return max(mini, min(maxi, v))

    return {
        "demande": demande,
        "obligatoire": demande and (livre or strict),
        "strict": strict,
        "livre": livre,
        "modalite": "POPUP" if chaine == "AFFICHAGE_APP" else "SMS",
        "chaine": chaine or "INDISPONIBLE",
        "preuve_telephone": chaine == "PASSERELLE",
        "passerelle_configuree": passerelle,
        "longueur_code": nombre("SMS_CODE_LONGUEUR", 4, 8, 6),
        "validite_minutes": nombre("SMS_CODE_VALIDITE", 1, 60, 10),
        "max_tentatives": nombre("SMS_MAX_TENTATIVES", 1, 10, 5),
        "max_demandes": nombre("SMS_MAX_DEMANDES", 1, 20, 5),
        "fenetre_minutes": nombre("SMS_FENETRE", 1, 1440, 60),
        "avertissement": avertissement,
    }


def catalogue_pays_operateurs(base, agregateur):
    """Port de `cataloguePaysOperateurs`."""
    agg = str(agregateur or agregateur_actif(base)).upper()
    devises = C.DEVISES_AGREGATEUR.get(agg, [])
    propriete = C.PROPS_OPERATEUR.get(agg)

    sortie = []
    for pays in C.PAYS:
        if not pays.get("actif"):
            continue
        if pays.get("devise") not in devises:
            continue
        operateurs = [o for o in pays.get("operateurs", []) if propriete and o.get(propriete)]
        if not operateurs:
            continue
        sortie.append({
            "code": pays.get("code"),
            "nom": pays.get("nom"),
            "indicatif": pays.get("indicatif"),
            "devise": pays.get("devise"),
            "longueur_numero": pays.get("longueur_numero"),
            "operateurs": [{"code": o.get("code"), "nom": o.get("nom"),
                            "logo": o.get("logo")} for o in operateurs],
        })
    return sortie


def catalogue_carnets(base):
    """Port de `catalogueCarnets_`, mais lu depuis PostgreSQL."""
    lignes = base.tous(
        """SELECT modele_code, nom, description, mode, duree_annees,
                  mise, nb_cases, prix_carnet
             FROM carnet_modeles WHERE actif ORDER BY modele_code"""
    )
    out = []
    for m in lignes:
        info = C.MODES_CARNET.get(str(m["mode"]), C.MODES_CARNET["MENSUEL"])
        nb = int(m["nb_cases"]) or info["cases_par_an"] * int(m["duree_annees"])
        mise = float(m["mise"])
        out.append({
            "modele_code": m["modele_code"],
            "nom": m["nom"],
            "description": m["description"] or "",
            "mode": m["mode"],
            "mode_libelle": info["libelle"],
            "duree_annees": int(m["duree_annees"]),
            "mise": mise,
            "nb_cases": nb,
            "prix_carnet": float(m["prix_carnet"]),
            "montant_total_a_verser": mise * nb,
        })
    return out


# ------------------------------------------------------------------ routes ---

@action("config", acces="public")
def config(base, d):
    return _configuration(base, d)


@action("pays_operateurs", acces="public")
def pays_operateurs(base, d):
    # Même implémentation que `config` : c'est ce que fait le backend actuel.
    return _configuration(base, d)


def _configuration(base, d):
    agregateur = str((d or {}).get("agregateur") or agregateur_actif(base)).upper()
    redondance = agregateur_redondance(base)

    data = {
        "application": {
            "nom": C.APP["nom"],
            "slogan": C.APP["slogan"],
            "version": C.APP["version"],
            "devise": C.APP["devise"],
        },
        "carnets_modeles": catalogue_carnets(base),
        "agregateur": agregateur,
        "mode": "TEST" if est_mode_test(base) else "PRODUCTION",
        "pays": catalogue_pays_operateurs(base, agregateur),
        "frais": {
            "commission_plateforme_taux": param(base, "COMMISSION_PLATEFORME_TAUX"),
            "frais_retrait_taux": param(base, "FRAIS_RETRAIT_TAUX"),
            "acompte_taux": param(base, "ACOMPTE_TAUX"),
            "taux_interet_cycle": param(base, "TAUX_INTERET_CYCLE"),
            "duree_cycle_jours": param(base, "DUREE_CYCLE_JOURS"),
            "montant_min_depot": param(base, "MONTANT_MIN_DEPOT"),
            "montant_max_depot": param(base, "MONTANT_MAX_DEPOT"),
            "montant_min_retrait": param(base, "MONTANT_MIN_RETRAIT"),
            "multiple_montant": param(base, "MULTIPLE_MONTANT"),
            "penalite_retard_jour": param(base, "PENALITE_RETARD_JOUR"),
        },
        "paliers": C.NIVEAUX_PRET,
        "types_piece": C.TYPES_PIECE,
        "verification_sms": verification_sms(base),
        "frequences_tontine": list(C.FREQUENCES.keys()),
        "redondance": {"agregateur": redondance, "active": bool(redondance)},
        "kkiapay": {
            "public_key": kkiapay_cle_publique(base),
            "sandbox": est_mode_test(base),
            "devise": "XOF",
        },
    }

    # Les deux surcharges du backend actuel enrichissent ce payload.
    data["securite"] = {"pin_mouvements": True}

    return succes(data, "Configuration.")
