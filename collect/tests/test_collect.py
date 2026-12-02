"""Tests sans réseau ni Gemini : faux fetcher et faux LLM."""
import io
from pathlib import Path

import pytest

import config_loader
from pipeline import collect, merge_with_known, read_csv_known, tender_key, write_csv
from scraper import PoliteFetcher, RobotsDisallowed, html_to_compact_text

FIXTURE = (Path(__file__).parent / "fixtures" / "liste_ao.html").read_text(encoding="utf-8")
PAGE_URL = "https://www.exemple.ma/fr/appel-d-offres"
SRC = {"acheteur": "Exemple", "type_acheteur": "etablissement_public", "ville": "Rabat",
       "start_url": PAGE_URL, "max_pages": 3}


# ---------------------------------------------------------------- nettoyage HTML
def test_compact_text_keeps_table_rows_and_absolute_links():
    text = html_to_compact_text(FIXTURE, base_url=PAGE_URL)
    assert "AOO-009/2026/DTDOD | 26/11/2026 | En cours" in text
    assert "[AVIS FR (1.5 Mo)](https://www.exemple.ma/sites/default/files/avis_009.pdf)" in text
    assert "[Suivant](https://www.exemple.ma/fr/appel-d-offres?page=1)" in text


def test_compact_text_drops_noise():
    text = html_to_compact_text(FIXTURE, base_url=PAGE_URL)
    for noise in ("tracking", "color:red", "Mentions légales", "Contact", "javascript:"):
        assert noise not in text


# ---------------------------------------------------------------- robots.txt
class FakeResponse:
    def __init__(self, status=200, text="", content=b""):
        self.status_code, self.text, self._content = status, text, content
        self.ok = 200 <= status < 300
        self.encoding = "utf-8"

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(self.status_code)

    def iter_content(self, size):
        yield self._content

    def close(self):
        pass


class FakeSession:
    def __init__(self, routes):
        self.routes, self.headers, self.calls = routes, {}, []

    def get(self, url, timeout=None, stream=False):
        self.calls.append(url)
        return self.routes.get(url, FakeResponse(404))


def test_robots_disallow_is_respected():
    session = FakeSession({"https://site.ma/robots.txt": FakeResponse(text="User-agent: *\nDisallow: /prive/")})
    f = PoliteFetcher(delay=0, session=session)
    assert f.allowed("https://site.ma/public/ao")
    with pytest.raises(RobotsDisallowed):
        f.get_text("https://site.ma/prive/ao")


def test_unreadable_robots_means_skip():
    session = FakeSession({"https://site.ma/robots.txt": FakeResponse(status=500)})
    assert not PoliteFetcher(delay=0, session=session).allowed("https://site.ma/ao")


def test_pdf_size_limit_and_magic_bytes():
    session = FakeSession({
        "https://site.ma/robots.txt": FakeResponse(404),
        "https://site.ma/gros.pdf": FakeResponse(content=b"%PDF" + b"x" * 100),
        "https://site.ma/page.pdf": FakeResponse(content=b"<html>pas un pdf</html>"),
    })
    f = PoliteFetcher(delay=0, session=session)
    with pytest.raises(ValueError, match="volumineux"):
        f.get_pdf("https://site.ma/gros.pdf", max_bytes=50)
    with pytest.raises(ValueError, match="pas un PDF"):
        f.get_pdf("https://site.ma/page.pdf")


# ---------------------------------------------------------------- pipeline incrémental
class FakeFetcher:
    def __init__(self):
        self.pdf_downloads = 0

    def get_text(self, url):
        return FIXTURE

    def get_pdf(self, url):
        self.pdf_downloads += 1
        return b"%PDF-1.4 contenu de " + url.encode()


