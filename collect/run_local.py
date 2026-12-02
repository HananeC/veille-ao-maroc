"""Test local de la collecte, sans aucun service cloud (équivalent du test 5a du capstone).

Exemples (depuis le dossier collect/) :
    python run_local.py --source AMMC --max-pages 1
    python run_local.py                      # toutes les sources, pagination complète

Le CSV du run précédent (dans data/) sert de mémoire pour l'incrémental :
relancez immédiatement la même commande -> 0 appel extract_tender_pdf.
"""
from __future__ import annotations

import argparse
import logging
import os
from datetime import datetime, timezone

import config_loader
from llm_extract import GeminiExtractor
from pipeline import collect, latest_local_csv, merge_with_known, read_csv_known, write_csv
from scraper import PoliteFetcher


def main() -> None:
    parser = argparse.ArgumentParser(description="Collecte locale des appels d'offres")
    parser.add_argument("--source", help="Nom de l'acheteur (ex. AMMC). Défaut : toutes les sources")
    parser.add_argument("--max-pages", type=int, help="Limite le nombre de pages de liste par source")
    parser.add_argument("--out-dir", default="data", help="Dossier des CSV (ignoré par Git)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not os.environ.get("GEMINI_API_KEY"):
        raise SystemExit("GEMINI_API_KEY absente : ajoutez-la (secret Codespaces ou fichier .env).")

    sources = config_loader.sources()
    if args.source:
        sources = [s for s in sources if s["acheteur"].lower() == args.source.lower()]
        if not sources:
            raise SystemExit(f"Source inconnue : {args.source}")

    prev_csv = latest_local_csv(args.out_dir)
    known = read_csv_known(prev_csv) if prev_csv else {}
    llm = GeminiExtractor()
    rows, stats = collect(sources, PoliteFetcher(), llm, known=known, max_pages=args.max_pages)

    full_run = args.source is None and args.max_pages is None
    final_rows = merge_with_known(rows, known, full_run=full_run)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_path = os.path.join(args.out_dir, f"tenders_{stamp}.csv")
    write_csv(final_rows, out_path, config_loader.column_names())

    print(f"\nCSV écrit : {out_path} ({len(final_rows)} lignes, dont {len(rows)} vues ce run)")
    print(f"Statistiques : {stats}")
    print(f"Appels Gemini : {llm.calls}")


if __name__ == "__main__":
    main()
