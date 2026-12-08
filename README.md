# API ÉPARGNE POUR TOUS — Flask + PostgreSQL

**Ce dossier ne va PAS dans Apps Script.** Apps Script ne sait pas exécuter Python et n'héberge pas PostgreSQL. Ce code tourne sur un serveur (Cloud Run, ou votre machine pour l'instant).

Apps Script continue de faire tourner la production. Les deux cohabitent : le site bascule d'un backend à l'autre en changeant `point_entree` dans `config.js`.

---

## Vérifié

```
20 tests, 0 échec
```

Dont la **parité du PIN** avec l'implémentation Apps Script, comparée à une
référence Node indépendante (`tests/reference_pin.js`) qui reproduit
`hashPin_` ligne pour ligne. Et un usage réel : 42 membres chargés,
`soldes` renvoie exactement le solde de la base.

---

## Lancer en local

```bash
cd backend
pip install -r requirements.txt

export DATABASE_URL="postgresql://user:motdepasse@hote:5432/epargne"
python -m flask --app app run --port 8080
```

Vérifier :

```bash
curl -s localhost:8080/sante
# {"ok":true,"api":"epargne-api","version":"0.1.0"}
```

## Tests

```bash
cd backend
DATABASE_URL="postgresql://…" python -m pytest tests -q
```

Les tests créent leur propre schéma dans la base indiquée : **ne les lancez pas
sur une base contenant des données réelles**, ils font `DROP SCHEMA public`.

---

## Actions disponibles

| Action | Accès | Entrée | Sortie |
|---|---|---|---|
| `sante` | public | — | `{base: true}` |
| `connexion` | public | `{telephone, pin}` | `{token, membre, expire_dans_jours}` |
| `deconnexion` | session | — | `{ok: true}` |
| `moi` | session | — | identité |
| `soldes` | session | — | `{disponible, parrainage, acompte, devise}` |
| `releve` | session | `{limite}` | liste des opérations |

**Contrat inchangé** : `POST /api` avec `{action, token, data}`, réponse
`{ok, api, version, message, data}` ou `{ok:false, error:{code, message}}`.
C'est ce qui permet de basculer le site sans le modifier.

---

## Sécurité en place

| Mesure | Où |
|---|---|
| PIN vérifié avec `pin_iter` **du membre** | `securite.hash_pin` |
| Comparaison à temps constant | `securite.egal_constant` |
| Jeton de session stocké **haché** | `sessions.jeton_hash` |
| Message identique si numéro inconnu ou PIN faux | `domaines/comptes.connexion` |
| Blocage après 5 tentatives, 15 minutes | `membres.bloque_jusqua` |
| Connexion tracée dans un journal inaltérable | `journal_audit` |
| Aucun solde écrit par l'API | les soldes viennent des `ecritures` |

---

## Ce qui n'est pas encore là

- `initier_depot`, `initier_retrait` et l'idempotence côté API
- l'adaptateur FedaPay et la vérification de signature des webhooks
- les rôles et permissions (administrateur, validateur de prêt)
- le chargement des pièces KYC vers R2
- le déploiement Cloud Run (Dockerfile à écrire)

Chacun de ces blocs vient **après** validation de celui-ci.