class FakeLLM:
    def __init__(self, statut_007="attribue"):
        self.statut_007 = statut_007
        self.calls = {"find_tender_rows": 0, "extract_tender_pdf": 0}

    def find_tender_rows(self, page_text, page_url):
        self.calls["find_tender_rows"] += 1
        return {"rows": [
            {"reference": "AOO-009/2026/DTDOD", "objet": "Solution de sauvegarde informatique",
             "statut": "ouvert", "date_limite": "26/11/2026",
             "pdf_url": "https://www.exemple.ma/sites/default/files/avis_009.pdf"},
            {"reference": "AOO-007/2026/DTDOD", "objet": "Nettoyage des locaux", "statut": self.statut_007,
             "attributaire": "Société Exemple SARL", "montant_attribue_mad": "1 356 300,00",
             "pdf_url": "https://www.exemple.ma/files/avis_007.pdf"},
        ], "next_page_url": None}

    def extract_tender_pdf(self, pdf):
        self.calls["extract_tender_pdf"] += 1
        return {"type_procedure": "appel_offres_ouvert", "secteur": "informatique_logiciel",
                "estimation_mad": "1 200 000,00 Dhs TTC", "caution_mad": "24 000,00 Dhs", "ville": None}


def test_first_run_extracts_every_pdf():
    llm, fetcher = FakeLLM(), FakeFetcher()
    rows, stats = collect([SRC], fetcher, llm, now="2026-12-01T08:00:00Z")
    assert len(rows) == 2
    assert llm.calls["extract_tender_pdf"] == 2 and stats["pdf_extracted"] == 2
    r = rows[0]
    assert r["acheteur"] == "Exemple"                 # vient de la config, pas du LLM
    assert r["ville"] == "Rabat"                      # repli sur la config quand le PDF n'en donne pas
    assert r["caution_mad"] == "24 000,00 Dhs"
    assert set(config_loader.column_names()) <= set(r)


def test_rerun_reuses_pdf_fields_but_refreshes_list_fields():
    first, _ = collect([SRC], FakeFetcher(), FakeLLM(statut_007="ouvert"), now="2026-12-01T08:00:00Z")
    known = {r["tender_key"]: r for r in first}

    llm, fetcher = FakeLLM(statut_007="attribue"), FakeFetcher()
    rows, stats = collect([SRC], fetcher, llm, known=known, now="2026-12-02T08:00:00Z")

    assert llm.calls["extract_tender_pdf"] == 0 and fetcher.pdf_downloads == 0
    assert stats["reused"] == 2
    r007 = next(r for r in rows if r["reference"] == "AOO-007/2026/DTDOD")
    assert r007["statut"] == "attribue"               # le changement que le SCD2 doit voir
    assert r007["caution_mad"] == "24 000,00 Dhs"     # réutilisé sans rappeler Gemini
    assert r007["scraped_at"] == "2026-12-01T08:00:00Z"
    assert r007["last_seen_at"] == "2026-12-02T08:00:00Z"


def test_tender_key_is_stable_and_normalized():
    a = tender_key("AMMC", {"reference": "AOO-009/2026/DTDOD"})
    b = tender_key("ammc", {"reference": "  aoo-009/2026/dtdod "})
    assert a == b and len(a) == 32
    assert a != tender_key("Bank Al-Maghrib", {"reference": "AOO-009/2026/DTDOD"})


def test_partial_run_keeps_unseen_known_rows():
    known = {"ancien": {"tender_key": "ancien", "acheteur": "Autre"}}
    rows = [{"tender_key": "nouveau"}]
    assert {r["tender_key"] for r in merge_with_known(rows, known, full_run=False)} == {"ancien", "nouveau"}
    assert {r["tender_key"] for r in merge_with_known(rows, known, full_run=True)} == {"nouveau"}


def test_csv_roundtrip(tmp_path):
    rows, _ = collect([SRC], FakeFetcher(), FakeLLM(), now="2026-12-01T08:00:00Z")
    path = tmp_path / "tenders_20261201T080000Z.csv"
    write_csv(rows, str(path), config_loader.column_names())
    back = read_csv_known(str(path))
    assert set(back) == {r["tender_key"] for r in rows}
    header = path.read_text(encoding="utf-8").splitlines()[0].split(",")
    assert header == config_loader.column_names()


def test_config_files_are_consistent():
    names = config_loader.column_names()
    assert len(names) == len(set(names))
    assert config_loader.table_spec()["partition_field"] in names
    for s in config_loader.sources():
        assert s["start_url"].startswith("https://") and s["acheteur"]
