"""Tout le parsing est fait par Gemini, en sortie structurée (response_schema, temperature=0).

Deux appels :
- find_tender_rows   : une page de liste -> les lignes d'AO + l'URL de la page suivante ;
- extract_tender_pdf : le PDF d'un avis   -> les détails (montants, dates, procédure, secteur).

Règle n°1 des prompts : n'inventer AUCUNE valeur. Absente du document = null.
Règle n°2 : aucune donnée personnelle (noms de personnes, emails, téléphones).
"""
from __future__ import annotations

import json
import logging
import os
import time

log = logging.getLogger(__name__)

# Fixez le modèle avec la variable d'environnement GEMINI_MODEL (le même que dans le capstone).
DEFAULT_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")

STATUTS = ["ouvert", "reporte", "attribue", "infructueux", "annule", "inconnu"]

SECTEURS = [
    "informatique_logiciel", "reseaux_telecom", "securite_informatique", "btp_travaux",
    "etudes_conseil", "nettoyage_gardiennage", "fournitures_bureau", "mobilier_amenagement",
    "vehicules_transport", "energie_electricite", "eau_assainissement", "sante_medical",
    "formation", "communication_evenementiel", "maintenance_equipements", "assurance_finance",
    "restauration", "autre",
]

PROCEDURES = ["appel_offres_ouvert", "appel_offres_restreint", "concours", "consultation",
              "marche_negocie", "appel_manifestation_interet", "vente", "autre"]

LIST_PAGE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "rows": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "reference":        {"type": "STRING", "nullable": True},
                    "objet":            {"type": "STRING", "nullable": True},
                    "statut":           {"type": "STRING", "enum": STATUTS},
                    "date_publication": {"type": "STRING", "nullable": True},
                    "date_limite":      {"type": "STRING", "nullable": True},
                    "estimation_mad":   {"type": "STRING", "nullable": True},
                    "attributaire":     {"type": "STRING", "nullable": True},
                    "montant_attribue_mad": {"type": "STRING", "nullable": True},
                    "pdf_url":          {"type": "STRING", "nullable": True},
                },
                "required": ["statut"],
            },
        },
        "next_page_url": {"type": "STRING", "nullable": True},
    },
    "required": ["rows"],
}

TENDER_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "reference":        {"type": "STRING", "nullable": True},
        "objet":            {"type": "STRING", "nullable": True},
        "type_procedure":   {"type": "STRING", "enum": PROCEDURES},
        "secteur":          {"type": "STRING", "enum": SECTEURS},
        "date_publication": {"type": "STRING", "nullable": True},
        "date_limite":      {"type": "STRING", "nullable": True},
        "estimation_mad":   {"type": "STRING", "nullable": True},
        "caution_mad":      {"type": "STRING", "nullable": True},
        "ville":            {"type": "STRING", "nullable": True},
    },
    "required": ["type_procedure", "secteur"],
}

PROMPT_LIST_PAGE = """Tu lis la page « appels d'offres » d'un établissement public marocain (texte nettoyé ci-dessous ;
les liens sont écrits [texte](url) et les lignes de tableau « cellule | cellule »).
URL de la page : {page_url}

Renvoie chaque appel d'offres (AO) listé sur la page, une entrée par AO :
- reference : le numéro de l'AO tel qu'affiché (ex. "AOO-009/2026/DTDOD") ;
- objet : l'objet du marché ;
- statut : normalise le statut affiché : "En cours"/"Ouvert" -> ouvert ; "Adjugé"/"Attribué" -> attribue ;
  "Infructueux" -> infructueux ; "Annulé" -> annule ; avis rectificatif ou report de date -> reporte ;
  aucun statut affiché mais une date limite future ou un AO à remettre -> ouvert ; sinon inconnu ;
- date_publication, date_limite (ou date d'ouverture des plis) : recopiées telles qu'affichées ;
- estimation_mad, attributaire, montant_attribue_mad : recopiés tels qu'affichés, seulement s'ils sont sur la page ;
- pdf_url : l'URL ABSOLUE de l'avis en français si elle existe, recopiée exactement depuis le texte.
next_page_url : l'URL de la page suivante de la liste (pagination), ou null s'il n'y en a pas.

Règles : n'invente RIEN ; une valeur absente de la page = null. Ignore les menus, actualités et liens sans rapport.
Ne renvoie aucun nom de personne, email ni téléphone.

TEXTE DE LA PAGE :
{page_text}"""

PROMPT_PDF = """Tu lis l'avis d'appel d'offres (PDF) d'un établissement public marocain.
Extrais :
- reference, objet : tels qu'écrits ;
- type_procedure : la procédure (appel d'offres ouvert, restreint, concours, consultation, ...) ;
- secteur : le secteur d'activité le plus proche de l'OBJET du marché, dans la liste imposée ;
- date_publication, date_limite (date et heure limite de remise des plis / ouverture des plis) : telles qu'écrites ;
- estimation_mad : l'estimation des coûts du maître d'ouvrage, telle qu'écrite (ex. "1 200 000,00 Dhs TTC") ;
- caution_mad : le montant du cautionnement provisoire, tel qu'écrit ;
- ville : la ville où se déroule l'ouverture des plis ou l'exécution.
Règles : n'invente RIEN ; une valeur absente du document = null. Ne recopie aucun nom de personne, email ni téléphone.
Si le document contient plusieurs lots, garde les informations globales de l'AO (pas lot par lot)."""


class GeminiExtractor:
    def __init__(self, api_key: str | None = None, model: str = DEFAULT_MODEL, max_retries: int = 3):
        from google import genai  # import ici : les tests n'ont pas besoin du SDK
        from google.genai import types

        self._types = types
        self.client = genai.Client(api_key=api_key or os.environ["GEMINI_API_KEY"])
        self.model = model
        self.max_retries = max_retries
        self.calls = {"find_tender_rows": 0, "extract_tender_pdf": 0}

    def _generate(self, contents, schema: dict) -> dict:
        cfg = self._types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=schema,
            temperature=0,
        )
        for attempt in range(self.max_retries + 1):
            try:
                resp = self.client.models.generate_content(model=self.model, contents=contents, config=cfg)
                return json.loads(resp.text)
            except Exception as exc:  # 429 / RESOURCE_EXHAUSTED : on attend et on réessaie
                quota = "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc)
                if not quota or attempt == self.max_retries:
                    raise
                wait = 20 * (attempt + 1)
                log.warning("Quota Gemini atteint, nouvel essai dans %ss", wait)
                time.sleep(wait)
        raise RuntimeError("inatteignable")

    def find_tender_rows(self, page_text: str, page_url: str) -> dict:
        self.calls["find_tender_rows"] += 1
        prompt = PROMPT_LIST_PAGE.format(page_url=page_url, page_text=page_text)
        return self._generate([prompt], LIST_PAGE_SCHEMA)

    def extract_tender_pdf(self, pdf_bytes: bytes) -> dict:
        self.calls["extract_tender_pdf"] += 1
        part = self._types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf")
        return self._generate([part, PROMPT_PDF], TENDER_SCHEMA)
