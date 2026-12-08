"""Sécurité : PIN, jetons de session, comparaison à temps constant.

L'algorithme du PIN reproduit EXACTEMENT `hashPin_` de
EPARGNE_Code_COMPLET_v7_18_25.gs (ligne 2742) :

    courant = sha256_hex(sel + '|' + pin)
    répéter <iter> fois : courant = hmac_sha256_hex(message=courant, clé=sel)

Le message du HMAC est la chaîne HEXADÉCIMALE (donc de l'ASCII), pas les octets
bruts : c'est ce que fait `Utilities.computeHmacSha256Signature(courant, sel)`
où `courant` est déjà une chaîne hex. Toute divergence ici rendrait tous les
comptes inaccessibles.
"""

import hashlib
import hmac
import secrets

PIN_ITERATIONS = 600


def hash_pin(pin: str, sel: str, iterations: int = None) -> str:
    """Empreinte du PIN. `iterations` vient de la colonne pin_iter DU MEMBRE."""
    n = int(iterations or PIN_ITERATIONS)
    courant = hashlib.sha256((str(sel) + "|" + str(pin)).encode("utf-8")).hexdigest()
    cle = str(sel).encode("utf-8")
    for _ in range(n):
        courant = hmac.new(cle, courant.encode("ascii"), hashlib.sha256).hexdigest()
    return courant


def egal_constant(a: str, b: str) -> bool:
    """Équivalent de `egalConstant_` : pas de sortie anticipée."""
    return hmac.compare_digest(str(a or ""), str(b or ""))


def nouveau_sel() -> str:
    return secrets.token_hex(16)


def nouveau_jeton() -> str:
    return secrets.token_urlsafe(32)


def empreinte_jeton(jeton: str) -> str:
    """Le jeton n'est jamais stocké en clair : seule son empreinte l'est."""
    return hashlib.sha256(str(jeton).encode("utf-8")).hexdigest()
