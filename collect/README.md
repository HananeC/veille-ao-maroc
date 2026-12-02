# Partie 1 : Collect

Collecte quotidienne des avis d'appels d'offres publiés par des établissements publics marocains.
Même principe que le capstone : requêtes HTTP simples, **Gemini fait tout le parsing** (sortie structurée),
incrémental pour ne jamais payer deux fois le même travail.

## Fichiers

| Fichier | Rôle |
| --- | --- |
| `config/sources.yaml` | Liste des sites. Ajouter une source = ajouter un bloc |
| `config/tenders_table.yaml` | Schéma de la table landing (lu par Terraform et par Python) |
| `config/storage.yaml` | Noms du bucket, des datasets, du secret |
| `scraper.py` | Crawl poli : robots.txt respecté, 2 s entre requêtes, User-Agent explicite, nettoyage HTML |
| `llm_extract.py` | 2 appels Gemini : lignes d'une page de liste, détails d'un PDF d'avis |
| `pipeline.py` | Fusion liste + PDF, incrémental, CSV |
| `run_local.py` | Test local sans cloud (équivalent du test 5a) |
| `main.py` | Cloud Function : GCS (1 CSV par run) puis BigQuery en `WRITE_TRUNCATE` |

## Lancer en local (Codespace)

```bash
cd collect
pytest -q                                        # 11 tests, sans réseau ni Gemini
python run_local.py --source AMMC --max-pages 1  # vrai run sur 1 page
python run_local.py --source AMMC --max-pages 1  # relancé : 0 appel extract_tender_pdf
```

La clé Gemini doit être dans la variable `GEMINI_API_KEY` (secret Codespaces, ou `.env` chargé avec
`set -a && source .env && set +a`).

## Règles de l'incrémental

- Les champs de la **page de liste** (statut, attributaire, montant attribué, date limite) sont relus à chaque run :
  ce sont eux qui changent, et le snapshot SCD2 doit les voir bouger.
- Les champs du **PDF** (estimation, caution, procédure, secteur) ne sont extraits qu'une fois :
  AO déjà connu avec la même URL de PDF = réutilisation, sans téléchargement ni appel Gemini.
- Un avis rectificatif publie en général un nouveau PDF : il est alors relu.
- Run partiel (`source`, `max_pages`) : les AO connus non revus sont conservés, pour qu'un test sur une page
  n'efface pas le reste de la table.

## Conformité

- `robots.txt` vérifié pour chaque URL ; s'il est illisible, la source est ignorée (prudence).
- Aucune donnée personnelle : les prompts interdisent les noms de personnes, emails et téléphones.
- PDF limités à 10 Mo, et uniquement les avis (pas les dossiers complets).
