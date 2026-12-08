"""Lecture de `.env` : utilisée, mais jamais au détriment d'une vraie variable."""

import os

import pytest

import env_local


def ecrire(tmp_path, contenu, nom=".env"):
    f = tmp_path / nom
    f.write_text(contenu, encoding="utf-8")
    return f


def test_lit_une_valeur_simple(tmp_path, monkeypatch):
    monkeypatch.delenv("EPARGNE_ESSAI", raising=False)
    f = ecrire(tmp_path, "EPARGNE_ESSAI=valeur-1\n")
    env_local.charger([f])
    assert os.environ["EPARGNE_ESSAI"] == "valeur-1"


def test_ne_remplace_pas_une_variable_existante(tmp_path, monkeypatch):
    monkeypatch.setenv("EPARGNE_ESSAI", "deja-la")
    f = ecrire(tmp_path, "EPARGNE_ESSAI=du-fichier\n")
    env_local.charger([f])
    assert os.environ["EPARGNE_ESSAI"] == "deja-la", \
        "l'environnement réel doit primer sur le fichier"


def test_gere_guillemets_commentaires_et_export(tmp_path, monkeypatch):
    monkeypatch.delenv("A", raising=False)
    monkeypatch.delenv("B", raising=False)
    f = ecrire(tmp_path, "# commentaire\n\nexport A='entre guillemets'\nB=\"double\"\n")
    env_local.charger([f])
    assert os.environ["A"] == "entre guillemets"
    assert os.environ["B"] == "double"


def test_fichier_absent_ne_leve_pas(tmp_path):
    assert env_local.charger([tmp_path / "inexistant"]) == []


def test_url_avec_caracteres_speciaux(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    url = "postgresql://user:p%40ss%3Aword@ep-x.eu-central-1.aws.neon.tech/neondb?sslmode=require"
    f = ecrire(tmp_path, f"DATABASE_URL={url}\n")
    env_local.charger([f])
    assert os.environ["DATABASE_URL"] == url


def test_db_chaine_charge_le_fichier_si_absent(tmp_path, monkeypatch):
    """Le filet de sécurité de db.chaine() doit fonctionner."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    url = "postgresql://u:p@h:5432/d"
    fichier = tmp_path / "envfile"
    fichier.write_text(f"DATABASE_URL={url}\n", encoding="utf-8")
    monkeypatch.setattr(env_local, "CHEMINS_PAR_DEFAUT", (fichier,))

    env_local.charger()          # exactement ce que fait db.chaine()
    import db
    assert db.chaine() == url
