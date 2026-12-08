"""Lecture d'un fichier `.env`, sans dépendance externe.

Nécessaire parce que `neon init` écrit ses chaînes de connexion dans `.env` à
la racine du dépôt : sans ce chargeur, l'application ne les verrait pas.

Règle : **une variable déjà présente dans l'environnement gagne toujours**.
C'est ce qui permet à Cloud Run (variables d'environnement) de primer sur un
`.env` laissé par mégarde dans l'image.

Aucune valeur n'est jamais journalisée.
"""

import os
import pathlib

RACINE = pathlib.Path(__file__).resolve().parent
CHEMINS_PAR_DEFAUT = (RACINE.parent / ".env", RACINE / ".env")


def _lire(chemin):
    trouves = {}
    try:
        texte = pathlib.Path(chemin).read_text(encoding="utf-8")
    except (FileNotFoundError, PermissionError, UnicodeDecodeError):
        return trouves

    for brute in texte.splitlines():
        ligne = brute.strip()
        if not ligne or ligne.startswith("#") or "=" not in ligne:
            continue
        if ligne.startswith("export "):
            ligne = ligne[len("export "):].lstrip()
        cle, _, valeur = ligne.partition("=")
        cle = cle.strip()
        valeur = valeur.strip()
        if not cle:
            continue
        if len(valeur) >= 2 and valeur[0] == valeur[-1] and valeur[0] in "\"'":
            valeur = valeur[1:-1]
        trouves[cle] = valeur
    return trouves


def charger(chemins=None):
    """Charge les fichiers indiqués (ou les chemins par défaut)."""
    charges = {}
    for chemin in (chemins or CHEMINS_PAR_DEFAUT):
        for cle, valeur in _lire(chemin).items():
            if cle in os.environ:
                continue
            os.environ[cle] = valeur
            charges[cle] = True
    return sorted(charges)
