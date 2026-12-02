"""Lecture des fichiers YAML de collect/config/ (partagés avec Terraform)."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import yaml

CONFIG_DIR = Path(__file__).resolve().parent / "config"


@lru_cache(maxsize=None)
def _load(name: str) -> dict:
    with open(CONFIG_DIR / name, encoding="utf-8") as f:
        return yaml.safe_load(f)


def sources() -> list[dict]:
    return _load("sources.yaml")["sources"]


def storage() -> dict:
    return _load("storage.yaml")


def table_spec() -> dict:
    return _load("tenders_table.yaml")["table"]


def column_names() -> list[str]:
    return [c["name"] for c in table_spec()["columns"]]
