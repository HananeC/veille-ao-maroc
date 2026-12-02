"""Point d'entrée de la Cloud Function `collect-tenders` (étape 5).

Déclenchée en HTTP (accès privé, ID token), comme collect-shop-products dans le capstone :
  1. lit l'état actuel de ao_landing.tenders (mémoire de l'incrémental) ;
  2. collecte les sources (crawl poli + Gemini) ;
  3. écrit 1 CSV daté dans GCS (= l'historique, rejouable) ;
  4. charge la table landing en WRITE_TRUNCATE (= l'état courant).

Paramètres de test : ?source=AMMC&max_pages=1
Variables d'environnement posées par Terraform : GCP_PROJECT_ID, GEMINI_API_KEY (depuis Secret Manager),
GEMINI_MODEL (optionnel).
"""
from __future__ import annotations

import io
import logging
import os
from datetime import datetime, timezone

import functions_framework

import config_loader
from llm_extract import GeminiExtractor
from pipeline import collect, merge_with_known, write_csv
from scraper import PoliteFetcher

logging.basicConfig(level=logging.INFO)


def _bq_schema(bigquery):
    return [bigquery.SchemaField(c["name"], c["type"], mode=c.get("mode", "NULLABLE"),
                                 description=c.get("description"))
            for c in config_loader.table_spec()["columns"]]


def _load_known(bq_client, table_id: str) -> dict[str, dict]:
    from google.api_core.exceptions import NotFound
    try:
        rows = bq_client.query(f"SELECT * FROM `{table_id}`").result()
    except NotFound:
        return {}
    known = {}
    for r in rows:
        d = dict(r.items())
        for ts in ("scraped_at", "last_seen_at"):
            if d.get(ts) is not None:
                d[ts] = d[ts].strftime("%Y-%m-%dT%H:%M:%SZ")
        known[d["tender_key"]] = d
    return known


@functions_framework.http
def collect_tenders(request):
    from google.cloud import bigquery, storage

    project = os.environ["GCP_PROJECT_ID"]
    cfg = config_loader.storage()
    bucket_name = f"{project}-{cfg['bucket_suffix']}"
    table_id = f"{project}.{cfg['landing_dataset']}.{cfg['landing_table']}"

    source_filter = request.args.get("source")
    max_pages = request.args.get("max_pages", type=int)
    sources = config_loader.sources()
    if source_filter:
        sources = [s for s in sources if s["acheteur"].lower() == source_filter.lower()]
        if not sources:
            return ({"status": "error", "message": f"source inconnue : {source_filter}"}, 400)

    bq = bigquery.Client(project=project)
    known = _load_known(bq, table_id)
    llm = GeminiExtractor()
    rows, stats = collect(sources, PoliteFetcher(), llm, known=known, max_pages=max_pages)
    final_rows = merge_with_known(rows, known, full_run=(source_filter is None and max_pages is None))

    columns = config_loader.column_names()
    buf = io.StringIO()
    write_csv(final_rows, buf, columns)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    blob_name = f"{cfg['csv_prefix']}{stamp}.csv"
    storage.Client(project=project).bucket(bucket_name).blob(blob_name).upload_from_string(
        buf.getvalue(), content_type="text/csv")

    job_config = bigquery.LoadJobConfig(
        source_format=bigquery.SourceFormat.CSV,
        skip_leading_rows=1,
        schema=_bq_schema(bigquery),
        write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        allow_quoted_newlines=True,
    )
    bq.load_table_from_uri(f"gs://{bucket_name}/{blob_name}", table_id, job_config=job_config).result()

    return {"status": "ok", "rows_written": len(final_rows), "rows_seen": len(rows),
            "csv": f"gs://{bucket_name}/{blob_name}", "stats": stats, "gemini_calls": llm.calls}
