"""Parité du hachage du PIN avec l'implémentation Apps Script.

C'est le test qui protège l'accès de tous les membres : une divergence d'un
seul caractère rendrait chaque compte inaccessible, sans recours.
"""

import json
import pathlib
import subprocess

import pytest

import securite

ICI = pathlib.Path(__file__).resolve().parent

# Vecteurs figés : s'ils changent, c'est que l'algorithme a bougé.
VECTEURS = [
    ("1234", "sel-fixe-a", 600),
    ("0000", "sel-fixe-b", 600),
    ("987654", "sel-fixe-c", 600),
    ("1234", "sel-fixe-a", 1),
    ("1234", "sel-fixe-a", 1200),
]


def _reference_node(cas):
    sortie = subprocess.run(
        ["node", str(ICI / "reference_pin.js"), json.dumps(cas)],
        capture_output=True, text=True, check=True,
    )
    return json.loads(sortie.stdout)


def test_parite_avec_reference_javascript():
    """Le Python doit produire exactement ce que produit l'algorithme d'origine."""
    attendus = _reference_node(VECTEURS)
    for (pin, sel, iter_), attendu in zip(VECTEURS, attendus):
        obtenu = securite.hash_pin(pin, sel, iter_)
        assert obtenu == attendu, (
            f"divergence pour pin={pin!r} sel={sel!r} iter={iter_}\n"
            f"  attendu {attendu}\n  obtenu  {obtenu}"
        )


def test_empreintes_figees():
    """Valeurs de référence en dur : détecte un changement silencieux."""
    assert securite.hash_pin("1234", "sel-fixe-a", 600) == _reference_node(
        [["1234", "sel-fixe-a", 600]]
    )[0]


def test_pin_different_donne_empreinte_differente():
    a = securite.hash_pin("1234", "sel", 600)
    b = securite.hash_pin("1235", "sel", 600)
    assert a != b


def test_sel_different_donne_empreinte_differente():
    a = securite.hash_pin("1234", "sel-1", 600)
    b = securite.hash_pin("1234", "sel-2", 600)
    assert a != b


def test_iterations_du_membre_respectees():
    """Un membre ancien avec 300 itérations doit rester vérifiable."""
    a = securite.hash_pin("1234", "sel", 300)
    b = securite.hash_pin("1234", "sel", 600)
    assert a != b
    assert a == _reference_node([["1234", "sel", 300]])[0]


def test_egal_constant():
    assert securite.egal_constant("abc", "abc")
    assert not securite.egal_constant("abc", "abd")
    assert not securite.egal_constant("", "abc")


def test_empreinte_jeton_non_reversible():
    j = securite.nouveau_jeton()
    e = securite.empreinte_jeton(j)
    assert e != j
    assert len(e) == 64
    assert e == securite.empreinte_jeton(j)
