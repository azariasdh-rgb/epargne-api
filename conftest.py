import os
import pathlib
import sys

import psycopg
import pytest

RACINE = pathlib.Path(__file__).resolve().parent            # ce dossier
sys.path.insert(0, str(RACINE))


def _schema_sql():
    """Trouve backend_postgres/schema.sql, quelle que soit l'arborescence.

    Le paquet déployé est plat (conftest.py à la racine) alors que le dépôt
    d'origine avait backend/tests/conftest.py : un chemin fixe se trompait
    d'un niveau et tous les tests échouaient avant même de s'exécuter.
    """
    for parent in [RACINE] + list(RACINE.parents):
        candidat = parent / "backend_postgres" / "schema.sql"
        if candidat.exists():
            return candidat
    raise RuntimeError(
        "backend_postgres/schema.sql introuvable — placez-le au-dessus de ce "
        "dossier, ou définissez EPT_SCHEMA_SQL.")


def _chemin_schema():
    force = os.environ.get("EPT_SCHEMA_SQL")
    return pathlib.Path(force) if force else _schema_sql()

PIN_TEST = "1234"
SEL_TEST = "sel-de-test-0001"
TEL_TEST = "+22890000099"


@pytest.fixture(scope="session")
def dsn():
    url = os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL non défini")
    return url


@pytest.fixture(scope="session", autouse=True)
def schema(dsn):
    """Applique le schéma sur une base vide, une fois pour la session."""
    sql = _chemin_schema().read_text(encoding="utf-8")
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        c.execute(sql)
    os.environ["DATABASE_URL"] = dsn
    return True


@pytest.fixture(autouse=True)
def donnees_reference(dsn, schema):
    """Valeurs de référence, identiques à la production.

    Les frais reprennent les trois lignes réelles de l'onglet Parametres ; les
    autres tombent sur DEFAUTS, exactement comme `getParam_`. Deux modèles de
    carnet suffisent à vérifier la lecture.
    """
    with psycopg.connect(dsn, autocommit=True) as c, c.cursor() as cur:
        cur.execute("TRUNCATE parametres, carnet_modeles")
        cur.executemany(
            "INSERT INTO parametres (cle, valeur, type) VALUES (%s, %s, %s)",
            [("COMMISSION_PLATEFORME_TAUX", "0.04", "decimal"),
             ("FRAIS_RETRAIT_TAUX", "0.01", "decimal"),
             ("ACOMPTE_TAUX", "0.3", "decimal")],
        )
        cur.executemany(
            "INSERT INTO carnet_modeles (modele_code, nom, mode, duree_annees, "
            "mise, nb_cases, prix_carnet, actif) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            [("MENSUEL-1AN", "Carnet mensuel 1 an", "MENSUEL", 1, 5000, 12, 500, True),
             ("HEBDO-1AN", "Carnet hebdomadaire 1 an", "HEBDOMADAIRE", 1, 1000, 52, 200, True),
             ("INACTIF", "Ancien modèle", "MENSUEL", 1, 5000, 12, 500, False)],
        )
    return True


@pytest.fixture()
def membre(dsn, schema):
    """Un membre avec un PIN connu, deux comptes, et un dépôt d'ouverture."""
    import securite

    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("TRUNCATE sessions, ecritures, operations, cles_idempotence, "
                  "journal_audit, comptes, membres RESTART IDENTITY CASCADE")
        c.execute(
            """INSERT INTO membres (ancien_user_id, nom, prenom, telephone,
                                    pin_hash, pin_salt, pin_iter, statut_kyc)
               VALUES ('U-TEST', 'TEST', 'Membre', %s, %s, %s, 600, 'VALIDE')
               RETURNING membre_id""",
            (TEL_TEST, securite.hash_pin(PIN_TEST, SEL_TEST, 600), SEL_TEST),
        )
        mid = c.execute("SELECT membre_id FROM membres WHERE ancien_user_id='U-TEST'").fetchone()[0]
        c.execute("INSERT INTO comptes (code, nature, membre_id, devise) VALUES "
                  "('MEM-T-DISPO','membre_disponible',%s,'XOF'),"
                  "('MEM-T-PARRAIN','membre_parrainage',%s,'XOF')", (mid, mid))
        c.execute("INSERT INTO comptes (code, nature, devise) VALUES ('REPRISE-T','contrepartie','XOF')")
        c.execute(
            """WITH op AS (
                 INSERT INTO operations (reference, type, sens, statut, montant,
                                         membre_id, finalise_le)
                 VALUES ('OUV-T','ouverture','INTERNE','REUSSIE',2500,%s,now())
                 RETURNING operation_id)
               INSERT INTO ecritures (operation_id, compte_id, montant, libelle)
               SELECT operation_id, (SELECT compte_id FROM comptes WHERE code='MEM-T-DISPO'), 2500, 'ouverture' FROM op
               UNION ALL
               SELECT operation_id, (SELECT compte_id FROM comptes WHERE code='REPRISE-T'), -2500, 'contrepartie' FROM op""",
            (mid,),
        )
    return {"telephone": TEL_TEST, "pin": PIN_TEST}


@pytest.fixture()
def carnet(dsn, membre):
    """Un carnet de 12 cases dont 3 cochées, pour le tableau de bord."""
    mid = None
    with psycopg.connect(dsn, autocommit=True) as c, c.cursor() as cur:
        cur.execute("SELECT membre_id FROM membres WHERE ancien_user_id='U-TEST'")
        mid = cur.fetchone()[0]
        cur.execute("""INSERT INTO carnets (ancien_id, membre_id, nom_modele, mode,
                          duree_annees, annee_debut, mise, nb_cases_total,
                          montant_attendu, devise, statut)
                       VALUES ('CAR-TEST', %s, 'Carnet test', 'MENSUEL', 1, 2026,
                               5000, 12, 60000, 'XOF', 'ACTIF')""", (mid,))
        cur.execute("SELECT carnet_pk FROM carnets WHERE ancien_id='CAR-TEST'")
        pk = cur.fetchone()[0]
        for n in range(1, 13):
            coche = n <= 3
            cur.execute("""INSERT INTO carnet_echeances
                             (carnet_pk, numero_case, statut, montant_paye, date_cochage)
                           VALUES (%s, %s, %s, %s, %s)""",
                        (pk, n, 'COCHE' if coche else 'A_COCHER',
                         5000 if coche else 0, 'now()' if coche else None))
    return {"carnet": "CAR-TEST", "cochees": 3, "total": 12}


@pytest.fixture()
def client(membre):
    import app as application
    application.app.config.update(TESTING=True)
    return application.app.test_client()


def appel(client, action, data=None, token=None):
    corps = {"action": action, "data": data or {}}
    if token:
        corps["token"] = token
    r = client.post("/api", json=corps)
    return r.status_code, r.get_json()
