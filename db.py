"""Accès à PostgreSQL. Une seule dépendance : psycopg 3."""

import os
import psycopg
from psycopg.rows import dict_row


def chaine() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        # `neon init` écrit .env à la racine : on le lit ici si l'appelant
        # n'a pas déjà chargé l'environnement.
        import env_local
        env_local.charger()
        url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError(
            "DATABASE_URL n'est pas défini. Exemple : "
            "postgresql://user:motdepasse@hote:5432/epargne"
        )
    return url


def connecter() -> psycopg.Connection:
    # prepare_threshold=None désactive les requêtes préparées : indispensable
    # derrière un pooler en mode transaction (Neon `-pooler`, PgBouncer), où
    # deux requêtes consécutives peuvent atterrir sur des sessions différentes.
    return psycopg.connect(chaine(), row_factory=dict_row, autocommit=False,
                           prepare_threshold=None)


class Base:
    """Connexion ouverte pour la durée d'une requête HTTP."""

    def __init__(self, conn):
        self.conn = conn

    def un(self, sql, params=None):
        with self.conn.cursor() as c:
            c.execute(sql, params or ())
            return c.fetchone()

    def tous(self, sql, params=None):
        with self.conn.cursor() as c:
            c.execute(sql, params or ())
            return c.fetchall()

    def executer(self, sql, params=None):
        with self.conn.cursor() as c:
            c.execute(sql, params or ())
            return c.rowcount
