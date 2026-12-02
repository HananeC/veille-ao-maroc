"""Crawl poli des pages « appels d'offres ».

Même philosophie que le scraper du capstone :
- uniquement des requêtes HTTP simples, aucun sélecteur CSS propre à un site ;
- c'est le LLM qui lit la page et dit où sont les AO et la page suivante ;
- un verrou GLOBAL espace toutes les requêtes ;
- le robots.txt de chaque site est respecté (et un robots.txt illisible = on s'abstient).
"""
from __future__ import annotations

import logging
import re
import threading
import time
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup, NavigableString

log = logging.getLogger(__name__)

USER_AGENT = "VeilleAO-Capstone/1.0 (projet etudiant Data Maroc; usage educatif)"
REQUEST_DELAY = 2.0          # secondes entre deux requêtes, tous sites et threads confondus
REQUEST_TIMEOUT = 30
MAX_PAGE_CHARS = 60_000      # texte envoyé au LLM pour une page de liste
PDF_MAX_BYTES = 10 * 1024 * 1024


class RobotsDisallowed(Exception):
    """L'URL est interdite par le robots.txt (ou le robots.txt est illisible)."""


class PoliteFetcher:
    def __init__(self, delay: float = REQUEST_DELAY, timeout: int = REQUEST_TIMEOUT,
                 user_agent: str = USER_AGENT, session: requests.Session | None = None):
        self.delay = delay
        self.timeout = timeout
        self.user_agent = user_agent
        self.session = session or requests.Session()
        self.session.headers["User-Agent"] = user_agent
        self._lock = threading.Lock()
        self._last_request = 0.0
        self._robots: dict[str, RobotFileParser | None] = {}
        self.request_count = 0

    # -- politesse -------------------------------------------------------
    def _wait_turn(self) -> None:
        with self._lock:
            wait = self._last_request + self.delay - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()

    def _raw_get(self, url: str, **kwargs) -> requests.Response:
        self._wait_turn()
        self.request_count += 1
        return self.session.get(url, timeout=self.timeout, **kwargs)

    def _robots_for(self, url: str) -> RobotFileParser | None:
        parts = urlparse(url)
        root = f"{parts.scheme}://{parts.netloc}"
        if root not in self._robots:
            rp = RobotFileParser()
            try:
                resp = self._raw_get(root + "/robots.txt")
                if resp.status_code == 404:
                    rp.parse([])                      # pas de robots.txt = tout est permis
                elif resp.ok:
                    rp.parse(resp.text.splitlines())
                else:
                    log.warning("robots.txt illisible pour %s (HTTP %s) : site ignoré",
                                root, resp.status_code)
                    rp = None
            except requests.RequestException as exc:
                log.warning("robots.txt injoignable pour %s (%s) : site ignoré", root, exc)
                rp = None
            self._robots[root] = rp
        return self._robots[root]

    def allowed(self, url: str) -> bool:
        rp = self._robots_for(url)
        return rp is not None and rp.can_fetch(self.user_agent, url)

    # -- API publique ----------------------------------------------------
    def get_text(self, url: str) -> str:
        if not self.allowed(url):
            raise RobotsDisallowed(url)
        resp = self._raw_get(url)
        resp.raise_for_status()
        resp.encoding = resp.encoding or resp.apparent_encoding
        return resp.text

    def get_pdf(self, url: str, max_bytes: int = PDF_MAX_BYTES) -> bytes:
        """Télécharge un PDF en refusant les fichiers trop gros (ValueError)."""
        if not self.allowed(url):
            raise RobotsDisallowed(url)
        resp = self._raw_get(url, stream=True)
        resp.raise_for_status()
        chunks, size = [], 0
        for chunk in resp.iter_content(64 * 1024):
            size += len(chunk)
            if size > max_bytes:
                resp.close()
                raise ValueError(f"PDF trop volumineux (> {max_bytes} octets) : {url}")
            chunks.append(chunk)
        data = b"".join(chunks)
        if not data.startswith(b"%PDF"):
            raise ValueError(f"Le lien ne renvoie pas un PDF : {url}")
        return data


_NOISE_TAGS = ["script", "style", "noscript", "svg", "iframe", "header", "footer", "form", "img"]


def html_to_compact_text(html: str, base_url: str, max_chars: int = MAX_PAGE_CHARS) -> str:
    """Réduit une page HTML à un texte compact et lisible par le LLM.

    - supprime scripts, styles, en-tête et pied de page ;
    - écrit chaque lien sous la forme [texte](url_absolue) pour que le LLM recopie des URL valides ;
    - écrit chaque ligne de tableau sous la forme « cellule | cellule | … ».
    Aucune donnée n'est extraite ici : on ne fait que nettoyer.
    """
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(_NOISE_TAGS):
        tag.decompose()

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("javascript:", "mailto:", "tel:", "#")):
            a.replace_with(NavigableString(a.get_text(" ", strip=True)))
            continue
        text = a.get_text(" ", strip=True) or "lien"
        a.replace_with(NavigableString(f"[{text}]({urljoin(base_url, href)})"))

    for table in soup.find_all("table"):
        lines = []
        for tr in table.find_all("tr"):
            cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
            if any(cells):
                lines.append(" | ".join(cells))
        table.replace_with(NavigableString("\n" + "\n".join(lines) + "\n"))

    text = soup.get_text("\n")
    text = re.sub(r"[ \t ]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    return text[:max_chars]


def crawl_source(src: dict, fetcher: PoliteFetcher, llm, max_pages: int | None = None) -> list[dict]:
    """Parcourt les pages de liste d'une source et renvoie les lignes d'AO trouvées.

    L'acheteur et la page source viennent de la configuration, jamais du LLM.
    """
    url = src["start_url"]
    pages = max_pages if max_pages is not None else src.get("max_pages", 1)
    rows, visited = [], set()
    for _ in range(pages):
        if url in visited:
            break
        visited.add(url)
        page_text = html_to_compact_text(fetcher.get_text(url), base_url=url)
        result = llm.find_tender_rows(page_text, page_url=url)
        for row in result.get("rows", []):
            row["acheteur"] = src["acheteur"]
            row["type_acheteur"] = src.get("type_acheteur")
            row["source_url"] = url
            rows.append(row)
        next_url = result.get("next_page_url")
        if not next_url:
            break
        url = urljoin(url, next_url)
    log.info("%s : %d AO trouvés sur %d page(s)", src["acheteur"], len(rows), len(visited))
    return rows
