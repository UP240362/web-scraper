"""Búsqueda web: proveedores y lectura de sus respuestas."""

from __future__ import annotations

import html as html_lib
import os
import re
from urllib.parse import parse_qsl, urljoin, urlparse

from .util import _soup, clean_url


# --------------------------------------------------------------------------- #
# Búsqueda web
# --------------------------------------------------------------------------- #

SEARCH_PROVIDERS = ("auto", "searxng", "brave", "duckduckgo")
MAX_SEARCH_RESULTS = 50
MAX_SEARCH_SCRAPE = 10
BRAVE_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"
DUCKDUCKGO_ENDPOINT = "https://html.duckduckgo.com/html/"
SEARCH_SETUP_HINT = (
    "Configura un buscador con API: SCRAPER_SEARXNG_URL=https://tu-instancia-searxng (sin clave; "
    "la instancia debe tener activado format=json) o BRAVE_API_KEY=tu-clave (API de Brave Search).")


def search_provider(requested: str | None = None, env: dict | None = None) -> str:
    """'auto' elige SearXNG si SCRAPER_SEARXNG_URL está definida, después Brave si hay BRAVE_API_KEY
    y, si no, DuckDuckGo (sin clave, pero puede pedir verificación anti-bots)."""
    env = os.environ if env is None else env
    p = (requested or env.get("SCRAPER_SEARCH_PROVIDER") or "auto").strip().lower()
    if p not in SEARCH_PROVIDERS:
        raise ValueError(f"buscador desconocido {p!r}; usa uno de: {', '.join(SEARCH_PROVIDERS)}")
    if p != "auto":
        return p
    if env.get("SCRAPER_SEARXNG_URL"):
        return "searxng"
    if env.get("BRAVE_API_KEY"):
        return "brave"
    return "duckduckgo"


def _primary_lang(accept_lang: str) -> tuple[str, str]:
    """('es', 'MX') a partir de 'es-MX,es;q=0.9'. La región puede venir vacía."""
    tag = (accept_lang or "").split(",")[0].split(";")[0].strip()
    lang, _, region = tag.partition("-")
    return lang.lower(), region.upper() if len(region) == 2 else ""


def _search_hit(url: str | None, title: str | None, snippet: str | None, **extra) -> dict | None:
    u = clean_url(url or "")
    if not u:
        return None
    hit = {"title": " ".join((title or "").split()), "url": u, "snippet": " ".join((snippet or "").split())}
    hit.update({k: v for k, v in extra.items() if v})
    return hit


def _unwrap_duckduckgo(href: str) -> str:
    """Los enlaces de DuckDuckGo pasan por //duckduckgo.com/l/?uddg=<destino>."""
    full = urljoin("https://duckduckgo.com/", href or "")
    p = urlparse(full)
    if p.hostname and p.hostname.endswith("duckduckgo.com") and p.path.startswith("/l/"):
        target = dict(parse_qsl(p.query)).get("uddg")
        if target:
            return target
    return full


def parse_duckduckgo(html: str) -> tuple[list[dict], bool]:
    """(resultados, bloqueado). Ignora los anuncios."""
    soup = _soup(html)
    hits = []
    for div in soup.select(".result"):
        if "result--ad" in (div.get("class") or []):
            continue
        a = div.select_one("a.result__a")
        if a is None:
            continue
        sn = div.select_one(".result__snippet")
        hit = _search_hit(_unwrap_duckduckgo(a.get("href", "")), a.get_text(" ", strip=True),
                          sn.get_text(" ", strip=True) if sn else "")
        if hit:
            hits.append(hit)
    challenged = not hits and bool(soup.select('form[action*="anomaly"]') or "anomaly-modal" in html)
    return hits, challenged


def parse_brave(data: dict) -> tuple[list[dict], bool]:
    """(resultados, hay_más)."""
    web = (data or {}).get("web") or {}
    hits = [h for h in (
        _search_hit(r.get("url"), r.get("title"), _strip_tags(r.get("description")),
                    published=r.get("page_age") or r.get("age"))
        for r in web.get("results") or []) if h]
    more = bool(((data or {}).get("query") or {}).get("more_results_available"))
    return hits, more


def parse_searxng(data: dict) -> list[dict]:
    return [h for h in (
        _search_hit(r.get("url"), r.get("title"), r.get("content"),
                    published=r.get("publishedDate"), engine=r.get("engine"))
        for r in (data or {}).get("results") or []) if h]


def _strip_tags(text: str | None) -> str:
    """Brave marca las coincidencias con <strong>; se quitan las etiquetas y entidades."""
    return html_lib.unescape(re.sub(r"<[^>]+>", "", text or ""))
