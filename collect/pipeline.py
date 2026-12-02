"""Logique de collecte, indépendante du cloud (utilisée en local ET par la Cloud Function).

Incrémental, comme le capstone :
- les champs de la PAGE DE LISTE (statut, attributaire, montant attribué…) sont relus à chaque run :
  ce sont eux qui changent et que le snapshot SCD2 doit voir bouger ;
- les champs du PDF (estimation, caution, procédure, secteur…) ne sont extraits qu'une fois :
  si l'AO est déjà connu avec la même URL de PDF, on les réutilise -> 0 appel Gemini, 0 téléchargement.
"""
from __future__ import annotations

import csv
import glob
import hashlib
import json
import logging
import os
from datetime import datetime, timezone

from scraper import RobotsDisallowed, crawl_source

log = logging.getLogger(__name__)

LIST_FIELDS = ["reference", "objet", "statut", "date_publication", "date_limite",
               "estimation_mad", "attributaire", "montant_attribue_mad", "pdf_url"]
PDF_FIELDS = ["type_procedure", "secteur", "estimation_mad", "caution_mad", "ville",
              "date_publication", "date_limite", "objet", "reference"]


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def tender_key(acheteur: str, row: dict) -> str:
    """Identifiant stable : acheteur + référence (sinon URL du PDF, sinon objet)."""
    ident = row.get("reference") or row.get("pdf_url") or row.get("objet") or ""
    normalized = " ".join(str(ident).lower().split())
    return sha256_hex(f"{acheteur.lower()}|{normalized}")[:32]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _first(*values):
    for v in values:
        if v not in (None, ""):
            return v
    return None


def build_row(list_row: dict, pdf_info: dict, src: dict, *, content_hash: str, status: str,
              scraped_at: str, now: str) -> dict:
    """Fusionne ligne de liste (prioritaire, plus fraîche) et infos du PDF."""
    return {
        "tender_key": tender_key(src["acheteur"], list_row),
        "reference": _first(list_row.get("reference"), pdf_info.get("reference")),
        "acheteur": src["acheteur"],
        "type_acheteur": src.get("type_acheteur"),
        "objet": _first(list_row.get("objet"), pdf_info.get("objet")),
        "type_procedure": pdf_info.get("type_procedure"),
        "secteur": pdf_info.get("secteur"),
        "statut": list_row.get("statut") or "inconnu",
        "date_publication": _first(list_row.get("date_publication"), pdf_info.get("date_publication")),
        "date_limite": _first(list_row.get("date_limite"), pdf_info.get("date_limite")),
        "estimation_mad": _first(list_row.get("estimation_mad"), pdf_info.get("estimation_mad")),
        "caution_mad": pdf_info.get("caution_mad"),
        "attributaire": list_row.get("attributaire"),
        "montant_attribue_mad": list_row.get("montant_attribue_mad"),
        "ville": _first(pdf_info.get("ville"), src.get("ville")),
        "pdf_url": list_row.get("pdf_url"),
        "source_url": list_row["source_url"],
        "content_hash": content_hash,
        "extraction_status": status,
        "scraped_at": scraped_at,
        "last_seen_at": now,
    }


def collect(sources: list[dict], fetcher, llm, known: dict[str, dict] | None = None,
            max_pages: int | None = None, now: str | None = None) -> tuple[list[dict], dict]:
    """Collecte toutes les sources. Renvoie (lignes, statistiques)."""
    known = known or {}
    now = now or utc_now_iso()
    stats = {"rows": 0, "pdf_extracted": 0, "reused": 0, "errors": 0, "skipped_sources": []}
    out: dict[str, dict] = {}

    for src in sources:
        try:
            list_rows = crawl_source(src, fetcher, llm, max_pages=max_pages)
        except RobotsDisallowed as exc:
            log.warning("Source ignorée (robots.txt) : %s", exc)
            stats["skipped_sources"].append(src["acheteur"])
            continue

        for lr in list_rows:
            key = tender_key(src["acheteur"], lr)
            if key in out:
                continue
            prev = known.get(key)
            pdf_url = lr.get("pdf_url")

            if prev and prev.get("pdf_url") == pdf_url and prev.get("extraction_status") in ("ok", "reused", "no_pdf"):
                pdf_info = {f: prev.get(f) for f in PDF_FIELDS}
                row = build_row(lr, pdf_info, src, content_hash=prev["content_hash"], status="reused",
                                scraped_at=prev["scraped_at"], now=now)
                stats["reused"] += 1
            elif not pdf_url:
                content_hash = sha256_hex(json.dumps({k: lr.get(k) for k in LIST_FIELDS}, sort_keys=True))
                row = build_row(lr, {}, src, content_hash=content_hash, status="no_pdf", scraped_at=now, now=now)
            else:
                try:
                    pdf = fetcher.get_pdf(pdf_url)
                    content_hash = sha256_hex(pdf)
                    pdf_info = llm.extract_tender_pdf(pdf)
                    status = "ok"
                    stats["pdf_extracted"] += 1
                except ValueError as exc:
                    log.warning("PDF ignoré : %s", exc)
                    content_hash, pdf_info = sha256_hex(pdf_url), {}
                    status = "pdf_too_large" if "volumineux" in str(exc) else "pdf_error"
                    stats["errors"] += 1
                except Exception as exc:  # réseau, robots, LLM : on garde la ligne de liste
                    log.warning("Extraction échouée pour %s : %s", pdf_url, exc)
                    content_hash, pdf_info, status = sha256_hex(pdf_url), {}, "llm_error"
                    stats["errors"] += 1
                row = build_row(lr, pdf_info, src, content_hash=content_hash, status=status,
                                scraped_at=now, now=now)
            out[key] = row

    stats["rows"] = len(out)
    return list(out.values()), stats


def merge_with_known(rows: list[dict], known: dict[str, dict], full_run: bool) -> list[dict]:
    """Prépare l'état complet à écrire en WRITE_TRUNCATE.

    Run complet  : seuls les AO vus aujourd'hui restent (un AO disparu = supprimé, le snapshot le saura).
    Run partiel (une source, max_pages) : on garde aussi les AO connus non revus,
    sinon le test sur une seule page effacerait tout le reste de la table.
    """
    if full_run:
        return rows
    seen = {r["tender_key"] for r in rows}
    return rows + [r for k, r in known.items() if k not in seen]


# ---- CSV (local et GCS) ---------------------------------------------------

def write_csv(rows: list[dict], path_or_file, columns: list[str]) -> None:
    close = False
    if isinstance(path_or_file, (str, os.PathLike)):
        os.makedirs(os.path.dirname(os.path.abspath(path_or_file)), exist_ok=True)
        f, close = open(path_or_file, "w", newline="", encoding="utf-8"), True
    else:
        f = path_or_file
    try:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow({c: ("" if r.get(c) is None else r.get(c)) for c in columns})
    finally:
        if close:
            f.close()


def read_csv_known(path: str) -> dict[str, dict]:
    with open(path, newline="", encoding="utf-8") as f:
        return {r["tender_key"]: {k: (v if v != "" else None) for k, v in r.items()}
                for r in csv.DictReader(f)}


def latest_local_csv(out_dir: str) -> str | None:
    files = sorted(glob.glob(os.path.join(out_dir, "tenders_*.csv")))
    return files[-1] if files else None
