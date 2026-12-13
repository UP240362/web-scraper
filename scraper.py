"""
Motor del web-scraper: web y PDFs a Markdown para LLMs.

Tubería: Adquisición híbrida (HTTP rápido -> Playwright si hace falta JS)
         -> Limpieza (trafilatura / BeautifulSoup)
         -> Formato (Markdown listo para un LLM, paginado).

Modos:
  - scrape: una URL a Markdown + metadatos + enlaces (HTML, PDF, JSON o texto).
  - map:    lista URLs de un sitio (robots.txt, sitemap.xml, enlaces de la portada).
  - crawl:  recorrido BFS con profundidad, límite, filtros, concurrencia y tiempo máximo.
  - search: búsqueda web (SearXNG, Brave Search API o DuckDuckGo) y lectura opcional de resultados.
  - places: negocios y lugares cerca de un sitio (OpenStreetMap o Google Places API), con
            correos publicados en su web (opcional) y exportación a CSV/JSONL.

scrape también lee archivos locales: PDF, HTML, CSV/TSV, JSON, Markdown, texto y XML.

Compatible con Windows, macOS y Linux. Requiere Python 3.10+.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import Counter
import email.utils
import hashlib
import html as html_lib
import importlib.util
import ipaddress
import json
import math
import os
import re
import ssl
import sys
import time
import unicodedata
import zlib
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, quote, unquote, urlencode, urljoin, urlparse, urlunparse

import httpx
import trafilatura
from bs4 import BeautifulSoup
from markdownify import markdownify as md
from protego import Protego

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
DEFAULT_ACCEPT_LANGUAGE = "es-MX,es;q=0.9,en;q=0.8"
DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf;q=0.8,*/*;q=0.7",
    "Accept-Language": DEFAULT_ACCEPT_LANGUAGE,
}
DEFAULT_MAX_TOKENS = 4000     # ventana de scrape por defecto (≈ 10 000-14 000 caracteres en español)
MAX_CONCURRENCY = 10          # tope de descargas simultáneas en crawl, por cortesía con el sitio
MAX_ACTIONS = 20              # acciones de página por llamada
MAX_ACTION_WAIT_MS = 10_000   # tope de una acción {"wait": ms}
MAX_TYPE_CHARS = 2_000        # tope del texto de una acción {"type": ...}
SCROLL_BOTTOM_ROUNDS = 10     # vueltas de {"scroll": "bottom"} (scroll infinito)

# Acción -> claves adicionales que admite
ACTION_KINDS: dict[str, tuple[str, ...]] = {
    "click": (), "type": ("text",), "press": ("selector",), "scroll": (), "wait": (), "wait_for": (),
}


def parse_actions(value) -> list[dict]:
    """Valida y normaliza las acciones de página (JSON en texto, un dict o una lista de dicts).

    Acciones: {"click": sel}, {"type": sel, "text": "..."}, {"press": "Enter", "selector": sel?},
    {"scroll": "bottom" | píxeles}, {"wait": ms}, {"wait_for": sel}. Lanza ValueError si algo no cuadra."""
    if value is None or value == "" or value == []:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as e:
            raise ValueError(f"Las acciones no son JSON válido: {e}") from None
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        raise ValueError("Las acciones deben ser una lista JSON de objetos, p. ej. [{\"click\": \"#mas\"}].")
    if len(value) > MAX_ACTIONS:
        raise ValueError(f"Demasiadas acciones ({len(value)}); el máximo es {MAX_ACTIONS}.")

    def selector(i, v, what="selector"):
        if not isinstance(v, str) or not v.strip() or len(v) > 500:
            raise ValueError(f"Acción {i}: el {what} debe ser un texto no vacío (máx. 500 caracteres).")
        return v.strip()

    out = []
    for i, a in enumerate(value, 1):
        if not isinstance(a, dict):
            raise ValueError(f"Acción {i}: debe ser un objeto JSON, p. ej. {{\"click\": \"#mas\"}}.")
        kinds = [k for k in ACTION_KINDS if k in a]
        if len(kinds) != 1:
            raise ValueError(f"Acción {i}: usa exactamente una de {', '.join(ACTION_KINDS)}.")
        kind = kinds[0]
        extra = set(a) - {kind, *ACTION_KINDS[kind]}
        if extra:
            raise ValueError(f"Acción {i}: clave no admitida para {kind!r}: {', '.join(sorted(extra))}.")
        v = a[kind]
        if kind in ("click", "wait_for"):
            out.append({kind: selector(i, v)})
        elif kind == "type":
            text = a.get("text")
            if not isinstance(text, str) or len(text) > MAX_TYPE_CHARS:
                raise ValueError(f"Acción {i}: 'type' necesita \"text\" (texto de hasta {MAX_TYPE_CHARS} caracteres).")
            out.append({"type": selector(i, v), "text": text})
        elif kind == "press":
            if not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9+]{1,40}", v):
                raise ValueError(f"Acción {i}: 'press' espera una tecla como \"Enter\" o \"Control+a\".")
            act = {"press": v}
            if "selector" in a:
                act["selector"] = selector(i, a["selector"])
            out.append(act)
        elif kind == "scroll":
            if v == "bottom":
                out.append({"scroll": "bottom"})
            elif isinstance(v, int) and not isinstance(v, bool) and -100_000 <= v <= 100_000 and v:
                out.append({"scroll": v})
            else:
                raise ValueError(f"Acción {i}: 'scroll' espera \"bottom\" o un número de píxeles (±100000).")
        else:  # wait
            if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= MAX_ACTION_WAIT_MS:
                raise ValueError(f"Acción {i}: 'wait' espera milisegundos entre 0 y {MAX_ACTION_WAIT_MS}.")
            out.append({"wait": v})
    return out


def describe_action(a: dict) -> str:
    """Texto corto de una acción para los avisos (sin el texto tecleado, que puede ser largo)."""
    kind = next(k for k in ACTION_KINDS if k in a)
    if kind == "type":
        return f"type {a['type']!r}"
    if kind == "press" and a.get("selector"):
        return f"press {a['press']!r} en {a['selector']!r}"
    return f"{kind} {a[kind]!r}"


def actions_budget_s(actions: list[dict], step_ms: int) -> float:
    """Segundos que pueden llegar a tardar las acciones (para el plazo total del navegador)."""
    total = 0.0
    for a in actions:
        if "wait" in a:
            total += a["wait"] / 1000
        elif a.get("scroll") == "bottom":
            total += SCROLL_BOTTOM_ROUNDS * 1.0
        elif "scroll" in a:
            total += 0.5
        else:   # click / type / press / wait_for: hasta un paso completo más la espera a que se asiente
            total += step_ms / 1000 + 5
    return total

# Etiqueta de idioma: '*' o 2-3 letras más subetiquetas (en, en-US, es-419, zh-Hant-TW).
# Solo espacios y tabuladores entre elementos: nunca saltos de línea dentro de un encabezado.
_TAG = r"(\*|[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8})*)"
_LANG_TAG = re.compile(rf"{_TAG}")
_ACCEPT_LANGUAGE = re.compile(rf"{_TAG}(;[ \t]*q=[0-9.]+)?([ \t]*,[ \t]*{_TAG}(;[ \t]*q=[0-9.]+)?)*")
_LOCALE = re.compile(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*")


def accept_language(lang: str | None = None) -> str:
    """Valor de Accept-Language: `lang` > SCRAPER_ACCEPT_LANGUAGE > español de México.

    Acepta una etiqueta simple (`en`, `en-US`, `pt-BR`), que se amplía con su idioma base
    (`en-US,en;q=0.9`), o un encabezado completo (`fr-FR,fr;q=0.9,en;q=0.5`)."""
    value = (lang if lang is not None else os.environ.get("SCRAPER_ACCEPT_LANGUAGE", "")).strip()
    if not value:
        return DEFAULT_ACCEPT_LANGUAGE
    if _LANG_TAG.fullmatch(value):
        base = value.split("-", 1)[0]
        return f"{value},{base};q=0.9" if base != value else value
    if _ACCEPT_LANGUAGE.fullmatch(value):
        return value
    raise ValueError(f"Idioma no válido: {value!r}. Usa una etiqueta como 'en', 'en-US' o 'pt-BR', "
                     "o un Accept-Language completo como 'fr-FR,fr;q=0.9'.")


def browser_locale(accept_lang: str) -> str:
    """Locale para el navegador a partir del primer idioma del encabezado (`en-US,en;q=0.9` -> en-US)."""
    first = accept_lang.split(",", 1)[0].split(";", 1)[0].strip()
    # Chromium rechaza locales no válidos y el navegador dejaría de funcionar por completo
    return first if _LOCALE.fullmatch(first) else "en-US"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


MAX_BYTES = _env_int("SCRAPER_MAX_BYTES", 25 * 1024 * 1024)   # tope de descarga por respuesta
PDF_MAX_PAGES = _env_int("SCRAPER_PDF_MAX_PAGES", 300)         # páginas de PDF a convertir
MAX_RETRIES = 2                                                # reintentos ante 5xx/429/cortes
MAX_RETRY_AFTER = 10.0                                         # segundos máximos de espera por 429
TRANSIENT_STATUS = {429, 500, 502, 503, 504}

# Nombre con el que se buscan reglas en robots.txt. No coincide con ningún bot conocido, así que
# en la práctica aplican los grupos `User-agent: *`.
ROBOTS_AGENT = "web-scraper-skill"
MAX_CRAWL_DELAY = 30.0                                         # tope a Crawl-delay de robots.txt

# lxml es mucho más rápido que html.parser; viene con trafilatura, pero por si acaso.
HTML_PARSER = "lxml" if importlib.util.find_spec("lxml") else "html.parser"

MIN_TEXT_CHARS = 200          # menos texto visible que esto => probablemente SPA
SPA_MARKERS = (
    re.compile(r'<div[^>]+id=["\'](root|app|__next|__nuxt|svelte)["\'][^>]*>\s*</div>', re.I),
    re.compile(r"__NEXT_DATA__|__NUXT__|window\.__INITIAL_STATE__", re.I),
    re.compile(r"(enable|habilita|activa)\s+javascript", re.I),
)
# Señales fuertes: la página ES un desafío anti-bots.
STRONG_BLOCK_MARKERS = re.compile(
    r"<title>\s*(Client Challenge|Just a moment\.*|Attention Required|Access denied|Acceso denegado|"
    r"Are you a robot\??|Verify you are human|Robot Check|Pardon Our Interruption)[^<]*</title>|"
    r"cf-challenge|cf-chl-|cf_chl_opt",
    re.I,
)
# Señales débiles: aparecen también en páginas normales (script de Cloudflare, formularios con captcha).
WEAK_BLOCK_MARKERS = re.compile(
    r"challenge-platform|g-recaptcha|h-captcha|px-captcha|_Incapsula_Resource|perimeterx|datadome",
    re.I,
)
TRACKING_PARAMS = re.compile(r"^(utm_\w+|fbclid|gclid|mc_cid|mc_eid|ref_src|_hsenc|_hsmi|yclid)$", re.I)
SKIP_EXTENSIONS = re.compile(
    r"\.(jpg|jpeg|png|gif|webp|svg|ico|bmp|mp4|mp3|wav|avi|mov|zip|rar|7z|gz|tar|exe|dmg|msi|"
    r"css|js|woff2?|ttf|eot|xml|json|rss|atom)$",
    re.I,
)

CACHE_DIR = Path(os.environ.get("SCRAPER_CACHE_DIR", Path.home() / ".cache" / "web-scraper"))


# --------------------------------------------------------------------------- #
# Utilidades de URL
# --------------------------------------------------------------------------- #

def _bare_host(netloc: str) -> str:
    host = netloc.lower().split("@")[-1].split(":")[0]
    return host[4:] if host.startswith("www.") else host


def _is_router_fragment(fragment: str) -> bool:
    """Fragmentos tipo `#/precios` o `#!/precios` identifican vistas distintas en SPAs."""
    return fragment.startswith(("/", "!"))


def clean_url(url: str, base: str | None = None) -> str | None:
    """URL absoluta lista para pedirse: sin parámetros de rastreo ni fragmentos de ancla,
    host en minúsculas y sin puerto por defecto. Conserva la ruta, el orden de la query y los
    `;params` tal como vienen. Devuelve None si no es http(s)."""
    url = (url or "").strip()
    if not url or url.lower().startswith(("mailto:", "javascript:", "tel:", "data:")):
        return None
    if url.startswith("#") and not _is_router_fragment(url[1:]):
        return None
    if base:
        url = urljoin(base, url)
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.netloc:
        return None
    netloc = p.netloc.lower()
    if netloc.endswith(":80") and p.scheme == "http":
        netloc = netloc[:-3]
    if netloc.endswith(":443") and p.scheme == "https":
        netloc = netloc[:-4]
    query = "&".join(part for part in p.query.split("&")
                     if part and not TRACKING_PARAMS.match(unquote(part.split("=", 1)[0])))
    fragment = p.fragment if _is_router_fragment(p.fragment) else ""
    return urlunparse((p.scheme, netloc, p.path or "/", p.params, query, fragment))


def normalize_url(url: str, base: str | None = None) -> str | None:
    """Forma canónica para comparar URLs: como clean_url pero con la query ordenada y sin
    barra final. Úsala para deduplicar, no para pedir la página."""
    cleaned = clean_url(url, base)
    if not cleaned:
        return None
    p = urlparse(cleaned)
    query = urlencode(sorted(parse_qsl(p.query, keep_blank_values=True)))
    path = p.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    return urlunparse((p.scheme, p.netloc, path, p.params, query, p.fragment))


def dedupe_key(url: str) -> str:
    """Clave para no visitar dos veces la misma página (ignora http/https, www. y barra final)."""
    p = urlparse(normalize_url(url) or url)
    key = _bare_host(p.netloc) + (p.path or "/")
    if p.params:
        key += ";" + p.params
    if p.query:
        key += "?" + p.query
    if p.fragment:
        key += "#" + p.fragment
    return key


def same_site(url: str, base_url: str, include_subdomains: bool = False) -> bool:
    """Mismo host (ignorando www.). Con include_subdomains también acepta subdominios del host base,
    pero no el dominio padre ni dominios hermanos."""
    a, b = _bare_host(urlparse(url).netloc), _bare_host(urlparse(base_url).netloc)
    return a == b or (include_subdomains and a.endswith("." + b))


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, HTML_PARSER)


def extract_links(html: str, base_url: str) -> tuple[list[str], list[str]]:
    """Devuelve (enlaces_internos, enlaces_externos), absolutos y sin duplicados."""
    return _links_from_soup(_soup(html), base_url)


def _links_from_soup(soup: BeautifulSoup, base_url: str) -> tuple[list[str], list[str]]:
    base_tag = soup.find("base", href=True)
    base = urljoin(base_url, base_tag["href"]) if base_tag else base_url
    internal: dict[str, None] = {}
    external: dict[str, None] = {}
    seen: set[str] = set()
    for a in soup.find_all("a", href=True):
        u = clean_url(a["href"], base)
        if not u:
            continue
        k = dedupe_key(u)
        if k in seen:
            continue
        seen.add(k)
        (internal if same_site(u, base_url) else external)[u] = None
    return list(internal), list(external)


def _fold(text: str) -> str:
    """Minúsculas y sin acentos, para comparar búsquedas."""
    text = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in text if not unicodedata.combining(c))


# --------------------------------------------------------------------------- #
# Caché en disco
# --------------------------------------------------------------------------- #

class DiskCache:
    _pruned_dirs: set[str] = set()   # limpieza de caducados como mucho una vez por proceso

    def __init__(self, ttl_seconds: int, directory: Path = CACHE_DIR):
        self.ttl = ttl_seconds
        self.dir = directory

    def _path(self, key: str) -> Path:
        return self.dir / (hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json")

    def has(self, key: str) -> bool:
        """True si hay una entrada vigente (sin leerla)."""
        if self.ttl <= 0:
            return False
        try:
            return time.time() - self._path(key).stat().st_mtime <= self.ttl
        except OSError:
            return False

    def get(self, key: str) -> dict | None:
        if self.ttl <= 0:
            return None
        p = self._path(key)
        try:
            if time.time() - p.stat().st_mtime > self.ttl:
                return None
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def set(self, key: str, value: dict) -> None:
        if self.ttl <= 0:
            return
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = self._path(key).with_suffix(".tmp")
            tmp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._path(key))
        except OSError:
            pass  # la caché nunca debe romper un scrape
        self.prune()

    def prune(self, max_age: float | None = None) -> int:
        """Borra entradas más viejas que max(ttl, 1 día). Devuelve cuántas borró."""
        if str(self.dir) in DiskCache._pruned_dirs:
            return 0
        DiskCache._pruned_dirs.add(str(self.dir))
        max_age = max_age if max_age is not None else max(self.ttl, 86400)
        removed, now = 0, time.time()
        with contextlib.suppress(OSError):
            for f in self.dir.iterdir():
                if f.suffix in (".json", ".tmp"):
                    with contextlib.suppress(OSError):
                        if now - f.stat().st_mtime > max_age:
                            f.unlink()
                            removed += 1
        return removed


# --------------------------------------------------------------------------- #
# Decodificación y clasificación de respuestas
# --------------------------------------------------------------------------- #

_HEADER_CHARSET = re.compile(r"charset\s*=\s*[\"']?([\w.:-]+)", re.I)
_META_CHARSET = re.compile(rb"<meta[^>]+charset\s*=\s*[\"']?\s*([\w.:-]+)", re.I)


# Páginas sin charset declarado que no son UTF-8: casi siempre una página de códigos de Windows.
# Los detectores genéricos fallan mucho con texto corto en alfabeto latino (llaman cp1250 o cp850
# al español en latin-1, y salen «ni±o» o «nińo»). Por eso se prueba cada página de códigos latina
# y se puntúa qué tan naturales son sus letras acentuadas en cada idioma: estas listas son las
# letras no ASCII de cada idioma ordenadas por frecuencia, medidas en texto real (noticias y
# prosa). En texto no usado para medirlas acertó el 97,5 % de fragmentos de 150 caracteres y el
# 99,7 % de 600 en estos 20 idiomas (el detector genérico solo, el 64 % y el 71 %). Si el
# detector dice que el texto no es latino (cirílico, árabe, CJK...), se usa lo que dice él.
_LEGACY_LATIN = ("cp1252", "cp1250", "cp1254")    # Europa occidental, central y turco
_LATIN_LETTERS = {
    "es": "íóáéñúü", "pt": "ãçéáóúêõôíò", "fr": "éàêèôâîçûùïë", "de": "üäßö",
    "it": "èàùòéìêíçôîï", "nl": "ëéï", "ca": "óéàíèòçúüïáñä", "sv": "åäöé", "da": "åøæ",
    "fi": "äöá", "is": "ðáíóþöúéæý", "et": "äõüö", "pl": "łąężóśńćź", "cs": "íážřěčéšýůú",
    "sk": "áíščéťžúľýóďňô", "hu": "áéöőóüíúű", "ro": "ăîâţş", "hr": "čžšćđ", "sl": "čšžćöé",
    "tr": "ıüşğçöİ",
}
_LATIN_RANK = {lang: {ch: i for i, ch in enumerate(chars)} for lang, chars in _LATIN_LETTERS.items()}
_SHARED_SYMBOLS = frozenset("\u00a0–—“”‘’„«»…•·©®°€™¿¡ºª×")
_LATIN_PRIOR_CP1252 = 0.5       # la más usada en la web: gana los empates


def _latin_plausibility(chars: list[str]) -> float:
    """Puntuación (log-prob aproximada) de los caracteres no ASCII en el idioma que mejor encaja."""
    best = None
    for rank in _LATIN_RANK.values():
        score = 0.0
        for ch in chars:
            key = ch if ch == "İ" else ch.lower()
            if key in rank:
                score += -1.0 - 0.35 * rank[key]
            elif ch in _SHARED_SYMBOLS:
                score += -4.0
            else:
                score += -9.0
        if best is None or score > best:
            best = score
    return best or 0.0


def _guess_legacy_latin(content: bytes) -> str | None:
    """Página de códigos latina cuyas letras acentuadas resultan más naturales en algún idioma."""
    sample = content[:262_144]
    best = None
    for cp in _LEGACY_LATIN:
        try:
            text = sample.decode(cp)
        except UnicodeDecodeError:   # bytes sin asignar en esa página de códigos
            continue
        chars = [ch for ch in text if ord(ch) > 127]
        if not chars:
            return "cp1252"
        score = _latin_plausibility(chars) + (_LATIN_PRIOR_CP1252 if cp == "cp1252" else 0.0)
        if best is None or score > best[1]:
            best = (cp, score)
    return best[0] if best else None


def _mostly_non_latin(text: str) -> bool:
    """True si la mayoría de las letras no ASCII del texto no son latinas."""
    latin = other = 0
    for ch in text[:200_000]:
        if ord(ch) > 127 and ch.isalpha():
            if unicodedata.name(ch, "").startswith("LATIN"):
                latin += 1
            else:
                other += 1
    return other > latin


def decode_body(content: bytes, content_type: str = "") -> str:
    """Decodifica HTML/texto: BOM > charset del header > <meta charset> > UTF-8 > detector genérico
    si el resultado no es latino > página de códigos latina por plausibilidad de las letras."""
    if content.startswith(b"\xef\xbb\xbf"):
        return content[3:].decode("utf-8", errors="replace")
    candidates = []
    m = _HEADER_CHARSET.search(content_type or "")
    if m:
        candidates.append(m.group(1))
    m = _META_CHARSET.search(content[:4096])
    if m:
        candidates.append(m.group(1).decode("ascii", "ignore"))
    for enc in candidates:
        try:
            return content.decode(enc, errors="replace")
        except LookupError:
            continue
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        pass
    detected = None
    try:
        from charset_normalizer import from_bytes

        best = from_bytes(content).best()
        if best is not None:
            detected = str(best)
    except ImportError:
        pass
    # Cirílico, griego, hebreo, árabe, CJK, tailandés...: el detector genérico acierta bien
    if detected is not None and _mostly_non_latin(detected):
        return detected
    # Alfabeto latino: el detector confunde mucho las páginas de códigos; se elige por las letras
    latin = _guess_legacy_latin(content)
    if latin is not None:
        return content.decode(latin, errors="replace")
    return detected if detected is not None else content.decode("cp1252", errors="replace")


def classify(content_type: str, content: bytes) -> str:
    """Devuelve 'pdf', 'html', 'json', 'text' o 'binary'."""
    ct = (content_type or "").lower()
    if "pdf" in ct or content[:5] == b"%PDF-":
        return "pdf"
    if "html" in ct:
        return "html"
    if "json" in ct:
        return "json"
    if ct.startswith("text/") or "xml" in ct:
        return "text"
    if not ct or "octet-stream" in ct:
        head = content[:1024]
        if b"\x00" in head:
            return "binary"
        stripped = head.lstrip().lower()
        if stripped.startswith((b"<!doctype html", b"<html", b"<head", b"<body")):
            return "html"
        if stripped.startswith((b"{", b"[")):
            return "json"
        return "text" if ct == "" else "binary"
    return "binary"


# --------------------------------------------------------------------------- #
# Limpieza y conversión
# --------------------------------------------------------------------------- #

def _strip_noise(soup: BeautifulSoup) -> None:
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "template", "canvas"]):
        tag.decompose()


def _absolutize_links(soup: BeautifulSoup, base_url: str) -> None:
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href and not href.startswith(("#", "mailto:", "javascript:", "tel:", "data:")):
            a["href"] = urljoin(base_url, href)


def _trafilatura_tree(html: str):
    """Árbol lxml que comparten extract_metadata y extract (una sola lectura del HTML)."""
    with contextlib.suppress(Exception):
        from trafilatura.utils import load_html

        return load_html(html)
    return None


def html_to_markdown(html: str, url: str, only_main_content: bool = True) -> str:
    soup = _soup(html)
    _strip_noise(soup)
    return _markdown(html, soup, url, only_main_content)


def _markdown(html, soup: BeautifulSoup, url: str, only_main_content: bool, tree=None) -> str:
    """Contenido principal con trafilatura; si no basta, Markdown del soup (ya sin scripts)."""
    if only_main_content:
        extracted = trafilatura.extract(
            tree if tree is not None else html,
            url=url,
            output_format="markdown",
            include_links=True,
            include_tables=True,
            include_formatting=True,
            include_images=False,
            favor_recall=True,
        )
        if extracted and len(extracted.strip()) >= MIN_TEXT_CHARS:
            return _tidy(_absolutize_md_links(extracted, url))

    # Respaldo: página completa sin scripts/estilos (y sin nav/footer si se pidió solo el principal)
    _absolutize_links(soup, url)
    if only_main_content:
        for tag in soup(["nav", "footer", "header", "aside", "form"]):
            tag.decompose()
        root = soup.find("main") or soup.find("article") or soup.body or soup
    else:
        root = soup.body or soup
    return _tidy(md(str(root), heading_style="ATX", strip=["img"]))


_MD_LINK = re.compile(r"(\]\()([^)\s]+)")


def _absolutize_md_links(text: str, base_url: str) -> str:
    """Convierte `[x](/ruta)` en `[x](https://sitio/ruta)` (trafilatura deja href relativos)."""
    def fix(m: re.Match) -> str:
        href = m.group(2)
        if href.startswith(("http://", "https://", "#", "mailto:", "tel:")):
            return m.group(0)
        return m.group(1) + urljoin(base_url, href)
    return _MD_LINK.sub(fix, text)


def _tidy(text: str) -> str:
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _text_len(soup: BeautifulSoup) -> int:
    """Caracteres de texto visible de un soup al que ya se le quitó el ruido."""
    return len(re.sub(r"\s+", " ", soup.get_text(" ")).strip())


def visible_text_len(html: str) -> int:
    soup = _soup(html)
    _strip_noise(soup)
    return _text_len(soup)


def _spa_from(html: str, text_len: int) -> bool:
    if text_len < MIN_TEXT_CHARS:
        return True
    return text_len < 1000 and any(m.search(html) for m in SPA_MARKERS)


def _blocked_from(html: str, text_len: int | None, status: int | None) -> bool:
    """Las señales fuertes (título de desafío, cf-challenge) bastan con poco texto visible.
    Las débiles (script de Cloudflare, reCAPTCHA en un formulario) solo cuentan si casi no hay
    texto o si el servidor respondió 403/503."""
    strong = STRONG_BLOCK_MARKERS.search(html) is not None
    weak = WEAK_BLOCK_MARKERS.search(html) is not None
    if not (strong or weak):
        return False
    if text_len is None:
        text_len = visible_text_len(html)
    if strong and text_len < 1500:
        return True
    return weak and (text_len < 300 or status in (403, 503))


def looks_like_spa(html: str) -> bool:
    """True si el HTML probablemente necesita JavaScript para mostrar su contenido."""
    return _spa_from(html, visible_text_len(html))


def looks_blocked(html: str, status: int | None = None) -> bool:
    """True si la página es un muro anti-bots/captcha en lugar del contenido real."""
    return _blocked_from(html, None, status)


def page_signals(html: str, status: int | None = None) -> tuple[bool, bool]:
    """(parece_spa, parece_bloqueada) con un solo parseo. Pensada para asyncio.to_thread."""
    soup = _soup(html)
    _strip_noise(soup)
    n = _text_len(soup)
    return _spa_from(html, n), _blocked_from(html, n, status)


def convert_html(html: str, base_url: str, only_main_content: bool = True,
                 status: int | None = None, check_spa: bool = False) -> dict:
    """Todo el procesado de una página HTML con un solo parseo de BeautifulSoup y uno de
    trafilatura: enlaces, metadatos, detección de bloqueo y Markdown. Es CPU puro: se ejecuta
    en un hilo para no frenar las demás descargas del crawl.

    Con check_spa=True, si la página parece una SPA devuelve {"spa": True} sin convertirla
    (el llamador abrirá el navegador)."""
    soup = _soup(html)
    internal, external = _links_from_soup(soup, base_url)
    json_ld = _json_ld(soup)                     # antes de quitar los <script>
    _strip_noise(soup)
    n = _text_len(soup)
    blocked = _blocked_from(html, n, status)
    if check_spa and _spa_from(html, n):
        return {"spa": True, "blocked": blocked}
    if blocked:
        return {"spa": False, "blocked": True}
    tree = _trafilatura_tree(html)
    meta = _metadata_from_soup(soup, html, base_url, tree, json_ld)
    return {
        "spa": False,
        "blocked": False,
        "markdown": _markdown(html, soup, base_url, only_main_content, tree),
        "metadata": meta,
        "links": internal,
        "external_links": external,
    }


def extract_metadata(html: str, url: str) -> dict:
    return _metadata_from_soup(_soup(html), html, url)


def _json_ld(soup: BeautifulSoup) -> list:
    """JSON-LD (productos, artículos, recetas...): muy útil para extracción estructurada."""
    out = []
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            out.append(json.loads(s.string or ""))
        except ValueError:
            continue
    return out[:5]


def _metadata_from_soup(soup: BeautifulSoup, html: str, url: str, tree=None,
                        json_ld: list | None = None) -> dict:
    meta: dict = {}
    try:
        m = trafilatura.extract_metadata(tree if tree is not None else html, default_url=url)
        if m:
            d = m.as_dict()
            for k in ("title", "author", "date", "description", "sitename", "hostname", "categories", "tags"):
                v = d.get(k)
                if v:
                    meta[k] = v
    except Exception:  # noqa: BLE001
        pass

    if not meta.get("title") and soup.title and soup.title.string:
        meta["title"] = soup.title.string.strip()
    html_tag = soup.find("html")
    if html_tag and html_tag.get("lang"):
        meta["language"] = html_tag["lang"]
    for prop, key in (("og:image", "og_image"), ("og:type", "og_type"), ("og:title", "og_title")):
        tag = soup.find("meta", attrs={"property": prop})
        if tag and tag.get("content"):
            meta[key] = urljoin(url, tag["content"]) if key == "og_image" else tag["content"]
    canon = soup.find("link", rel="canonical", href=True)
    if canon:
        meta["canonical"] = urljoin(url, canon["href"])

    if json_ld is None:
        json_ld = _json_ld(soup)
    if json_ld:
        meta["json_ld"] = json_ld
    return meta


def pdf_engine() -> str:
    """'pymupdf4llm' si está instalado (extra opcional [pdf], licencia AGPL-3.0); si no, 'pypdf'."""
    return "pymupdf4llm" if importlib.util.find_spec("pymupdf4llm") else "pypdf"


def pdf_to_markdown(data: bytes, max_pages: int = PDF_MAX_PAGES) -> tuple[str, dict]:
    """PDF a Markdown. Con pymupdf4llm conserva títulos y tablas; con pypdf (dependencia por
    defecto, licencia BSD) devuelve el texto de cada página."""
    if pdf_engine() == "pymupdf4llm":
        return _pdf_pymupdf4llm(data, max_pages)
    return _pdf_pypdf(data, max_pages)


def _pdf_pypdf(data: bytes, max_pages: int) -> tuple[str, dict]:
    import io

    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    total = len(reader.pages)
    n = min(total, max_pages) if max_pages > 0 else total
    parts = []
    for i in range(n):
        try:
            text = reader.pages[i].extract_text() or ""
        except Exception:  # noqa: BLE001 - una página rota no debe perder el resto
            text = ""
        if text.strip():
            parts.append(f"<!-- página {i + 1} -->\n\n{text.strip()}")
    info = reader.metadata or {}
    meta = {"title": str(info.get("/Title") or ""), "author": str(info.get("/Author") or ""), "pages": total}
    meta = {k: v for k, v in meta.items() if v}
    if n < total:
        meta["pages_converted"] = n
    meta["pdf_engine"] = "pypdf"
    return _tidy("\n\n".join(parts)), meta


def _pdf_pymupdf4llm(data: bytes, max_pages: int) -> tuple[str, dict]:
    # pymupdf4llm imprime avisos por stdout al importarse y al convertir: los desviamos a
    # stderr para no romper el JSON.
    with contextlib.redirect_stdout(sys.stderr):
        import pymupdf
        import pymupdf4llm

    doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        total = doc.page_count
        pages = list(range(min(total, max_pages))) if max_pages > 0 else None
        with contextlib.redirect_stdout(sys.stderr):
            text = pymupdf4llm.to_markdown(doc, pages=pages, show_progress=False)
        info = {k: v for k, v in (doc.metadata or {}).items() if v}
        meta = {"title": info.get("title", ""), "author": info.get("author", ""), "pages": total}
        meta = {k: v for k, v in meta.items() if v}
        if pages is not None and len(pages) < total:
            meta["pages_converted"] = len(pages)
        meta["pdf_engine"] = "pymupdf4llm"
        return _tidy(text), meta
    finally:
        doc.close()


# --------------------------------------------------------------------------- #
# Fechas de sitemap (<lastmod>, formato W3C Datetime)
# --------------------------------------------------------------------------- #

_W3C_DATE = re.compile(
    r"(\d{4})(?:-(\d{2})(?:-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:[.,]\d+)?)?"
    r"\s*(Z|[+-]\d{2}:?\d{2})?)?)?)?")
_RELATIVE = re.compile(r"(\d{1,4})\s*([dwmy])", re.I)
_RELATIVE_DAYS = {"d": 1, "w": 7, "m": 30, "y": 365}


def parse_w3c_date(value: str | None) -> datetime | None:
    """<lastmod> -> datetime en UTC. Admite YYYY, YYYY-MM, YYYY-MM-DD y fecha con hora y zona.
    Sin zona horaria se asume UTC. Devuelve None si no es una fecha reconocible."""
    m = _W3C_DATE.fullmatch((value or "").strip())
    if not m:
        return None
    y, mo, d, hh, mi, ss, tz = m.groups()
    try:
        dt = datetime(int(y), int(mo or 1), int(d or 1), int(hh or 0), int(mi or 0), int(ss or 0),
                      tzinfo=timezone.utc)
        if tz and tz != "Z":
            sign = 1 if tz[0] == "+" else -1
            digits = tz[1:].replace(":", "")
            dt -= sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
    except (ValueError, OverflowError):   # p. ej. 0001-01-01T00:00+01:00 (DateTime.MinValue de .NET)
        return None
    return dt


def format_w3c_date(dt: datetime) -> str:
    """Fecha corta si no hay hora; si la hay, ISO en UTC (2024-05-01T10:30:00Z)."""
    if (dt.hour, dt.minute, dt.second) == (0, 0, 0):
        return dt.strftime("%Y-%m-%d")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_since(value: str, now: datetime | None = None) -> datetime:
    """Fecha de corte para map --since: '2024-05-01', '2024-05-01T10:00Z' o relativa
    ('7d', '2w', '3m', '1y': días, semanas, meses de 30 días, años de 365 días)."""
    text = (value or "").strip()
    m = _RELATIVE.fullmatch(text)
    if m:
        now = now or datetime.now(timezone.utc)
        try:
            cutoff = now - timedelta(days=int(m.group(1)) * _RELATIVE_DAYS[m.group(2).lower()])
        except OverflowError:
            raise ValueError(f"Fecha relativa fuera de rango: {value!r}.") from None
        # Días completos: un <lastmod> sin hora del día de corte (00:00) debe entrar
        return cutoff.replace(hour=0, minute=0, second=0, microsecond=0)
    dt = parse_w3c_date(text)
    if dt is None:
        raise ValueError(f"Fecha no válida: {value!r}. Usa 2024-05-01 o algo relativo como 7d, 2w, 3m o 1y.")
    return dt


_SITEMAP_ENTRY = re.compile(r"<(url|sitemap)\b[^>]*>(.*?)</\1\s*>", re.I | re.S)
_SITEMAP_LOC = re.compile(r"<loc>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</loc>", re.I | re.S)
_SITEMAP_LASTMOD = re.compile(r"<lastmod>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</lastmod>", re.I | re.S)


def parse_sitemap(xml: str) -> tuple[bool, list[tuple[str, datetime | None]]]:
    """(es_índice, [(loc, lastmod)]) de un sitemap o un índice de sitemaps."""
    is_index = re.search(r"<sitemapindex", xml, re.I) is not None
    entries = []
    for _, body in _SITEMAP_ENTRY.findall(xml):
        loc = _SITEMAP_LOC.search(body)
        if loc:
            lastmod = _SITEMAP_LASTMOD.search(body)
            entries.append((html_lib.unescape(loc.group(1).strip()),
                            parse_w3c_date(html_lib.unescape(lastmod.group(1))) if lastmod else None))
    if not entries:   # XML atípico (sin <url>/<sitemap>): al menos las <loc>, sin fechas
        entries = [(html_lib.unescape(loc.strip()), None) for loc in _SITEMAP_LOC.findall(xml)]
    return is_index, entries


# --------------------------------------------------------------------------- #
# Estimación de tokens (sin dependencias)
# --------------------------------------------------------------------------- #
# El tokenizador de Claude no es público, así que se estima por tipo de fragmento. Los pesos se
# ajustaron contra el máximo de dos tokenizadores BPE públicos (cl100k y o200k) en 41 textos
# reales (Markdown de webs en 19 idiomas con 13 escrituras, prosa literaria en 6 idiomas, un PDF,
# JSON y código) y muestras de base64, JWT, hashes y emojis. En fragmentos no usados para
# ajustar quedó entre 0,89 y 1,30 veces la referencia (p1-p99; mediana 1,10): los pesos llevan
# +10 % para que tienda a pasarse. Lo que más se queda corto es la prosa italiana (~0,88).

_HAN = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f"   # kanji, hanzi, kana
_HANGUL = "\uac00-\ud7af\u1100-\u11ff\u3130-\u318f"
_LATIN = "A-Za-z\u00c0-\u024f\u1e00-\u1eff"
_EMOJI = "\U0001F000-\U0001FAFF\u2600-\u27bf\u2b00-\u2bff\ufe0f\u200d\U000E0020-\U000E007F"
_B64 = "A-Za-z0-9+/_\\-"
# Bloques Unicode completos (letras y signos combinados) por familia de escritura:
# (bloques, coste por palabra, coste por carácter)
_SCRIPTS: dict[str, tuple[str, float, float]] = {
    "cyr": ("\u0400-\u052f", 1.74, 0.40),
    "greek": ("\u0370-\u03ff\u1f00-\u1fff", 0.0, 1.09),
    "hebrew": ("\u0590-\u05ff", 0.13, 1.14),
    "arabic": ("\u0600-\u06ff\u0750-\u077f\u08a0-\u08ff\ufb50-\ufdff\ufe70-\ufeff", 2.71, 0.28),
    "indic": ("\u0900-\u0dff", 0.96, 1.01),                            # devanagari ... sinhala
    "sea": ("\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff", 0.33, 0.93),   # tailandés, lao, birmano, jemer
    "armenian": ("\u0530-\u058f", 1.87, 1.83),
    "georgian": ("\u10a0-\u10ff\u1c90-\u1cbf\u2d00-\u2d2f", 0.0, 2.11),
    "ethiopic": ("\u1200-\u139f\u2d80-\u2ddf", 0.27, 2.90),
}
_TOKEN_PIECE = re.compile(
    # base64, JWT, IDs aleatorios: mayúsculas, minúsculas y dígitos mezclados (16+ caracteres)
    rf"(?P<blob>(?<![{_B64}])(?=[{_B64}]*\d)(?=[{_B64}]*[a-z])(?=[{_B64}]*[A-Z])[{_B64}]{{16,}}=*)"
    rf"|(?P<hex>(?<![A-Za-z0-9])(?=[0-9a-fA-F]*\d)(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{{16,}}(?![A-Za-z0-9]))"
    rf"|(?P<emoji>[{_EMOJI}]+)|(?P<han>[{_HAN}])|(?P<hangul>[{_HANGUL}]+)"
    + "".join(f"|(?P<{name}>[{blocks}]+)" for name, (blocks, _, _) in _SCRIPTS.items())
    + rf"|(?P<latin>[{_LATIN}]+)|(?P<other>[^\W\d_]+)|(?P<num>\d+)|(?P<nl>\n+)|(?P<sp>[ \t]{{2,}})"
    rf"|(?P<ws>\s)|(?P<sym>[^\w\s]+)|(?P<rest>.)", re.S)
_TOKEN_MARGIN = 1.10


def _piece_cost(kind: str, piece: str) -> float:
    """Tokens estimados de un fragmento. Crece con la longitud del fragmento (lo usa el corte
    por caracteres de _token_window_end)."""
    if kind == "latin":       # palabra latina: más larga o con acentos, más tokens
        accents = 0 if piece.isascii() else sum(1 for ch in piece if ord(ch) > 127)
        cost = 0.36 + 0.21 * len(piece) + 1.28 * accents
    elif kind == "ws":        # un espacio simple va pegado a la palabra siguiente
        return 0.0
    elif kind in _SCRIPTS:
        _, per_word, per_char = _SCRIPTS[kind]
        cost = per_word + per_char * len(piece)
    elif kind == "han":
        cost = 1.28
    elif kind == "hangul":
        cost = 1.61 * len(piece)
    elif kind == "num":       # los tokenizadores agrupan los dígitos de 3 en 3
        cost = 1.56 * math.ceil(len(piece) / 3)
    elif kind == "sym":       # puntuación y símbolos de Markdown (**, ](, |, ...)
        cost = 0.48 + 0.011 * (len(piece) - 1)
    elif kind == "blob":
        cost = 0.71 * len(piece)
    elif kind == "hex":
        cost = 0.55 * len(piece)
    elif kind == "emoji":     # por bytes: modificadores de tono, ZWJ y banderas suman
        cost = 0.69 * len(piece.encode("utf-8", "surrogatepass"))
    elif kind == "other":     # escrituras poco comunes: estimación prudente
        cost = 1.56 + 3.63 * len(piece)
    elif kind == "nl":
        cost = 1.05
    elif kind == "sp":        # sangrías y celdas vacías de tablas
        cost = 1.54
    else:                     # rest: guion bajo o signo combinado suelto (va pegado a lo vecino)
        cost = 0.0
    return cost * _TOKEN_MARGIN


def estimate_tokens(text: str) -> int:
    """Tokens aproximados de `text` para un LLM (suele pasarse ~10 %; rara vez se queda corto)."""
    # Suma simple en el mismo orden que _token_window_end: ambos dan el mismo número
    total = 0.0
    for m in _TOKEN_PIECE.finditer(text):
        total += _piece_cost(m.lastgroup, m.group())
    return math.ceil(total)


def _token_window_end(text: str, start: int, budget: int) -> int:
    """Mayor posición `end` tal que text[start:end] cabe en `budget` tokens estimados.

    Corta entre fragmentos; solo si el primer fragmento de la ventana ya no cabe entero (una
    «palabra» de miles de letras, una tira base64...) lo parte por caracteres. Siempre avanza
    al menos un carácter."""
    limit = budget - 1e-6     # margen para que la suma no supere el presupuesto por redondeo
    used = 0.0
    for m in _TOKEN_PIECE.finditer(text, start):
        kind, piece = m.lastgroup, m.group()
        cost = _piece_cost(kind, piece)
        if used + cost <= limit:
            used += cost
            continue
        if m.start() > start:            # cortar entre fragmentos, sin partir palabras ni números
            return m.start()
        # El coste de un prefijo crece con su longitud: búsqueda binaria del mayor que cabe
        lo, hi = 0, len(piece) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _piece_cost(kind, piece[:mid]) <= limit:
                lo = mid
            else:
                hi = mid - 1
        return max(m.start() + lo, start + 1)
    return len(text)


def content_hash(text: str) -> str:
    """Huella corta del Markdown completo: si cambia entre llamadas, los offsets ya no cuadran."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def window_end(text: str, offset: int, max_chars: int = 0, max_tokens: int | None = None) -> int:
    """Fin de la ventana que empieza en `offset` (por tokens si max_tokens > 0, por caracteres si
    max_chars > 0, o todo), retrocediendo hasta un salto de párrafo si hay uno en su mitad final."""
    total = len(text)
    if max_tokens and max_tokens > 0:
        end = _token_window_end(text, offset, max_tokens)
    elif max_chars > 0:
        end = min(total, offset + max_chars)
    else:
        end = total
    if end < total:
        cut = text.rfind("\n\n", offset + (end - offset) // 2, end)
        if cut != -1:
            end = cut
    return end


def paginate(text: str, offset: int, max_chars: int = 0, expected_hash: str | None = None,
             max_tokens: int | None = None) -> dict:
    """Corta el texto en una ventana que empieza en `offset` e intenta terminar en un párrafo.

    El tamaño se mide en tokens estimados si se da `max_tokens` (> 0), o en caracteres con
    `max_chars` (> 0); con ambos a 0 devuelve todo. Los offsets siempre son posiciones de
    carácter. Con `expected_hash` (el `content_hash` de una llamada anterior) avisa si el
    contenido cambió entre llamadas: entonces los offsets anteriores ya no apuntan al mismo sitio."""
    total = len(text)
    offset = max(0, min(offset, total))
    end = window_end(text, offset, max_chars, max_tokens)
    return {
        "markdown": text[offset:end],
        "offset": offset,
        "total_chars": total,
        "next_offset": end if end < total else None,
        "truncated": end < total,
        "tokens_estimated": estimate_tokens(text[offset:end]),
        "total_tokens_estimated": estimate_tokens(text),
        "content_hash": content_hash(text),
        **({"content_changed": True} if expected_hash and expected_hash.strip().lower() != content_hash(text)
           else {}),
    }


# --------------------------------------------------------------------------- #
# Archivos locales
# --------------------------------------------------------------------------- #

_URL_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://", re.I)
_LOCAL_PATH_SHAPE = re.compile(r"^(?:[a-z]:[\\/]|\\\\|/(?!/)|\.{1,2}[\\/]|~[\\/]?)", re.I)
_LOCAL_KINDS = {
    ".pdf": "pdf", ".html": "html", ".htm": "html", ".xhtml": "html",
    ".json": "json", ".geojson": "json", ".csv": "csv", ".tsv": "csv",
    ".md": "text", ".markdown": "text", ".txt": "text", ".text": "text", ".rst": "text",
    ".xml": "text", ".rss": "text", ".atom": "text", ".yaml": "text", ".yml": "text",
    ".toml": "text", ".ini": "text", ".log": "text", ".jsonl": "text", ".ndjson": "text",
}
MAX_CSV_CELL = 500   # caracteres por celda en la tabla Markdown


def local_path(target: str) -> Path | None:
    """Ruta del archivo local si `target` es `file://...` o una ruta que existe en el disco; None
    si es una URL web. Con `file://` devuelve la ruta aunque no exista (el error lo da read_local)."""
    target = (target or "").strip()
    if target.lower().startswith("file:"):
        from urllib.request import url2pathname

        p = urlparse(target)
        if p.netloc and p.netloc.lower() != "localhost":
            return Path("//" + p.netloc + url2pathname(unquote(p.path)))   # recurso compartido UNC
        return Path(url2pathname(unquote(p.path)))
    if not target or _URL_SCHEME.match(target):
        return None
    try:
        p = Path(target).expanduser()
        # Lo que existe en el disco, o tiene forma de ruta (C:\..., /..., ./..., ~/...), se trata como
        # archivo aunque no exista, para dar un error claro en lugar de «URL inválida»
        if p.exists() or _LOCAL_PATH_SHAPE.match(target):
            return p
    except (OSError, ValueError):
        pass
    return None


def _csv_to_markdown(text: str, delimiter: str | None) -> tuple[str, dict]:
    import csv
    import io

    sample = text[:20_000]
    if delimiter is None:
        try:
            delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
        except csv.Error:
            delimiter = ","
    rows = [r for r in csv.reader(io.StringIO(text), delimiter=delimiter) if any(c.strip() for c in r)]
    if not rows:
        return "", {"rows": 0, "columns": 0}
    width = max(len(r) for r in rows)

    def cell(c: str) -> str:
        c = " ".join(c.split()).replace("|", "\\|")
        return c if len(c) <= MAX_CSV_CELL else c[:MAX_CSV_CELL] + "…"

    lines = []
    for i, r in enumerate(rows):
        lines.append("| " + " | ".join(cell(c) for c in r + [""] * (width - len(r))) + " |")
        if i == 0:
            lines.append("|" + " --- |" * width)
    return "\n".join(lines), {"rows": len(rows) - 1, "columns": width, "delimiter": delimiter}


def read_local(path: Path, only_main_content: bool = True, max_bytes: int = MAX_BYTES) -> dict:
    """Convierte un archivo del disco (PDF, HTML, CSV/TSV, JSON, Markdown, texto, XML...) al mismo
    formato que scrape. Nunca lanza excepciones."""
    shown = str(path)
    out: dict = {"success": False, "path": shown, "method": "local"}
    try:
        path = path.resolve()
        out["path"] = str(path)
        out["final_url"] = path.as_uri()
        if not path.is_file():
            out["error"] = "El archivo no existe o no es un archivo normal." if not path.exists() \
                else "La ruta es una carpeta, no un archivo."
            return out
        size = path.stat().st_size
        if size > max_bytes:
            out["error"] = f"El archivo pesa {size} bytes; el límite es {max_bytes} (SCRAPER_MAX_BYTES)."
            return out
        data = path.read_bytes()
    except OSError as e:
        out["error"] = f"No se pudo leer el archivo: {e}"
        return out

    import mimetypes

    out["content_type"] = mimetypes.guess_type(path.name)[0] or ""
    ext = path.suffix.lower()
    kind = "pdf" if data[:5] == b"%PDF-" else _LOCAL_KINDS.get(ext) or classify("", data)
    meta: dict = {"title": path.name, "file_size": size}
    try:
        if kind == "pdf":
            markdown, pdf_meta = pdf_to_markdown(data)
            out.update(success=True, markdown=markdown, metadata={**meta, **pdf_meta},
                       links=[], external_links=[])
        elif kind == "binary":
            out["error"] = (f"Tipo de archivo no soportado ({ext or 'sin extensión'}): se aceptan PDF, HTML, "
                            "CSV/TSV, JSON, Markdown, texto y XML. Guarda los .docx/.xlsx como PDF o CSV.")
        elif kind == "html":
            conv = convert_html(decode_body(data), out["final_url"], only_main_content)
            if conv["blocked"]:
                out["error"] = "El archivo es una página guardada de un muro anti-bots/captcha, sin contenido."
            else:
                conv["metadata"] = {**meta, **conv["metadata"]}
                out.update(success=True, **{k: v for k, v in conv.items() if k not in ("spa", "blocked")})
        else:
            text = decode_body(data).replace("\r\n", "\n").replace("\r", "\n")
            if kind == "csv":
                text, table = _csv_to_markdown(text, "\t" if ext == ".tsv" else None)
                meta.update(table)
            elif kind == "json":
                with contextlib.suppress(ValueError):
                    text = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
            out.update(success=True, markdown=text.strip(), metadata=meta, links=[], external_links=[])
    except Exception as e:  # noqa: BLE001 - un archivo corrupto no debe tumbar la llamada
        out["error"] = f"No se pudo convertir el archivo: {type(e).__name__}: {e}"
    return out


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


# --------------------------------------------------------------------------- #
# Lugares y negocios (OpenStreetMap, DENUE del INEGI o Google Places API)
# --------------------------------------------------------------------------- #
# No se raspa Google Maps: sus términos lo prohíben y robots.txt de google.com veta /search.
# Las fuentes son OpenStreetMap (Nominatim + Overpass, abiertas), la API oficial del DENUE (INEGI,
# negocios de México) y la API oficial de Google Places.

PLACES_PROVIDERS = ("auto", "osm", "denue", "google", "gmaps", "todas")
DENUE_BASE = "https://www.inegi.org.mx/app/api/denue/v1/consulta"
DENUE_ENDPOINT = DENUE_BASE + "/Buscar"
DENUE_PAGE = 5000                # filas por petición en las consultas por estado
MAX_DENUE_RADIUS = 5000         # la API del DENUE no busca más lejos
DENUE_ATTRIBUTION = ("Fuente: INEGI, Directorio Estadístico Nacional de Unidades Económicas (DENUE), "
                     "términos de libre uso de la información del INEGI")
# Rectángulo aproximado de México: fuera de él el DENUE no tiene datos
_MEXICO_BOX = (14.3, -118.7, 32.8, -86.5)
# Palabra (sin acentos, singular) -> palabra de la clase de actividad SCIAN con que el DENUE la nombra
_DENUE_ALIASES = {
    "abogado": "bufetes", "despacho juridico": "bufetes", "lawyer": "bufetes", "juridico": "bufetes",
    "dentista": "dentales", "odontologo": "dentales", "dentist": "dentales",
    "doctor": "medicina", "medico": "medicina", "consultorio": "medicina",
    "taller": "automoviles", "mecanico": "automoviles",
    "gimnasio": "acondicionamiento", "gym": "acondicionamiento",
    "estetica": "belleza", "barberia": "peluquerias", "salon de belleza": "belleza",
    "contador": "contabilidad", "contadore": "contabilidad", "despacho contable": "contabilidad",
    "veterinaria": "veterinarios", "veterinario": "veterinarios",
    "gasolinera": "gasolina", "tienda": "abarrotes", "miscelanea": "abarrotes",
    "cafe": "cafeterias", "cafeteria": "cafeterias", "taqueria": "tacos", "pizzeria": "pizzas",
}
MAX_PLACES_OSM = 200
MAX_PLACES_GOOGLE = 60          # la API de Google da como mucho 3 páginas de 20
MAX_PLACES_DENUE = 10_000       # por zonas no pagina; por estado se pide en páginas de 5000
MAX_PLACES_GMAPS = 5000
MAX_PLACES_ALL = 10_000
GMAPS_SEARCH_URL = "https://www.google.com/maps/search/{q}/@{lat:.6f},{lon:.6f},{z}z?hl={hl}"
GMAPS_LIST_CAP = 100            # Google Maps lista como mucho ~120 por búsqueda: con 100+ se divide la zona
GMAPS_MIN_TILE_M = 1500         # no se divide por debajo de esto
GMAPS_SPLIT_MIN = 12            # se divide si la lista se llenó y al menos tantos caen dentro de la zona
GMAPS_FORCE_SPLIT_M = 15_000    # con zoom lejano Google da listas cortas: zonas mayores se dividen siempre
MAX_GMAPS_SEARCHES = 400
GMAPS_CONCURRENCY = 3           # pestañas a la vez
GMAPS_MAX_SECONDS = 1200        # tope total; al pasarlo se devuelve lo reunido
GMAPS_MAX_SECONDS_STATE = 2400  # con --estado
GMAPS_ATTRIBUTION = "Datos de Google Maps (leídos de la web pública de Google Maps)."
DENUE_TILE_M = 7000             # lado de cada zona; un círculo de 5 km cubre un cuadrado de 7 km
MAX_DENUE_TILES = 100           # ~4,900 km²: una ciudad grande con su zona conurbada
DENUE_CONCURRENCY = 4
DEFAULT_PLACES_RADIUS = 5000    # metros alrededor de --near
MAX_PLACES_RADIUS = 50_000
MAX_EMAIL_PAGES = 4             # web del negocio + hasta 3 páginas de contacto del mismo sitio
MAX_EMAILS_PER_PLACE = 10
NOMINATIM_ENDPOINT = "https://nominatim.openstreetmap.org/search"
# Instancias públicas de Overpass (wiki de OSM); si la primera está saturada se prueba la siguiente
OVERPASS_ENDPOINTS = ("https://overpass-api.de/api/interpreter",
                      "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
                      "https://overpass.private.coffee/api/interpreter")
OVERPASS_TIMEOUT = 60           # segundos que se le dan al servidor para la consulta
GOOGLE_PLACES_ENDPOINT = "https://places.googleapis.com/v1/places:searchText"
OSM_ATTRIBUTION = "© Colaboradores de OpenStreetMap, datos bajo licencia ODbL (openstreetmap.org/copyright)"
# Las políticas de uso de Nominatim y Overpass piden un User-Agent que identifique a la aplicación
TOOL_USER_AGENT = "web-scraper/0.13 (+https://github.com/UP240362/web-scraper)"
GOOGLE_FIELDS = ("id", "displayName", "formattedAddress", "location", "types", "primaryTypeDisplayName",
                 "nationalPhoneNumber", "internationalPhoneNumber", "websiteUri", "rating",
                 "userRatingCount", "regularOpeningHours.weekdayDescriptions", "googleMapsUri",
                 "businessStatus")
PLACES_CSV_COLUMNS = ("position", "name", "contact_score", "category", "address", "colonia", "cp", "municipio",
                      "specialty", "phone", "phone_e164", "whatsapp", "website", "website_status", "emails",
                      "email_type", "emails_invalid",
                      "facebook", "instagram", "social",
                      "opening_hours", "rating", "reviews", "lat", "lon", "distance_m", "maps_url",
                      "status", "legal_name", "scian", "sources", "relevant", "change", "id")
CHECKPOINT_MAX_AGE = 7 * 86400  # un recorrido de Google Maps interrumpido se puede continuar durante una semana
_POI_KEYS = ("amenity", "shop", "tourism", "office", "leisure", "healthcare", "craft", "club")


def _cat(*filters: str) -> tuple[str, ...]:
    return filters


# Palabra (minúsculas, sin acentos, en singular) -> filtros de Overpass. Lo que no esté aquí se busca
# por nombre del negocio; --tag clave=valor permite cualquier etiqueta de OSM.
_OSM_CATEGORY_GROUPS: list[tuple[tuple[str, ...], tuple[str, ...]]] = [
    (("cafe", "cafeteria", "coffee", "coffee shop"), _cat('["amenity"="cafe"]')),
    (("restaurante", "restaurant", "comida", "fonda"), _cat('["amenity"="restaurant"]')),
    (("comida rapida", "fast food", "hamburguesa", "hamburgueseria"), _cat('["amenity"="fast_food"]')),
    (("taqueria", "taco"), _cat('["amenity"~"^(restaurant|fast_food)$"]["cuisine"~"taco|mexican",i]')),
    (("pizzeria", "pizza"), _cat('["amenity"~"^(restaurant|fast_food)$"]["cuisine"~"pizza",i]')),
    (("bar", "cantina", "pub"), _cat('["amenity"~"^(bar|pub)$"]')),
    (("heladeria", "nieve", "ice cream"), _cat('["amenity"="ice_cream"]')),
    (("panaderia", "pasteleria", "bakery"), _cat('["shop"~"^(bakery|pastry)$"]')),
    (("farmacia", "pharmacy", "drugstore"), _cat('["amenity"="pharmacy"]', '["shop"="chemist"]')),
    (("hospital",), _cat('["amenity"="hospital"]')),
    (("clinica", "clinic"), _cat('["amenity"="clinic"]', '["healthcare"="clinic"]')),
    (("dentista", "dentist", "odontologo"), _cat('["amenity"="dentist"]', '["healthcare"="dentist"]')),
    (("doctor", "medico", "consultorio"), _cat('["amenity"="doctors"]', '["healthcare"="doctor"]')),
    (("veterinaria", "veterinario", "veterinary", "vet"), _cat('["amenity"="veterinary"]')),
    (("banco", "bank"), _cat('["amenity"="bank"]')),
    (("cajero", "atm"), _cat('["amenity"="atm"]')),
    (("escuela", "colegio", "primaria", "secundaria", "school"), _cat('["amenity"="school"]')),
    (("universidad", "university"), _cat('["amenity"="university"]')),
    (("kinder", "guarderia", "kindergarten"), _cat('["amenity"~"^(kindergarten|childcare)$"]')),
    (("gasolinera", "gas station", "fuel"), _cat('["amenity"="fuel"]')),
    (("supermercado", "supermarket"), _cat('["shop"="supermarket"]')),
    (("tienda", "abarrote", "miscelanea", "convenience"), _cat('["shop"="convenience"]')),
    (("hotel",), _cat('["tourism"="hotel"]')),
    (("hostal", "hostel"), _cat('["tourism"="hostel"]')),
    (("motel",), _cat('["tourism"="motel"]')),
    (("gimnasio", "gym"), _cat('["leisure"="fitness_centre"]')),
    (("estacionamiento", "parking"), _cat('["amenity"="parking"]')),
    (("taller", "mecanico", "car repair"), _cat('["shop"="car_repair"]')),
    (("estetica", "peluqueria", "barberia", "salon de belleza", "hairdresser"),
     _cat('["shop"~"^(hairdresser|beauty)$"]')),
    (("ferreteria", "hardware"), _cat('["shop"~"^(hardware|doityourself)$"]')),
    (("libreria", "bookstore"), _cat('["shop"="books"]')),
    (("papeleria", "stationery"), _cat('["shop"="stationery"]')),
    (("lavanderia", "laundry"), _cat('["shop"~"^(laundry|dry_cleaning)$"]')),
    (("museo", "museum"), _cat('["tourism"="museum"]')),
    (("parque", "park"), _cat('["leisure"="park"]')),
    (("iglesia", "templo", "church"), _cat('["amenity"="place_of_worship"]')),
    (("cine", "cinema"), _cat('["amenity"="cinema"]')),
    (("biblioteca", "library"), _cat('["amenity"="library"]')),
    (("abogado", "despacho juridico", "lawyer"), _cat('["office"="lawyer"]')),
    (("notaria", "notario", "notary"), _cat('["office"="notary"]')),
    (("contador", "contadore", "despacho contable", "accountant"), _cat('["office"="accountant"]')),
    (("inmobiliaria", "real estate"), _cat('["office"="estate_agent"]')),
    (("policia", "police"), _cat('["amenity"="police"]')),
    (("correo", "post office"), _cat('["amenity"="post_office"]')),
    (("mercado", "marketplace"), _cat('["amenity"="marketplace"]')),
    (("florera", "floreria", "florist"), _cat('["shop"="florist"]')),
    (("optica", "optician"), _cat('["shop"="optician"]')),
    (("zapateria", "shoes"), _cat('["shop"="shoes"]')),
    (("ropa", "boutique", "clothes"), _cat('["shop"~"^(clothes|boutique)$"]')),
]
OSM_CATEGORIES: dict[str, tuple[str, ...]] = {
    word: filters for words, filters in _OSM_CATEGORY_GROUPS for word in words}
_OSM_TAG = re.compile(r'^([A-Za-z0-9_:.-]{1,64})(?:=([^"\\\n]{1,128}))?$')
_ACCENTS = {"a": "aáà", "e": "eéè", "i": "iíì", "o": "oóò", "u": "uúü", "n": "nñ"}


def places_provider(requested: str | None = None, env: dict | None = None) -> str:
    """Fuente de lugares: la pedida, SCRAPER_PLACES_PROVIDER o, en modo auto, Google si hay
    GOOGLE_PLACES_API_KEY, el DENUE si hay INEGI_DENUE_TOKEN y si no OpenStreetMap."""
    env = os.environ if env is None else env
    choice = (requested or env.get("SCRAPER_PLACES_PROVIDER") or "auto").strip().lower()
    if choice not in PLACES_PROVIDERS:
        raise ValueError(f"Fuente desconocida: {choice!r}. Usa una de: {', '.join(PLACES_PROVIDERS)}.")
    if choice != "auto":
        return choice
    if env.get("GOOGLE_PLACES_API_KEY", "").strip():
        return "google"
    return "denue" if env.get("INEGI_DENUE_TOKEN", "").strip() else "osm"


def in_mexico(lat: float, lon: float) -> bool:
    s, w, n, e = _MEXICO_BOX
    return s <= lat <= n and w <= lon <= e


def denue_conditions(query: str) -> list[str]:
    """Condiciones para la búsqueda del DENUE: las palabras tal cual y, si el DENUE nombra esa
    actividad de otra forma ("abogados" -> clase "Bufetes jurídicos"), también esa palabra."""
    words = re.findall(r"[\w]+", query or "")
    if not words:
        return []
    conds = [",".join(words)]
    folded = [_singular(w) for w in re.findall(r"[a-z0-9]+", _fold(query))]
    phrase = " ".join(folded)
    alias = _DENUE_ALIASES.get(phrase) or next((_DENUE_ALIASES[w] for w in folded if w in _DENUE_ALIASES), None)
    if alias and alias not in _fold(conds[0]).split(","):
        conds.append(alias)
    return conds


def _denue_text(v) -> str:
    return " ".join(str(v or "").split())


def parse_denue(items, center: tuple[float, float] | None = None) -> list[dict]:
    """Registros del DENUE -> lugares, del más cercano al más lejano."""
    places = []
    for d in items if isinstance(items, list) else []:
        if not isinstance(d, dict):
            continue
        try:
            lat, lon = float(d.get("Latitud")), float(d.get("Longitud"))
        except (TypeError, ValueError):
            continue
        street = " ".join(x for x in (_denue_text(d.get("Tipo_vialidad")).title(),
                                      _denue_text(d.get("Calle")).title(), _denue_text(d.get("Num_Exterior"))) if x)
        if _denue_text(d.get("Num_Interior")):
            street += f" int. {_denue_text(d.get('Num_Interior'))}"
        colonia = _denue_text(d.get("Colonia")).title()
        cp = _denue_text(d.get("CP"))
        address = ", ".join(x for x in (street, f"Col. {colonia}" if colonia else "", f"C.P. {cp}" if cp else "",
                                        _denue_text(d.get("Ubicacion")).title()) if x)
        email = _valid_email(_denue_text(d.get("Correo_e")))
        site = _denue_text(d.get("Sitio_internet")).lower()
        ubic = [x.strip() for x in _denue_text(d.get("Ubicacion")).split(",") if x.strip()]
        p = {
            "name": _denue_text(d.get("Nombre")),
            "legal_name": _denue_text(d.get("Razon_social")),
            "category": _denue_text(d.get("Clase_actividad")),
            "address": address or None,
            "phone": _denue_text(d.get("Telefono")),
            "website": _web(site) if site and "." in site else None,
            "emails": [email] if email else [],
            "colonia": colonia,
            "cp": cp,
            "municipio": ubic[-2].title() if len(ubic) >= 2 else "",
            "staff": _denue_text(d.get("Estrato")),
            "scian": _denue_text(d.get("CLASE_ACTIVIDAD_ID")),
            "lat": lat, "lon": lon,
            "maps_url": f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=19/{lat}/{lon}",
            "id": f"denue:{_denue_text(d.get('Id'))}" if d.get("Id") else None,
        }
        if center:
            p["distance_m"] = haversine_m(center[0], center[1], lat, lon)
        places.append({k: v for k, v in p.items() if k == "name" or v not in (None, "")})
    places.sort(key=lambda p: p.get("distance_m", 0))
    return places


def parse_bbox(value: str) -> tuple[float, float, float, float]:
    """"minLat,minLon,maxLat,maxLon" -> (sur, oeste, norte, este)."""
    try:
        s, w, n, e = (float(x) for x in value.replace(" ", "").split(","))
    except ValueError:
        raise ValueError("--bbox debe ser minLat,minLon,maxLat,maxLon (cuatro números)") from None
    if not (-90 <= s < n <= 90 and -180 <= w < e <= 180):
        raise ValueError("--bbox fuera de rango: minLat < maxLat (entre -90 y 90) y "
                         "minLon < maxLon (entre -180 y 180)")
    return s, w, n, e


def circle_box(lat: float, lon: float, radius_m: float) -> tuple[float, float, float, float]:
    """Rectángulo (sur, oeste, norte, este) que contiene el círculo."""
    dlat = radius_m / 111_320
    dlon = radius_m / (111_320 * max(0.05, math.cos(math.radians(lat))))
    return lat - dlat, lon - dlon, lat + dlat, lon + dlon


def denue_tiles(box: tuple[float, float, float, float], side_m: float = DENUE_TILE_M) -> list[tuple[float, float]]:
    """Centros de una cuadrícula de zonas de como mucho side_m de lado que cubre el rectángulo.
    Con side_m=7000, un círculo de 5 km en cada centro cubre su zona entera."""
    s, w, n, e = box
    mid = (s + n) / 2
    rows = max(1, math.ceil(haversine_m(s, w, n, w) / side_m))
    cols = max(1, math.ceil(haversine_m(mid, w, mid, e) / side_m))
    hs, hw = (n - s) / rows, (e - w) / cols
    return [(s + hs * (i + 0.5), w + hw * (j + 0.5)) for i in range(rows) for j in range(cols)]


_GM_COORDS = re.compile(r"!3d(-?\d+(?:\.\d+)?)!4d(-?\d+(?:\.\d+)?)")
_GM_PLACE_ID = re.compile(r"!19s([A-Za-z0-9_-]{10,})")
_GM_FEATURE_ID = re.compile(r"!1s(0x[0-9a-f]+:0x[0-9a-f]+)")
_GM_RATING = re.compile(r"^(\d[.,]\d)\s*\(([\d.,\s]+)\)$")
_GM_PHONE = re.compile(r"^\+?\d[\d\s().-]{6,}\d$")
_GM_STATUS = re.compile(r"^(abierto|cerrado|abre |cierra|open|closed|opens|closes|temporarily|permanently)", re.I)
_GM_STREET = re.compile(
    r"^(av|avenida|calle|c|blvd|boulevard|bulevar|carr|carretera|calz|calzada|priv|privada|prol|"
    r"prolongaci[oó]n|paseo|andador|circuito|retorno|cda|cerrada|camino|km|perif[eé]rico|libramiento|eje)"
    r"(\.|\s)", re.I)
_GM_SKIP = {"no hay reseñas", "no reviews", "sin reseñas", "sitio web", "cómo llegar", "website", "directions", "patrocinado", "sponsored", "pedir en línea",
            "reservar", "order online", "reserve a table", "llamar", "call"}


def gmaps_zoom(width_m: float, lat: float, map_px: int = 800) -> int:
    """Zoom de Google Maps con el que ~width_m metros caben en el mapa (sin el panel lateral)."""
    mpp = max(width_m, 50) / map_px
    z = math.log2(156543.03 * math.cos(math.radians(lat)) / mpp)
    return max(3, min(18, int(z)))


def parse_gmaps_card(name: str, text: str, href: str, website: str | None = None,
                     center: tuple[float, float] | None = None) -> dict | None:
    """Una ficha de la lista de resultados de Google Maps -> lugar con las claves de siempre."""
    m = _GM_COORDS.search(href or "")
    name = " ".join((name or "").split())
    if not name or not m:
        return None
    lat, lon = float(m.group(1)), float(m.group(2))
    p: dict = {"name": name}
    cat_line = None
    for line in (x.strip() for x in (text or "").splitlines()):
        if not line or line == name or line.lower() in _GM_SKIP or line[0] in "\"“":
            continue
        r = _GM_RATING.match(line)
        if r:
            p.setdefault("rating", float(r.group(1).replace(",", ".")))
            p.setdefault("reviews", int(re.sub(r"\D", "", r.group(2)) or 0))
            continue
        segs = [s.strip() for s in line.split("·") if s.strip()]
        phones = [s for s in segs if _GM_PHONE.match(s)]
        if phones:
            p.setdefault("phone", phones[0])
        if segs and _GM_STATUS.match(segs[0]):
            low = line.lower()
            if "permanent" in low:
                p["status"] = "CLOSED_PERMANENTLY"
            elif "temporal" in low or "temporarily" in low:
                p["status"] = "CLOSED_TEMPORARILY"
            continue
        rest = [s for s in segs if s not in phones]
        if rest and cat_line is None:
            cat_line = rest
    if cat_line:
        first = cat_line[0]
        # sin categoría, Google pone la dirección en su lugar ("Av. Las Américas 401")
        if _GM_STREET.match(first) or (len(cat_line) == 1 and re.search(r"\b\d+[A-Za-z]?$|#\s*\d", first)):
            p["address"] = cat_line[-1]
        else:
            p["category"] = first
            if len(cat_line) > 1:
                p["address"] = cat_line[-1]
    web = _web(website) if website and "google." not in urlparse(website).netloc else None
    if web:
        p["website"] = web
    p.update(lat=lat, lon=lon, maps_url=href.split("?")[0])
    pid = _GM_PLACE_ID.search(href) or _GM_FEATURE_ID.search(href)
    p["id"] = "gmaps:" + (pid.group(1) if pid else hashlib.sha1(href.encode()).hexdigest()[:16])
    if center:
        p["distance_m"] = round(haversine_m(center[0], center[1], lat, lon))
    return p


_MERGE_STOP = {"de", "del", "la", "las", "los", "el", "y", "e", "en", "sa", "cv", "sc", "rl", "s", "c", "v",
               "and", "the", "of"}


_GENERIC_WORDS = {
    "abogado", "abogados", "despacho", "despachos", "juridico", "juridica", "juridicos", "bufete", "legal",
    "legales", "asesoria", "asesores", "consultores", "consultoria", "asociados", "servicios", "lic", "licenciado",
    "notaria", "tienda", "abarrotes", "miscelanea", "restaurante", "cafe", "cafeteria", "farmacia", "consultorio",
    "dental", "clinica", "taller", "estetica", "store", "shop", "law", "firm", "group", "grupo", "mx", "mexico",
    "centro", "oficina", "corporativo", "internacional", "estudio", "especializado", "especializados",
    "especialistas", "firma", "integral", "integrales", "profesionales", "soluciones", "gestoria", "defensa",
    "derecho", "familiar", "penal", "civil", "laboral", "fiscal", "mercantil", "agrario", "notarial", "sc",
    "bufetes", "abogadas", "litigio", "litigantes", "asesor", "consultor"}


def _name_tokens(name: str) -> set[str]:
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    return {w for w in re.findall(r"[a-z0-9]+", s) if len(w) > 1 and w not in _MERGE_STOP}


def _phone_key(phone: str | None) -> str:
    d = re.sub(r"\D", "", phone or "")
    return d[-10:] if len(d) >= 8 else ""


def _tok_like(x: str, y: str) -> bool:
    """Misma palabra con errores de captura o abreviada: «enlace»/«enlaces», «juridic»/«juridicos»."""
    if x == y:
        return True
    if min(len(x), len(y)) >= 4 and (x.startswith(y) or y.startswith(x)):
        return True
    if min(len(x), len(y)) < 5 or abs(len(x) - len(y)) > 1:
        return False
    if len(x) == len(y):          # una letra cambiada
        return sum(c != d for c, d in zip(x, y)) == 1
    a, b = (x, y) if len(x) < len(y) else (y, x)      # una letra de más o de menos
    return any(b[:i] + b[i + 1:] == a for i in range(len(b)))


def _common_like(ma: set[str], mb: set[str]) -> int:
    return sum(1 for x in ma if any(_tok_like(x, y) for y in mb))


_NOTARY = re.compile(r"\b(notari[ao]s?|natari[ao]|correduria)\b(?:\s+public[ao])?(?:\s+(?:no|num|numero|n))?"
                     r"\s+(\d{1,3})\b")


def notary_number(name: str | None) -> str | None:
    """«Notaría Pública No. 2», «NOTARIA NUMERO 58», «Correduría Pública #12» ->
    "notaria 2", "notaria 58", "correduria 12" (una notaría y una correduría con el mismo número son otra cosa)."""
    m = _NOTARY.search(" ".join(re.findall(r"[a-z0-9]+", _fold(name or ""))))
    if not m:
        return None
    return ("correduria" if m.group(1) == "correduria" else "notaria") + " " + str(int(m.group(2)))


_STREET_WORDS = {"calle", "c", "av", "avenida", "ave", "blvd", "boulevard", "bulevar", "prol", "prolongacion",
                 "priv", "privada", "paseo", "p", "o", "calz", "calzada", "carr", "carretera", "cerrada", "cda",
                 "andador", "circuito", "cto", "pte", "poniente", "ote", "oriente", "nte", "norte", "sur", "de",
                 "del", "la", "las", "los", "el", "y", "gral", "general", "lic", "prof", "profesor", "dr", "ing",
                 "sn", "km", "no", "num"}


def address_key(address: str | None) -> tuple[frozenset, str] | None:
    """(palabras de la calle, número exterior) de una dirección, o None si no trae número.
    «Av. Francisco I. Madero 522, Col. Centro» -> ({"francisco", "madero"}, "522")."""
    first = _fold((address or "").split(",")[0])
    first = re.split(r"\b(?:int|interior|local|depto|departamento|piso|despacho|oficina)\b|-|#\s*\D", first)[0]
    toks = re.findall(r"[a-z]+|\d+", first)
    nums = [i for i, t in enumerate(toks) if t.isdigit()]
    if not nums:
        return None
    i = nums[-1]
    street = frozenset(t for t in toks[:i] if not t.isdigit() and len(t) >= 3 and t not in _STREET_WORDS)
    street = street or frozenset(t for t in toks[:i] if t.isdigit())      # «Calle 67 105»
    if not street or not 0 < int(toks[i]) < 100_000:
        return None
    return street, str(int(toks[i]))


_BUILDING = re.compile(r"\b(?:int|interior|local|depto|departamento|piso|planta|despacho|oficina|of|torre|"
                       r"edificio|plaza|suite)\b")


def in_building(address: str | None) -> bool:
    """¿La dirección es de un edificio o plaza con varias oficinas («Nieto 225-interior 29»)?"""
    return bool(_BUILDING.search(_fold(address or "")))


def same_address(a: dict, b: dict) -> bool:
    ka, kb = address_key(a.get("address")), address_key(b.get("address"))
    return bool(ka and kb and ka[1] == kb[1] and _common_like(ka[0], kb[0]) >= 1)


def same_place(a: dict, b: dict, unique_address: bool = False) -> bool:
    """¿Son el mismo negocio? Mismo número de notaría, teléfono igual y cerca, nombres parecidos muy
    cerca o (si unique_address) misma calle y número cuando en esa dirección no hay otro negocio."""
    d = haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])
    ta, tb = notary_number(a.get("name")), notary_number(b.get("name"))
    if ta and tb:
        return ta == tb and d < 800
    pa, pb = _phone_key(a.get("phone")), _phone_key(b.get("phone"))
    if pa and pa == pb and d < 600:
        return True
    na, nb = _name_tokens(a.get("name")), _name_tokens(b.get("name"))
    if not na or not nb:
        return False
    ma, mb = na - _GENERIC_WORDS, nb - _GENERIC_WORDS
    common = _common_like(ma, mb) if ma and mb else 0
    if unique_address and d < 250 and same_address(a, b):
        # mismo número de calle: basta un nombre genérico («ABOGADOS») si no es un edificio de oficinas
        building = in_building(a.get("address")) or in_building(b.get("address"))
        if common or (not building and (not ma or not mb)):
            return True
    if not ma or not mb:
        # nombres genéricos ("Despacho Jurídico"): solo si son iguales y están en el mismo punto
        return na == nb and d < 25
    sim = common / min(len(ma), len(mb))
    return common > 0 and ((d < 150 and sim >= 0.6) or (d < 400 and sim >= 0.99 and common >= 2))


def merge_places(by_source: list[tuple[str, list[dict]]], center: tuple[float, float] | None = None) -> list[dict]:
    """Une las listas de varias fuentes sin repetidos. La primera fuente manda en el nombre; los
    datos que falten se completan con las otras. Cada lugar dice de qué fuentes salió."""
    merged: list[dict] = []
    grid: dict[tuple[int, int], list[dict]] = {}
    # cuántos lugares de cada fuente hay en cada dirección: en un edificio de oficinas no se une por dirección
    at_address = Counter()
    for source, places in by_source:
        for p in places:
            k = address_key(p.get("address"))
            if k:
                at_address[(source, k[1], min(k[0]))] += 1

    def alone(source, p):
        k = address_key(p.get("address"))
        return bool(k) and at_address[(source, k[1], min(k[0]))] == 1

    def cell(p):
        return int(math.floor(p["lat"] / 0.005)), int(math.floor(p["lon"] / 0.005))

    for source, places in by_source:
        for p in places:
            if p.get("lat") is None or p.get("lon") is None:
                continue
            ci, cj = cell(p)
            match = None
            for di in (-1, 0, 1):
                for dj in (-1, 0, 1):
                    for q in grid.get((ci + di, cj + dj), ()):
                        if source not in q["sources"] and same_place(
                                q, p, unique_address=alone(source, p) and alone(q["sources"][0], q)):
                            match = q
                            break
                    if match:
                        break
                if match:
                    break
            if match is None:
                q = {k: v for k, v in p.items() if k not in ("position",)}
                q["sources"] = [source]
                q["ids"] = [p["id"]] if p.get("id") else []
                merged.append(q)
                grid.setdefault((ci, cj), []).append(q)
                continue
            match["sources"].append(source)
            if p.get("id"):
                match["ids"].append(p["id"])
            for k, v in p.items():
                if k in ("position", "id", "distance_m", "lat", "lon", "name"):
                    continue
                if k == "emails":
                    match["emails"] = list(dict.fromkeys([*(match.get("emails") or []), *v]))
                elif v not in (None, "", []) and match.get(k) in (None, "", []):
                    match[k] = v
            if p.get("name") and _name_tokens(p["name"]) != _name_tokens(match["name"]):
                match.setdefault("other_names", [])
                if p["name"] not in match["other_names"]:
                    match["other_names"].append(p["name"])
    for q in merged:
        if center:
            q["distance_m"] = round(haversine_m(center[0], center[1], q["lat"], q["lon"]))
        q["sources"] = list(dict.fromkeys(q["sources"]))
    merged.sort(key=lambda q: q.get("distance_m", 0))
    return merged


MX_STATES = (
    ("01", "Aguascalientes"), ("02", "Baja California"), ("03", "Baja California Sur"), ("04", "Campeche"),
    ("05", "Coahuila de Zaragoza"), ("06", "Colima"), ("07", "Chiapas"), ("08", "Chihuahua"),
    ("09", "Ciudad de México"), ("10", "Durango"), ("11", "Guanajuato"), ("12", "Guerrero"), ("13", "Hidalgo"),
    ("14", "Jalisco"), ("15", "Estado de México"), ("16", "Michoacán de Ocampo"), ("17", "Morelos"),
    ("18", "Nayarit"), ("19", "Nuevo León"), ("20", "Oaxaca"), ("21", "Puebla"), ("22", "Querétaro"),
    ("23", "Quintana Roo"), ("24", "San Luis Potosí"), ("25", "Sinaloa"), ("26", "Sonora"), ("27", "Tabasco"),
    ("28", "Tamaulipas"), ("29", "Tlaxcala"), ("30", "Veracruz de Ignacio de la Llave"), ("31", "Yucatán"),
    ("32", "Zacatecas"))
_STATE_ALIASES = {
    "cdmx": "09", "df": "09", "distrito federal": "09", "ciudad de mexico": "09", "edomex": "15",
    "edo mex": "15", "estado de mexico": "15", "mexico": "15", "ags": "01", "bc": "02", "bcs": "03",
    "coahuila": "05", "michoacan": "16", "veracruz": "30", "nl": "19", "qroo": "23", "qro": "22",
    "slp": "24", "gto": "11", "jal": "14", "queretaro arteaga": "22"}


def mx_state(name: str) -> tuple[str, str] | None:
    """Nombre de un estado de México (con o sin acentos, abreviado o con ", México") ->
    (clave INEGI de dos dígitos, nombre oficial), o None si no se reconoce."""
    f = " ".join(re.findall(r"[a-z0-9]+", _fold(name or "")))
    cands = [f]
    if f.endswith(" mexico") and f != "estado de mexico":
        cands.append(f[: -len(" mexico")].strip())
    for c in cands:
        if c.isdigit() and 1 <= int(c) <= 32:
            return MX_STATES[int(c) - 1]
        if c in _STATE_ALIASES:
            return MX_STATES[int(_STATE_ALIASES[c]) - 1]
        for code, official in MX_STATES:
            o = " ".join(re.findall(r"[a-z0-9]+", _fold(official)))
            if c and (c == o or c == re.sub(r"^estado de ", "", o)):
                return code, official
    return None


# Giros conocidos: palabras con que se piden, búsquedas de Google Maps (sinónimos), claves SCIAN del
# DENUE (sector de 2 dígitos, subsector 3, rama 4 o clase 6), palabras extra para la búsqueda por zonas
# del DENUE y raíces que deben aparecer en la categoría o el nombre para considerar un lugar «del giro».
PLACE_TOPICS: tuple[dict, ...] = (
    {"name": "notarías", "words": ("notaria", "notario", "notaria publica", "notario publico", "notary"),
     "gmaps": ("notaría", "notario público"), "scian": ("541120",), "denue": ("notarias",),
     "keys": ("notari", "notary")},
    {"name": "abogados", "words": ("abogado", "despacho juridico", "bufete", "bufete juridico", "lawyer",
                                   "juridico", "asesoria legal", "asesor legal", "despacho de abogado",
                                   "servicio legal", "attorney"),
     "gmaps": ("abogados", "despacho jurídico", "notaría"), "scian": ("5411",),
     "denue": ("bufetes", "notarias", "tramites,legales"),
     "keys": ("abogad", "juridic", "legal", "bufete", "notari", "derecho", "litig", "lawyer", "attorney",
              "law firm", "jurista", "penalista", "laboralista", "defensor", "mediador")},
    {"name": "dentistas", "words": ("dentista", "odontologo", "dentist", "consultorio dental", "clinica dental",
                                    "ortodoncista"),
     "gmaps": ("dentista", "clínica dental"), "scian": ("6212",), "denue": ("dentales",),
     "keys": ("dent", "odont", "ortodon", "periodon", "implant")},
    {"name": "médicos", "words": ("doctor", "medico", "consultorio", "consultorio medico", "medico general"),
     "gmaps": ("médico", "consultorio médico"), "scian": ("6211",), "denue": ("medicina",),
     "keys": ("medic", "doctor", "consultorio", "clinica", "pediatr", "ginec", "cardio", "dermat", "oftalm",
              "otorrino", "traumat", "urolog", "neurol", "gastro", "internista", "cirujan", "psiquiat",
              "endocrin", "oncolog", "ortoped", "salud")},
    {"name": "contadores", "words": ("contador", "contadore", "despacho contable", "contabilidad", "accountant",
                                     "contador publico"),
     "gmaps": ("contador", "despacho contable"), "scian": ("5412",), "denue": ("contabilidad",),
     "keys": ("contab", "contador", "contable", "fiscal", "auditor", "accountant", "impuesto")},
    {"name": "farmacias", "words": ("farmacia", "pharmacy", "botica", "drugstore"),
     "gmaps": ("farmacia",), "scian": ("464111", "464112"), "denue": ("farmacias",),
     "keys": ("farmac", "botica", "pharmac", "drug")},
    {"name": "cafeterías", "words": ("cafe", "cafeteria", "coffee", "coffee shop"),
     "gmaps": ("cafetería",), "scian": ("722515",), "denue": ("cafeterias",),
     "keys": ("cafe", "coffee", "barista", "te ")},
    {"name": "taquerías", "words": ("taqueria", "taco"),
     "gmaps": ("taquería",), "scian": ("722514",), "denue": ("tacos",),
     "keys": ("taco", "taquer", "torta")},
    {"name": "restaurantes", "words": ("restaurante", "restaurant", "fonda", "comida"),
     "gmaps": ("restaurante", "fonda"), "scian": ("7225",), "denue": ("restaurantes",),
     "keys": ("restaur", "fonda", "comida", "cocina", "taco", "taquer", "pizz", "marisc", "antojit", "birria",
              "pozol", "hamburgues", "cafe", "bar", "grill", "asador", "buffet", "sushi", "cenadur", "loncher",
              "torta", "pollo", "carnitas", "food", "diner", "bistro", "parrilla", "cantina", "gorditas")},
    {"name": "tiendas de abarrotes", "words": ("tienda", "abarrote", "tienda de abarrote", "miscelanea", "minisuper",
                                               "tiendita", "convenience", "tienda de conveniencia"),
     "gmaps": ("tienda de abarrotes", "minisúper"), "scian": ("461110", "462112"), "denue": ("abarrotes",),
     "keys": ("abarrot", "miscel", "tienda", "minisuper", "mini super", "oxxo", "eleven", "kiosko", "extra",
              "convenien", "ultramarin", "super", "tiendita", "comercial")},
    {"name": "talleres mecánicos", "words": ("taller", "mecanico", "taller mecanico", "car repair", "automotriz"),
     "gmaps": ("taller mecánico",), "scian": ("8111",), "denue": ("automoviles",),
     "keys": ("taller", "mecanic", "automotri", "auto", "frenos", "suspension", "afinacion", "transmision",
              "llant", "hojalat", "pintura", "car repair", "lubric", "clutch", "radiador", "mofle", "motor")},
    {"name": "estéticas y barberías", "words": ("estetica", "peluqueria", "barberia", "salon de belleza",
                                                "hairdresser", "barber", "barbero"),
     "gmaps": ("estética", "barbería"), "scian": ("812110",), "denue": ("belleza", "peluquerias"),
     "keys": ("estetic", "peluquer", "barber", "belleza", "salon", "hair", "beauty", "nail", "unas", "spa",
              "corte", "stylist", "estilist")},
    {"name": "gimnasios", "words": ("gimnasio", "gym", "crossfit"),
     "gmaps": ("gimnasio",), "scian": ("713943",), "denue": ("acondicionamiento",),
     "keys": ("gim", "gym", "fitness", "crossfit", "box", "entrenamiento", "pilates", "yoga", "fit")},
    {"name": "veterinarias", "words": ("veterinaria", "veterinario", "vet", "veterinary"),
     "gmaps": ("veterinaria",), "scian": ("541941",), "denue": ("veterinarios",),
     "keys": ("veterin", "vet", "mascota", "pet", "animal")},
    {"name": "hoteles", "words": ("hotel", "motel", "hostal", "hostel", "hospedaje"),
     "gmaps": ("hotel", "motel"), "scian": ("7211",), "denue": ("hoteles", "moteles"),
     "keys": ("hotel", "motel", "hostal", "hostel", "posada", "hospedaje", "suites", "inn", "resort", "lodge")},
    {"name": "inmobiliarias", "words": ("inmobiliaria", "bien raice", "real estate", "corredor inmobiliario"),
     "gmaps": ("inmobiliaria",), "scian": ("531210",), "denue": ("inmobiliarias",),
     "keys": ("inmobili", "bienes raic", "real estate", "realty", "propiedad", "remax", "century", "coldwell")},
    {"name": "gasolineras", "words": ("gasolinera", "gas station", "fuel"),
     "gmaps": ("gasolinera",), "scian": ("468411",), "denue": ("gasolina",),
     "keys": ("gasolin", "gas", "pemex", "shell", "mobil", "g500", "combustible", "estacion de servicio")},
    {"name": "ferreterías", "words": ("ferreteria", "tlapaleria", "hardware"),
     "gmaps": ("ferretería",), "scian": ("467111",), "denue": ("ferreterias",),
     "keys": ("ferreter", "tlapaler", "hardware", "material", "herramient")},
    {"name": "papelerías", "words": ("papeleria", "stationery"),
     "gmaps": ("papelería",), "scian": ("465311",), "denue": ("papeleria",),
     "keys": ("papeler", "stationery", "copias", "office depot", "lumen")},
    {"name": "tiendas de ropa", "words": ("ropa", "tienda de ropa", "boutique", "clothes"),
     "gmaps": ("tienda de ropa", "boutique"), "scian": ("463211",), "denue": ("ropa",),
     "keys": ("ropa", "boutique", "moda", "clothing", "fashion", "vestir", "jeans", "apparel")},
    {"name": "panaderías", "words": ("panaderia", "pasteleria", "bakery"),
     "gmaps": ("panadería", "pastelería"), "scian": ("311812",), "denue": ("panificacion",),
     "keys": ("panader", "pasteler", "pan ", "bakery", "reposter", "pastel", "bollo")},
    {"name": "carnicerías", "words": ("carniceria", "butcher"),
     "gmaps": ("carnicería",), "scian": ("461121",), "denue": ("carnes",),
     "keys": ("carnicer", "carne", "butcher")},
    {"name": "psicólogos", "words": ("psicologo", "psicologia", "terapeuta", "psychologist"),
     "gmaps": ("psicólogo",), "scian": ("621331",), "denue": ("psicologia",),
     "keys": ("psicolog", "terap", "psych", "mental")},
    {"name": "arquitectos", "words": ("arquitecto", "despacho de arquitectura", "arquitectura", "architect"),
     "gmaps": ("arquitecto",), "scian": ("541310",), "denue": ("arquitectura",),
     "keys": ("arquitect", "architect", "diseno", "construc")},
)


def place_topic(query: str) -> dict | None:
    """El giro conocido que corresponde a la búsqueda ("abogados", "despachos jurídicos"...), o None.
    Primero se compara la frase completa y luego cada palabra."""
    words = [_singular(w) for w in re.findall(r"[a-z0-9]+", _fold(query or ""))]
    if not words:
        return None
    phrase = " ".join(words)
    for t in PLACE_TOPICS:
        if phrase in t["words"]:
            return t
    for t in PLACE_TOPICS:
        if any(w in t["words"] for w in words):
            return t
    return None


def topic_queries(query: str, topic: dict | None) -> list[str]:
    """Búsquedas de Google Maps: la del usuario y los sinónimos del giro, sin repetir."""
    out, seen = [], set()
    for q in [query, *((topic or {}).get("gmaps") or ())]:
        k = " ".join(_singular(w) for w in re.findall(r"[a-z0-9]+", _fold(q)))
        if k and k not in seen:
            seen.add(k)
            out.append(q)
    return out


def place_relevant(p: dict, topic: dict, provider: str | None = None) -> bool:
    """¿Es del giro? Con clave SCIAN (DENUE) se decide por ella; si solo viene de OpenStreetMap ya se
    buscó por categoría; si no, por las raíces del giro en la categoría o el nombre."""
    sc = str(p.get("scian") or "")
    if sc:
        return any(sc.startswith(c) for c in topic["scian"])
    srcs = p.get("sources") or [provider]
    if srcs == ["osm"]:
        return True
    # La clase de actividad del DENUE es la clasificación oficial: el nombre engaña
    # ("Notaría parroquial", "Bufete Express Chino")
    name = "" if srcs == ["denue"] else p.get("name") or ""
    text = " " + _fold(f"{p.get('category') or ''} {name}") + " "
    return any(k in text for k in topic["keys"])


def _in_ring(x: float, y: float, ring) -> bool:
    inside, j = False, len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = i
    return inside


def _polygons(geom: dict | None) -> list:
    if not isinstance(geom, dict):
        return []
    t, c = geom.get("type"), geom.get("coordinates") or []
    return [c] if t == "Polygon" else list(c) if t == "MultiPolygon" else []


def in_polygon(lat: float, lon: float, geom: dict | None) -> bool:
    """¿Está el punto dentro del polígono GeoJSON (Polygon o MultiPolygon, en lon/lat)?"""
    for poly in _polygons(geom):
        if poly and _in_ring(lon, lat, poly[0]) and not any(_in_ring(lon, lat, h) for h in poly[1:]):
            return True
    return False


def box_touches_polygon(box: tuple[float, float, float, float], geom: dict | None) -> bool:
    """Aproximación: alguna esquina o el centro del rectángulo cae dentro, o algún vértice del
    polígono cae dentro del rectángulo. Sin polígono, siempre True."""
    polys = _polygons(geom)
    if not polys:
        return True
    s, w, n, e = box
    pts = [(s, w), (s, e), (n, w), (n, e), ((s + n) / 2, (w + e) / 2)]
    if any(in_polygon(la, lo, geom) for la, lo in pts):
        return True
    return any(s <= v[1] <= n and w <= v[0] <= e for poly in polys for ring in poly for v in ring)


def parse_osm_tag(value: str) -> str:
    """"amenity=cafe" -> '["amenity"="cafe"]'; "craft" -> '["craft"]' (cualquier valor)."""
    m = _OSM_TAG.match(value.strip())
    if not m:
        raise ValueError(f"Etiqueta de OSM no válida: {value!r}. Usa clave=valor, p. ej. amenity=cafe.")
    key, val = m.group(1), m.group(2)
    return f'["{key}"="{val.strip()}"]' if val is not None else f'["{key}"]'


def _singular(word: str) -> str:
    if len(word) > 4 and word.endswith("es") and word[-3] in "lrndzj":
        return word[:-2]                      # hoteles -> hotel, bares -> bar
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]                      # farmacias -> farmacia
    return word


def _category_for(phrase: str) -> tuple[str, ...]:
    for cand in (phrase, _singular(phrase), " ".join(_singular(w) for w in phrase.split())):
        if cand in OSM_CATEGORIES:
            return OSM_CATEGORIES[cand]
    return ()


def _accent_regex(word: str) -> str:
    """Regex que acepta la palabra con o sin acentos (Overpass no ignora acentos)."""
    return "".join(f"[{_ACCENTS[c]}]" if c in _ACCENTS else c for c in word)


def osm_filters(query: str) -> tuple[list[str], str | None]:
    """(filtros de categoría, regex para el nombre del negocio) a partir de la búsqueda."""
    words = re.findall(r"[a-z0-9]+", _fold(query or ""))
    if not words:
        return [], None
    filters: dict[str, None] = {}
    phrase = " ".join(words)
    found = _category_for(phrase)
    if not found:
        for w in words:
            for f in _category_for(w):
                filters[f] = None
    for f in found:
        filters[f] = None
    if filters:          # con categoría, buscar también por nombre metería ruido ("bar" -> "Barbería")
        return list(filters), None
    # Sin categoría conocida: por nombre, desde el inicio de una palabra ("oxxo", "starbucks")
    name_re = "(^|[ '-])" + " ".join(_accent_regex(_singular(w)) for w in words)
    return [], name_re


def build_overpass_query(filters: list[str], name_re: str | None, area: str, max_out: int) -> str:
    stmts = [f"  nwr{f}{area};" for f in filters]
    if name_re:
        stmts.append(f'  nwr["name"~"{name_re}",i]{area};')
    body = "\n".join(stmts)
    return f"[out:json][timeout:{OVERPASS_TIMEOUT}];\n(\n{body}\n);\nout tags center {max_out};"


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> int:
    r = 6_371_000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(2 * r * math.asin(math.sqrt(a)))


def _web(url: str | None) -> str | None:
    url = (url or "").strip().split(";")[0].strip()
    if not url:
        return None
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url.lstrip("/")
    return clean_url(url)


def _osm_address(t: dict) -> str | None:
    if t.get("addr:full"):
        return t["addr:full"]
    street = " ".join(x for x in (t.get("addr:street"), t.get("addr:housenumber")) if x)
    parts = [street, t.get("addr:suburb") or t.get("addr:neighbourhood"),
             " ".join(x for x in (t.get("addr:postcode"), t.get("addr:city")) if x), t.get("addr:state")]
    return ", ".join(p for p in parts if p) or None


def parse_overpass(data: dict, center: tuple[float, float] | None = None) -> list[dict]:
    """Elementos de Overpass -> lugares (con nombre primero y luego por distancia)."""
    places, seen = [], set()
    for el in (data or {}).get("elements") or []:
        t = el.get("tags") or {}
        key = next((k for k in _POI_KEYS if t.get(k)), None)
        if not key:          # una calle o un barrio que se llama como la búsqueda, no un negocio
            continue
        lat = el.get("lat", (el.get("center") or {}).get("lat"))
        lon = el.get("lon", (el.get("center") or {}).get("lon"))
        if lat is None or lon is None:
            continue
        name = t.get("name") or t.get("brand") or ""
        dk = (_fold(name), round(lat, 3), round(lon, 3))
        if name and dk in seen:              # el mismo negocio como punto y como edificio
            continue
        seen.add(dk)
        emails = [e.strip() for e in (t.get("email") or t.get("contact:email") or "").split(";") if e.strip()]
        p = {
            "name": name,
            "category": t[key].replace("_", " "),
            "address": _osm_address(t),
            "phone": t.get("phone") or t.get("contact:phone") or t.get("contact:mobile"),
            "website": _web(t.get("website") or t.get("contact:website") or t.get("url")),
            "emails": emails,
            "opening_hours": t.get("opening_hours"),
            "cuisine": t.get("cuisine"),
            "lat": lat, "lon": lon,
            "maps_url": f"https://www.openstreetmap.org/{el.get('type')}/{el.get('id')}",
            "id": f"osm:{el.get('type')}/{el.get('id')}",
        }
        if center:
            p["distance_m"] = haversine_m(center[0], center[1], lat, lon)
        places.append({k: v for k, v in p.items() if k == "name" or v not in (None, "")})
    places.sort(key=lambda p: (not p.get("name"), p.get("distance_m", 0)))
    return places


def parse_google_places(data: dict, center: tuple[float, float] | None = None) -> list[dict]:
    places = []
    for g in (data or {}).get("places") or []:
        loc = g.get("location") or {}
        lat, lon = loc.get("latitude"), loc.get("longitude")
        hours = ((g.get("regularOpeningHours") or {}).get("weekdayDescriptions")) or []
        p = {
            "name": (g.get("displayName") or {}).get("text") or "",
            "category": (g.get("primaryTypeDisplayName") or {}).get("text")
                        or ((g.get("types") or [""])[0]).replace("_", " "),
            "address": g.get("formattedAddress"),
            "phone": g.get("nationalPhoneNumber") or g.get("internationalPhoneNumber"),
            "website": _web(g.get("websiteUri")),
            "emails": [],
            "opening_hours": "; ".join(hours) or None,
            "rating": g.get("rating"),
            "reviews": g.get("userRatingCount"),
            "lat": lat, "lon": lon,
            "maps_url": g.get("googleMapsUri"),
            "status": g.get("businessStatus"),
            "id": f"google:{g.get('id')}" if g.get("id") else None,
        }
        if center and lat is not None and lon is not None:
            p["distance_m"] = haversine_m(center[0], center[1], lat, lon)
        places.append({k: v for k, v in p.items() if k == "name" or v not in (None, "")})
    return places


# ---------- Correos publicados en la web del negocio ----------
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})*\.[A-Za-z]{2,24}")
_EMAIL_JUNK_TLD = re.compile(r"\.(png|jpe?g|gif|svg|webp|avif|css|js)$", re.I)
_EMAIL_JUNK_DOMAINS = ("example.com", "example.org", "domain.com", "email.com", "sentry.io",
                       "wixpress.com", "sentry-next.wixpress.com", "yourdomain.com", "tudominio.com")
_CONTACT_PATH = re.compile(r"contact|contacto|contactanos|contactenos|escribenos")
_ABOUT_PATH = re.compile(r"nosotros|about|acerca|quienes|empresa|aviso|privacidad|privacy|impressum|legal")


def _valid_email(addr: str) -> str | None:
    addr = addr.strip().strip(".").lower()
    if not _EMAIL.fullmatch(addr) or _EMAIL_JUNK_TLD.search(addr):
        return None
    domain = addr.rsplit("@", 1)[1]
    if any(domain == d or domain.endswith("." + d) for d in _EMAIL_JUNK_DOMAINS):
        return None
    return addr


def extract_emails(html: str) -> list[str]:
    """Correos publicados en una página: enlaces mailto: y texto visible (no scripts ni estilos)."""
    soup = _soup(html)
    found: dict[str, None] = {}
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.lower().startswith("mailto:"):
            for part in unquote(href[7:]).split("?")[0].split(","):
                if (e := _valid_email(part)):
                    found[e] = None
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    for m in _EMAIL.finditer(soup.get_text(" ")):
        if (e := _valid_email(m.group(0))):
            found[e] = None
    return list(found)[:MAX_EMAILS_PER_PLACE]


def contact_links(html: str, base_url: str, limit: int = MAX_EMAIL_PAGES - 1) -> list[str]:
    """Hasta `limit` páginas del mismo sitio con pinta de contacto (primero) o de 'nosotros'."""
    internal, _ = extract_links(html, base_url)
    scored = []
    for u in internal:
        path = _fold(unquote(urlparse(u).path))
        if _CONTACT_PATH.search(path):
            scored.append((0, len(u), u))
        elif _ABOUT_PATH.search(path):
            scored.append((1, len(u), u))
    return [u for _, _, u in sorted(scored)[:limit]]


_SOCIAL_HOSTS = (("facebook", ("facebook.com", "fb.com", "fb.me")), ("instagram", ("instagram.com",)),
                 ("tiktok", ("tiktok.com",)), ("x", ("twitter.com", "x.com")), ("linkedin", ("linkedin.com",)),
                 ("youtube", ("youtube.com", "youtu.be")))
_SOCIAL_SKIP = re.compile(r"^/(sharer|share|intent|dialog|plugins|tr|login|hashtag|search|embed|home\.php|"
                          r"policies|privacy|legal|help|about)\b", re.I)
# Segmentos que no son perfiles y cuentas de las plataformas que traen las plantillas de sitios web
_SOCIAL_RESERVED = {"explore", "p", "reel", "reels", "stories", "accounts", "intent", "share", "i", "home",
                    "hashtag", "search", "tag", "tags", "watch", "embed", "events", "photo", "photos", "video",
                    "videos", "sharer", "dialog", "plugins", "tr", "login", "signup", "help", "about", "legal",
                    "privacy", "policies", "settings", "music", "discover", "feed", "jobs", "notifications"}
_SOCIAL_PLATFORM_ACCOUNTS = {"wordpress", "wix", "squarespace", "godaddy", "elementor", "shopify", "hostgator",
                             "envato", "themeforest", "joomla", "weebly", "webflow", "hostinger", "jimdo",
                             "facebook", "instagram", "twitter", "youtube", "tiktok", "linkedin", "meta"}
_WA_HOSTS = ("wa.me", "api.whatsapp.com", "web.whatsapp.com", "whatsapp.com", "wa.link")


def _host(url: str) -> str:
    h = (urlparse(url).hostname or "").lower()
    for pre in ("www.", "m.", "mobile.", "web.", "es-la.", "es.", "mx."):
        if h.startswith(pre) and h.count(".") > 1:
            h = h[len(pre):]
    return h


def social_network(url: str | None) -> str | None:
    """"facebook", "instagram", "tiktok", "x", "linkedin" o "youtube" si la URL es de esa red."""
    h = _host(url or "")
    for name, hosts in _SOCIAL_HOSTS:
        if any(h == d or h.endswith("." + d) for d in hosts):
            return name
    return None


def whatsapp_number(url: str | None) -> str | None:
    """Número de un enlace de WhatsApp (wa.me/52449..., api.whatsapp.com/send?phone=...) como +52449..."""
    u = urlparse(url or "")
    if _host(url or "") not in _WA_HOSTS:
        return None
    raw = parse_qs(u.query).get("phone", [""])[0] or u.path.strip("/").split("/")[0]
    digits = re.sub(r"\D", "", unquote(raw))
    if len(digits) == 10:          # número mexicano sin lada internacional
        digits = "52" + digits
    if len(digits) == 13 and digits.startswith("521"):
        digits = "52" + digits[3:]
    return "+" + digits if 10 <= len(digits) <= 15 else None


def extract_social(html: str, base_url: str) -> dict:
    """Perfiles en redes sociales y WhatsApp enlazados en una página: {"facebook": url, ..., "whatsapp": "+52..."}.
    Se ignoran los botones de compartir y las páginas genéricas de cada red."""
    out: dict = {}
    for a in _soup(html).find_all("a", href=True):
        href = urljoin(base_url, a["href"].strip())
        if not href.lower().startswith(("http://", "https://")):
            continue
        if (wa := whatsapp_number(href)):
            out.setdefault("whatsapp", wa)
            continue
        net = social_network(href)
        u = urlparse(href)
        if not net or net in out or _SOCIAL_SKIP.match(u.path):
            continue
        if (path := _social_profile_path(net, u)):
            out[net] = f"https://{_host(href) if net != 'youtube' else 'youtube.com'}{path}"
    return out


def _social_profile_path(net: str, u) -> str | None:
    """Ruta del perfil (no de una publicación, video o etiqueta), o None."""
    segs = [x for x in u.path.split("/") if x]
    if not segs:
        return None
    first = segs[0].lower()
    if net == "facebook":
        if first == "profile.php":
            pid = parse_qs(u.query).get("id", [""])[0]
            return f"/profile.php?id={pid}" if pid.isdigit() else None
        if first in ("pages", "groups", "people") and len(segs) >= 2:
            return "/" + "/".join(segs[:3])
    elif net == "youtube":
        if first.startswith("@"):
            return "/" + segs[0]
        if first in ("c", "channel", "user") and len(segs) >= 2:
            return f"/{first}/{segs[1]}"
        return None
    elif net == "linkedin":
        return f"/{first}/{segs[1]}" if first in ("company", "in", "school") and len(segs) >= 2 else None
    if first in _SOCIAL_RESERVED or first.lstrip("@") in _SOCIAL_PLATFORM_ACCOUNTS or "." in first.strip("."):
        return None if not (net == "instagram" and "." in first) else "/" + segs[0]
    return "/" + segs[0]


_FREE_MAIL = {"gmail.com", "googlemail.com", "hotmail.com", "hotmail.es", "outlook.com", "outlook.es", "live.com",
              "live.com.mx", "yahoo.com", "yahoo.com.mx", "yahoo.es", "icloud.com", "me.com", "aol.com",
              "prodigy.net.mx", "msn.com", "protonmail.com", "proton.me", "gmx.com", "zoho.com"}
_GENERIC_MAIL = {"info", "informes", "informacion", "contacto", "contact", "contactanos", "hola", "hello", "ventas",
                 "sales", "admin", "administracion", "recepcion", "atencion", "atencionaclientes", "clientes",
                 "oficina", "despacho", "notaria", "facturacion", "facturas", "citas", "soporte", "servicio",
                 "servicios", "office", "mail", "correo", "general", "comercial", "asesoria", "consultas",
                 "juridico", "legal", "abogados", "gerencia", "direccion", "rh", "webmaster", "noreply"}


async def _mail_domain_ok(resolver, domain: str, dns) -> bool | None:
    """True si el dominio tiene MX (o, sin MX, una dirección A: RFC 5321); False si no existe, no tiene
    ninguno de los dos o declara que no recibe correo (MX nulo); None si el DNS no respondió."""
    try:
        ans = await resolver.resolve(domain, "MX")
        return any(str(r.exchange).rstrip(".") for r in ans)
    except dns.resolver.NXDOMAIN:
        return False
    except (dns.resolver.NoAnswer, dns.resolver.NoNameservers):
        pass
    except (dns.exception.Timeout, dns.exception.DNSException):
        return None
    try:
        await resolver.resolve(domain, "A")
        return True
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return False
    except dns.exception.DNSException:
        return None


def email_type(email: str) -> str:
    """"genérico" (info@, contacto@…), "personal" (cuenta de una persona en Gmail, Hotmail…) o "empresa"
    (nombre en el dominio propio del negocio)."""
    local, _, domain = (email or "").lower().partition("@")
    word = re.sub(r"[^a-z]", "", _fold(local))
    if word in _GENERIC_MAIL or any(word.startswith(g) and len(g) >= 5 for g in _GENERIC_MAIL):
        return "genérico"
    return "personal" if domain in _FREE_MAIL else "empresa"


# Especialidades por giro: etiqueta -> raíces que la delatan en el nombre, la categoría o la web
# (una raíz que termina en espacio tiene que ser la palabra completa: «fiscal » no es «fiscalía»).
SPECIALTIES: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "abogados": (
        ("penal", ("penal", "penalista", "criminal", "delitos", "juicios orales")),
        ("familiar", ("familiar", "divorcio", "pension alimenticia", "custodia", "patria potestad")),
        ("laboral", ("laboral", "laborista", "despido", "imss", "seguridad social")),
        ("fiscal", ("fiscal ", "fiscales ", "fiscalista", "tributari", "impuestos")),
        ("mercantil", ("mercantil", "cobranza", "pagare")),
        ("civil", ("civil", "arrendamiento", "sucesion", "testamento", "intestado", "juicio sucesorio")),
        ("amparo", ("amparo", "constitucional")),
        ("migratorio", ("migratori", "migracion", "visas", "inmigracion")),
        ("agrario", ("agrari", "ejidal", "ejido")),
        ("administrativo", ("administrativo", "contencioso administrativo")),
        ("corporativo", ("derecho corporativo", "corporativo empresarial", "empresarial", "societari")),
        ("inmobiliario", ("inmobiliari", "bienes raices", "escrituracion")),
        ("propiedad intelectual", ("propiedad intelectual", "marcas", "patentes", "derechos de autor"))),
    "dentistas": (
        ("ortodoncia", ("ortodonci", "brackets", "alineadores")),
        ("endodoncia", ("endodonci", "tratamiento de conductos")),
        ("implantes", ("implante", "implantologi")),
        ("odontopediatría", ("odontopediatr", "dentista infantil", "odontologia infantil")),
        ("periodoncia", ("periodonci",)),
        ("estética dental", ("blanqueamiento", "carillas", "diseno de sonrisa", "estetica dental")),
        ("cirugía maxilofacial", ("maxilofacial",))),
    "médicos": (
        ("pediatría", ("pediatr",)), ("ginecología", ("ginecolog", "obstetri")),
        ("medicina general", ("medicina general", "medico general")), ("cardiología", ("cardiolog",)),
        ("dermatología", ("dermatolog",)), ("traumatología", ("traumatolog", "ortopedi")),
        ("oftalmología", ("oftalmolog",)), ("otorrinolaringología", ("otorrino",)),
        ("psiquiatría", ("psiquiatr",)), ("urología", ("urolog",)), ("neurología", ("neurolog",)),
        ("gastroenterología", ("gastroenterolog",)), ("medicina interna", ("medicina interna", "internista")),
        ("nutrición", ("nutriolog", "nutricion")), ("cirugía general", ("cirugia general", "cirujano general")),
        ("endocrinología", ("endocrinolog",)), ("oncología", ("oncolog",))),
    "contadores": (
        ("fiscal", ("fiscal ", "fiscales ", "impuestos", "declaraciones")), ("auditoría", ("auditor",)),
        ("nóminas", ("nomina",)), ("contabilidad electrónica", ("contabilidad electronica", "facturacion"))),
    "psicólogos": (
        ("infantil", ("infantil", "ninos", "adolescente")), ("pareja", ("pareja", "terapia familiar")),
        ("clínica", ("clinica", "ansiedad", "depresion")), ("neuropsicología", ("neuropsicolog",)),
        ("tanatología", ("tanatolog", "duelo"))),
}


def find_specialties(text: str, topic_name: str | None) -> list[str]:
    """Especialidades del giro que aparecen en un texto (nombre, categoría o página web)."""
    table = SPECIALTIES.get(topic_name or "")
    if not table or not text:
        return []
    f = " " + " ".join(re.findall(r"[a-z0-9]+", _fold(text))) + " "
    return [label for label, roots in table if any(f" {r}" in f for r in roots)]


_PARKED = ("domain is for sale", "domain may be for sale", "this domain is available", "buy this domain",
           "dominio esta a la venta", "este dominio esta en venta", "dominio en venta", "hugedomains",
           "sedoparking", "parkingcrew", "afternic", "bodis com", "domain has expired", "dominio ha expirado",
           "dominio ha caducado", "this domain has been registered", "domain name is parked", "parked free")


def _site_domain(host: str) -> str:
    """Dominio registrable aproximado: «www.despacho.com.mx» -> «despacho.com.mx»."""
    parts = (host or "").lower().removeprefix("www.").split(".")
    if len(parts) >= 3 and parts[-2] in ("com", "org", "net", "gob", "edu", "co", "gov", "ac"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def website_status(url: str, final_url: str | None, status: int | None, text: str | None,
                   error: str | None) -> str:
    """"ok", "no responde", "error 404", "a la venta" (dominio estacionado o vencido) o
    "redirige a otro sitio: host"."""
    if error and not status:
        return "no responde"
    if status and status >= 400:
        return f"error {status}"
    f = " ".join(re.findall(r"[a-z0-9]+", _fold((text or "")[:200_000])))
    if any(m in f for m in _PARKED):
        return "a la venta"
    a, b = _host(url), _host(final_url or url)
    da, db = _site_domain(a), _site_domain(b)
    if a and b and da != db and da.split(".")[0] != db.split(".")[0]:      # .mx -> .com.mx es el mismo
        return "redirige a otro sitio: " + b.removeprefix("www.")
    return "ok"


def contact_score(p: dict) -> int:
    """0 a 5: cuántas vías de contacto tiene (teléfono, WhatsApp, correo, web, redes)."""
    return sum((bool(p.get("phone") or p.get("phone_e164")), bool(p.get("whatsapp")), bool(p.get("emails")),
                bool(p.get("website")), bool(p.get("facebook") or p.get("instagram") or p.get("social"))))


def set_social(p: dict, found: dict) -> None:
    """Pone las redes en el lugar: facebook, instagram y whatsapp en su columna; las demás en social."""
    for k, v in found.items():
        if k in ("facebook", "instagram", "whatsapp"):
            p.setdefault(k, v)
        elif v not in (p.get("social") or []):
            p["social"] = [*(p.get("social") or []), v]


def mx_phone(phone: str | None) -> str | None:
    """Primer teléfono mexicano de un texto en formato internacional: "449 123 4567" -> "+524491234567"."""
    first = re.split(r"[,;/]|\sy\s|\so\s|\bext\b|\bx\b", phone or "", maxsplit=1)[0]
    d = re.sub(r"\D", "", first)
    if d.startswith("00"):
        d = d[2:]
    if len(d) == 13 and d.startswith("521"):
        d = "52" + d[3:]
    if len(d) == 13 and d[:3] in ("044", "045"):
        d = "52" + d[3:]
    if len(d) == 12 and d.startswith("52"):
        return "+" + d
    if len(d) == 10:
        return "+52" + d
    return None


_ADDR_CP = re.compile(r"(?:C\.?\s?P\.?\s*)?\b(\d{5})\b")
_ADDR_COLONIA = re.compile(r"\b(?:Col\.?|Colonia|Fracc\.?|Fraccionamiento|Barrio|Bo\.|Residencial|Unidad Hab\.?)"
                           r"\s+([^,]+)", re.I)
_ADDR_CITY = re.compile(r"\b\d{5}\s+([^,\d][^,]*)")


def address_parts(address: str | None) -> dict:
    """Colonia, código postal y municipio que se puedan leer de una dirección mexicana."""
    a = address or ""
    out = {}
    if (m := _ADDR_COLONIA.search(a)):
        out["colonia"] = " ".join(m.group(1).split()).strip(" .")
    if (m := _ADDR_CP.search(a)):
        out["cp"] = m.group(1)
    if (m := _ADDR_CITY.search(a)):
        out["municipio"] = " ".join(m.group(1).split()).strip(" .")
    return out


def tidy_place(p: dict) -> dict:
    """Completa campos ordenados: teléfono +52, colonia, CP y municipio desde la dirección, y pasa a su
    columna una "web" que en realidad es una red social (muchos negocios solo tienen Facebook)."""
    web = p.get("website")
    if web and (net := social_network(web)):
        set_social(p, {net: web})
        p.pop("website", None)
    if web and (wa := whatsapp_number(web)):
        p.setdefault("whatsapp", wa)
        p.pop("website", None)
    if p.get("lat") is not None and in_mexico(p["lat"], p["lon"]):
        if p.get("phone") and (e164 := mx_phone(p["phone"])):
            p["phone_e164"] = e164
        for k, v in address_parts(p.get("address")).items():
            if not p.get(k):
                p[k] = v
    return p


# --------------------------------------------------------------- recorridos interrumpidos

def _checkpoint_path(key: str) -> Path:
    return CACHE_DIR / "checkpoints" / (hashlib.sha1(key.encode()).hexdigest()[:24] + ".json")


def load_checkpoint(key: str) -> dict | None:
    path = _checkpoint_path(key)
    try:
        if time.time() - path.stat().st_mtime > CHECKPOINT_MAX_AGE:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("key") == key else None


def save_checkpoint(key: str, data: dict) -> None:
    path = _checkpoint_path(key)
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({**data, "key": key}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)


def drop_checkpoint(key: str) -> None:
    with contextlib.suppress(OSError):
        _checkpoint_path(key).unlink()


# --------------------------------------------------------------- comparar con una lista anterior

def load_places_file(path: str) -> list[dict]:
    """Lee una lista guardada antes con --out (.csv o .jsonl)."""
    import csv

    p = Path(path)
    ext = p.suffix.lower()
    if ext == ".jsonl":
        rows = [json.loads(line) for line in p.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    elif ext == ".csv":
        with p.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
    else:
        raise ValueError("--compare debe ser un .csv o .jsonl guardado antes con --out")
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        try:
            r["lat"], r["lon"] = float(r.get("lat")), float(r.get("lon"))
        except (TypeError, ValueError):
            r["lat"] = r["lon"] = None
        for k in ("sources", "emails", "social", "other_names"):        # listas guardadas como "a; b"
            if isinstance(r.get(k), str):
                r[k] = [x.strip() for x in r[k].split(";") if x.strip()]
        if isinstance(r.get("id"), str) and ";" in r["id"]:       # varias fuentes: todos sus ids
            r["ids"] = [x.strip() for x in r["id"].split(";") if x.strip()]
            r["id"] = r["ids"][0]
        out.append(r)
    return out


def compare_places(current: list[dict], previous: list[dict]) -> list[dict]:
    """Marca cada lugar actual con change="nuevo" o "sin cambio" según aparezca en la lista anterior
    (mismo id o mismo negocio según same_place). Devuelve los anteriores que ya no aparecen."""
    prev_ids: dict[str, int] = {}
    grid: dict[tuple[int, int], list[int]] = {}
    for i, q in enumerate(previous):
        for pid in [q.get("id"), *(q.get("ids") or [])]:
            if pid:
                prev_ids[str(pid)] = i
        if q.get("lat") is not None:
            grid.setdefault((int(q["lat"] // 0.005), int(q["lon"] // 0.005)), []).append(i)
    matched: set[int] = set()
    for p in current:
        hit = next((prev_ids[i] for i in [p.get("id"), *(p.get("ids") or [])] if i and i in prev_ids), None)
        if hit is None and p.get("lat") is not None:
            ci, cj = int(p["lat"] // 0.005), int(p["lon"] // 0.005)
            hit = next((i for di in (-1, 0, 1) for dj in (-1, 0, 1) for i in grid.get((ci + di, cj + dj), ())
                        if i not in matched and same_place(previous[i], p)), None)
        if hit is None:
            p["change"] = "nuevo"
        else:
            p["change"] = "sin cambio"
            matched.add(hit)
    return [{**q, "change": "ya no aparece"} for i, q in enumerate(previous) if i not in matched]


# --------------------------------------------------------------- archivos de salida

def _cell(v) -> str:
    return "; ".join(str(x) for x in v) if isinstance(v, list) else ("" if v is None else v)


def _csv_safe(v):
    """Evita que Excel ejecute como fórmula un nombre que empieza con = o @ (o +/- sin ser número)."""
    if isinstance(v, str) and v and (v[0] in "=@\t\r" or (v[0] in "+-" and not re.match(r"^[+-][\d\s().]+$", v))):
        return "'" + v
    return v


_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def _xlsx_col(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _write_xlsx(places: list[dict], path: Path, columns: tuple[str, ...]) -> None:
    """Excel mínimo (sin dependencias): una hoja, encabezado en negritas, fila fija y autofiltro."""
    import zipfile
    from xml.sax.saxutils import escape

    def cell(ref, v, style=0):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            text = escape(_XML_BAD.sub("", str(_cell(v)))[:32767])
            return (f'<c r="{ref}" t="inlineStr"{f" s={chr(34)}{style}{chr(34)}" if style else ""}>'
                    f'<is><t xml:space="preserve">{text}</t></is></c>')
        return f'<c r="{ref}"><v>{v}</v></c>'

    rows = ["<row r=\"1\">" + "".join(cell(f"{_xlsx_col(j + 1)}1", c, 1) for j, c in enumerate(columns)) + "</row>"]
    for i, pl in enumerate(places, start=2):
        rows.append(f'<row r="{i}">' + "".join(
            cell(f"{_xlsx_col(j + 1)}{i}", pl.get(c)) for j, c in enumerate(columns) if pl.get(c) not in (None, "", []))
            + "</row>")
    widths = {"name": 40, "category": 28, "address": 50, "colonia": 24, "municipio": 18, "website": 32,
              "emails": 32, "facebook": 32, "instagram": 32, "social": 32, "maps_url": 30, "opening_hours": 30,
              "legal_name": 30, "phone": 16, "phone_e164": 16, "whatsapp": 16, "sources": 14, "change": 14}
    cols = "".join(f'<col min="{j + 1}" max="{j + 1}" width="{widths.get(c, 11)}" customWidth="1"/>'
                   for j, c in enumerate(columns))
    last = f"{_xlsx_col(len(columns))}{len(places) + 1}"
    sheet = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
             '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
             '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" '
             'state="frozen"/></sheetView></sheetViews>'
             f'<cols>{cols}</cols><sheetData>{"".join(rows)}</sheetData><autoFilter ref="A1:{last}"/></worksheet>')
    ns = "http://schemas.openxmlformats.org"
    files = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Types xmlns="{ns}/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/styles.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>'),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{ns}/package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{ns}/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/></Relationships>'),
        "xl/workbook.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<workbook xmlns="{ns}/spreadsheetml/2006/main" xmlns:r="{ns}/officeDocument/2006/relationships">'
            '<sheets><sheet name="Lugares" sheetId="1" r:id="rId1"/></sheets>'
            '<definedNames><definedName name="_xlnm._FilterDatabase" localSheetId="0" hidden="1">'
            f'Lugares!$A$1:${_xlsx_col(len(columns))}${len(places) + 1}</definedName></definedNames></workbook>'),
        "xl/_rels/workbook.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{ns}/package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{ns}/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/>'
            f'<Relationship Id="rId2" Type="{ns}/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            '</Relationships>'),
        "xl/styles.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<styleSheet xmlns="{ns}/spreadsheetml/2006/main">'
            '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
            '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
            '<fills count="2"><fill><patternFill patternType="none"/></fill>'
            '<fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
            '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
            '</styleSheet>'),
        "xl/worksheets/sheet1.xml": sheet,
    }
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)


_MAP_HTML = """<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
 integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin="">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
 integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin=""></script>
<style>html,body,#map{height:100%;margin:0;font:14px system-ui,sans-serif}
#box{position:absolute;z-index:1000;top:10px;right:10px;background:#fff;padding:8px 10px;border-radius:6px;
box-shadow:0 1px 4px #0004;max-width:260px}#box h1{font-size:15px;margin:0 0 6px}
.k{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:5px}
.popup b{font-size:14px}.popup div{margin-top:2px}</style></head>
<body><div id="map"></div><div id="box"><h1 id="t"></h1><div id="legend"></div></div>
<script id="data" type="application/json">__DATA__</script>
<script>
const D = JSON.parse(document.getElementById('data').textContent);
document.getElementById('t').textContent = D.title;
const COLORS = {both: '#1a9850', gmaps: '#d73027', denue: '#4575b4', other: '#f39c12', nuevo: '#8e44ad'};
const LABELS = {both: 'Google Maps y DENUE', gmaps: 'Solo Google Maps', denue: 'Solo DENUE', other: 'Otra fuente',
                nuevo: 'Nuevo desde la lista anterior'};
function kind(p) {
  if (p.change === 'nuevo') return 'nuevo';
  const s = [].concat(p.sources || [D.provider]);
  if (s.includes('gmaps') && s.includes('denue')) return 'both';
  if (s.includes('gmaps') || s.includes('google')) return 'gmaps';
  if (s.includes('denue')) return 'denue';
  return 'other';
}
const OK = typeof L !== 'undefined';
const map = OK ? L.map('map', {preferCanvas: true}) : null;
if (!OK) document.getElementById('map').textContent =
  'No se pudo cargar el mapa: necesita conexión a internet (Leaflet y los mosaicos de OpenStreetMap).';
if (OK) L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {maxZoom: 19,
  attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'}).addTo(map);
function line(parent, text, href) {
  if (!text) return;
  const d = document.createElement('div');
  if (href && /^https?:\\/\\//i.test(href)) {
    const a = document.createElement('a'); a.href = href; a.target = '_blank'; a.rel = 'noopener noreferrer';
    a.textContent = text; d.appendChild(a);
  } else d.textContent = text;
  parent.appendChild(d);
}
const counts = {}, pts = [];
for (const p of D.places) {
  if (typeof p.lat !== 'number' || typeof p.lon !== 'number') continue;
  const k = kind(p); counts[k] = (counts[k] || 0) + 1; pts.push([p.lat, p.lon]);
  if (!OK) continue;
  const el = document.createElement('div'); el.className = 'popup';
  const b = document.createElement('b'); b.textContent = p.name || ''; el.appendChild(b);
  line(el, p.category); line(el, p.address); line(el, p.phone);
  line(el, p.whatsapp ? 'WhatsApp ' + p.whatsapp : '', p.whatsapp ? 'https://wa.me/' + p.whatsapp.replace(/\\D/g, '') : '');
  line(el, p.website, p.website); line(el, [].concat(p.emails || []).join(', '));
  line(el, p.facebook ? 'Facebook' : '', p.facebook); line(el, p.instagram ? 'Instagram' : '', p.instagram);
  line(el, 'Ver en el mapa', p.maps_url);
  line(el, 'Fuentes: ' + [].concat(p.sources || [D.provider]).join(', '));
  L.circleMarker([p.lat, p.lon], {radius: 6, weight: 1, color: '#fff', fillColor: COLORS[k], fillOpacity: .9})
    .bindPopup(el).addTo(map);
}
if (OK) { if (pts.length) map.fitBounds(pts, {padding: [20, 20]}); else map.setView([23.6, -102.5], 5); }
const lg = document.getElementById('legend');
for (const k of Object.keys(LABELS)) if (counts[k]) {
  const d = document.createElement('div'), s = document.createElement('span');
  s.className = 'k'; s.style.background = COLORS[k]; d.appendChild(s);
  d.appendChild(document.createTextNode(LABELS[k] + ': ' + counts[k])); lg.appendChild(d);
}
</script></body></html>
"""


def _write_map(places: list[dict], path: Path, title: str, provider: str | None) -> None:
    """Mapa HTML con Leaflet: un punto por lugar, con color según la fuente y ficha al hacer clic.
    Los datos van como JSON y se pintan con textContent (sin HTML de terceros)."""
    keep = ("name", "category", "address", "phone", "whatsapp", "website", "emails", "facebook", "instagram",
            "maps_url", "sources", "lat", "lon", "change")
    data = {"title": title, "provider": provider,
            "places": [{k: pl[k] for k in keep if pl.get(k) not in (None, "", [])} for pl in places]}
    blob = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    from html import escape as _esc
    head, tail = _MAP_HTML.split("__DATA__")
    path.write_text(head.replace("__TITLE__", _esc(title)) + blob + tail, encoding="utf-8")


PLACES_OUT_EXTS = (".csv", ".jsonl", ".xlsx", ".html", ".vcf")


def _vcard_text(v) -> str:
    v = "; ".join(map(str, v)) if isinstance(v, (list, tuple)) else str(v)
    v = re.sub(r"[\r\n]+", " ", v)
    return v.replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;")


def _vcard_fold(line: str) -> str:
    """Corta en líneas de 75 octetos como pide el estándar (sin partir caracteres UTF-8)."""
    out, cur, size = [], "", 0
    for ch in line:
        n = len(ch.encode("utf-8"))
        if size + n > 75:
            out.append(cur)
            cur, size = " ", 1
        cur += ch
        size += n
    out.append(cur)
    return "\r\n".join(out)


def _write_vcf(places: list[dict], path: Path) -> None:
    """Una tarjeta vCard 3.0 por negocio, para importar en los contactos del celular o de un CRM."""
    cards = []
    for p in places:
        if p.get("change") == "ya no aparece" or not p.get("name"):
            continue
        lines = ["BEGIN:VCARD", "VERSION:3.0", "FN:" + _vcard_text(p["name"]), "ORG:" + _vcard_text(p["name"])]
        tel = p.get("phone_e164") or p.get("phone")
        if tel:
            lines.append("TEL;TYPE=WORK,VOICE:" + _vcard_text(tel))
        if p.get("whatsapp") and p["whatsapp"] != tel:
            lines.append("TEL;TYPE=CELL:" + _vcard_text(p["whatsapp"]))
        for e in p.get("emails") or []:
            lines.append("EMAIL;TYPE=INTERNET,WORK:" + _vcard_text(e))
        for u in [p.get("website"), p.get("facebook"), p.get("instagram"), *(p.get("social") or [])]:
            if u:
                lines.append("URL:" + _vcard_text(u))
        if p.get("address"):
            lines.append("ADR;TYPE=WORK:;;" + ";".join(_vcard_text(p.get(k) or "") for k in ("address", "municipio"))
                         + ";;" + _vcard_text(p.get("cp") or "") + ";")
        if p.get("lat") is not None and p.get("lon") is not None:
            lines.append(f"GEO:{p['lat']};{p['lon']}")
        note = " · ".join(x for x in (p.get("category"), ", ".join(p.get("specialty") or []),
                                       "Fuente: " + ", ".join(p.get("sources") or []) if p.get("sources") else "")
                          if x)
        if note:
            lines.append("NOTE:" + _vcard_text(note))
        lines.append("END:VCARD")
        cards.append("\r\n".join(_vcard_fold(x) for x in lines))
    path.write_text("\r\n".join(cards) + ("\r\n" if cards else ""), encoding="utf-8", newline="")


def write_places_file(places: list[dict], path: str, title: str = "Lugares", provider: str | None = None) -> str:
    """Guarda los lugares en .csv (UTF-8 con BOM, para Excel), .jsonl, .xlsx (Excel), .html (mapa) o
    .vcf (contactos).
    Devuelve la ruta absoluta."""
    import csv

    p = Path(path)
    ext = p.suffix.lower()
    if ext not in PLACES_OUT_EXTS:
        raise ValueError("--out debe terminar en .csv, .jsonl, .xlsx, .html o .vcf")
    p.parent.mkdir(parents=True, exist_ok=True)
    columns = tuple(c for c in PLACES_CSV_COLUMNS
                    if c not in ("relevant", "change") or any(c in pl for pl in places))
    if ext == ".jsonl":
        with p.open("w", encoding="utf-8", newline="\n") as f:
            for place in places:
                f.write(json.dumps(place, ensure_ascii=False) + "\n")
    elif ext == ".xlsx":
        _write_xlsx(places, p, columns)
    elif ext == ".html":
        _write_map(places, p, title, provider)
    elif ext == ".vcf":
        _write_vcf(places, p)
    else:
        with p.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(columns)
            for place in places:
                w.writerow([_csv_safe(_cell(place.get("ids") or place.get("id") if c == "id" else place.get(c)))
                            for c in columns])
    return str(p.resolve())


# --------------------------------------------------------------------------- #
# Motor
# --------------------------------------------------------------------------- #

@dataclass
class FetchResult:
    url: str
    final_url: str = ""
    status: int | None = None
    content_type: str = ""
    kind: str = "html"              # pdf | html | json | text | binary
    text: str | None = None
    data: bytes | None = None       # cuerpo binario (PDF)
    error: str | None = None
    no_browser: bool = False        # error que el navegador no arreglaría (DNS, SSL, tamaño)
    method: str = "http"
    screenshot: str | None = None
    warning: str | None = None
    actions_done: int | None = None   # acciones de página completadas (None = no se pidieron)
    blocked_private: bool = False   # se negó por apuntar a una dirección interna (SSRF)


def _ssl_context() -> ssl.SSLContext | bool:
    """Respeta SSL_CERT_FILE / REQUESTS_CA_BUNDLE (proxies corporativos)."""
    for var in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        path = os.environ.get(var)
        if path and Path(path).is_file():
            return ssl.create_default_context(cafile=path)
    return True


def browser_proxy_settings(env: dict | None = None) -> dict | None:
    """Proxy para Playwright a partir de HTTPS_PROXY/HTTP_PROXY (igual que httpx).

    Playwright no acepta credenciales dentro de la URL (`http://user:pass@host:port`): hay que
    pasarlas en `username`/`password`, si no el navegador falla con 407."""
    env = os.environ if env is None else env
    raw = next((env[k] for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
                if env.get(k)), None)
    if not raw:
        return None
    p = urlparse(raw if "://" in raw else "http://" + raw)
    if not p.hostname:
        return None
    server = f"{p.scheme}://{p.hostname}" + (f":{p.port}" if p.port else "")
    proxy: dict = {"server": server}
    if p.username:
        proxy["username"] = unquote(p.username)
        proxy["password"] = unquote(p.password or "")
    no_proxy = env.get("NO_PROXY") or env.get("no_proxy")
    if no_proxy:
        proxy["bypass"] = no_proxy
    return proxy


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    with contextlib.suppress(TypeError, ValueError):
        dt = email.utils.parsedate_to_datetime(value)
        return max(0.0, dt.timestamp() - time.time())
    return None


class _TooLarge(Exception):
    pass


class PrivateAddressError(httpx.RequestError):
    """La URL (o una redirección) apunta a una dirección interna y no se permiten."""


def is_non_public_ip(value: str) -> bool:
    """True para loopback, redes privadas, link-local (169.254.x: metadatos de nubes), CGNAT,
    multicast, reservadas, etc. Considera también las IPv4 mapeadas en IPv6 (::ffff:127.0.0.1)."""
    try:
        ip = ipaddress.ip_address(value.split("%", 1)[0].strip("[]"))
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified


def _allow_private_default() -> bool:
    return os.environ.get("SCRAPER_ALLOW_PRIVATE", "").strip().lower() in ("1", "true", "yes", "si", "sí")


@dataclass
class RobotsRules:
    """Reglas de robots.txt de un host según RFC 9309.

    status: "ok" (hay robots.txt), "missing" (4xx: se puede rastrear todo) o
    "unreachable" (5xx o sin conexión: hay que asumir que todo está prohibido)."""
    status: str
    parser: Protego | None = None
    sitemaps: list[str] = field(default_factory=list)
    detail: str = ""

    def can_fetch(self, url: str) -> bool:
        if self.status == "ok":
            return self.parser.can_fetch(url, ROBOTS_AGENT)
        return self.status != "unreachable"

    @property
    def crawl_delay(self) -> float:
        if self.status != "ok":
            return 0.0
        with contextlib.suppress(TypeError, ValueError):
            d = self.parser.crawl_delay(ROBOTS_AGENT)
            return min(float(d), MAX_CRAWL_DELAY) if d else 0.0
        return 0.0


class Scraper:
    """Mantiene un cliente HTTP y un navegador compartidos. Úsalo con `async with`."""

    def __init__(self, timeout: float = 20.0, cache_ttl: int = 3600, headers: dict | None = None,
                 max_bytes: int = MAX_BYTES, allow_private: bool | None = None, lang: str | None = None):
        self.timeout = timeout
        self.max_bytes = max_bytes
        # Por defecto no se visitan direcciones internas (localhost, red local, 169.254.169.254...):
        # una página maliciosa podría pedirle al agente que las lea (SSRF).
        self.allow_private = _allow_private_default() if allow_private is None else allow_private
        self._host_checks: dict[str, str | None] = {}       # host -> motivo del bloqueo o None
        self.cache = DiskCache(cache_ttl)
        self.headers = {**DEFAULT_HEADERS, "Accept-Language": accept_language(lang), **(headers or {})}
        self.locale = browser_locale(self.headers["Accept-Language"])
        self._client: httpx.AsyncClient | None = None
        self._pw = None
        self._browser = None
        self._browser_error: str | None = None
        self._browser_lock = asyncio.Lock()
        self._robots_cache: dict[str, asyncio.Task] = {}   # origen -> tarea que carga su robots.txt

    async def __aenter__(self):
        self._client = httpx.AsyncClient(
            follow_redirects=True, timeout=self.timeout, headers=self.headers,
            verify=_ssl_context(), http2=False,
            event_hooks={"request": [self._guard_request]},   # se ejecuta también en cada redirección
        )
        return self

    # ---------- Protección contra SSRF ----------
    async def _resolve(self, host: str) -> list[str]:
        """IPs a las que resuelve un host (lista vacía si no resuelve: la petición fallará sola)."""
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, None)
        except (OSError, UnicodeError):
            return []
        return [info[4][0] for info in infos]

    async def blocked_reason(self, url: str) -> str | None:
        """Motivo para no visitar `url` (apunta a una dirección interna) o None si se puede."""
        if self.allow_private:
            return None
        host = (urlparse(url).hostname or "").rstrip(".").lower()
        if not host:
            return None
        if host not in self._host_checks:
            if is_non_public_ip(host):
                reason = f"{host} es una dirección interna"
            elif host == "localhost" or host.endswith(".localhost"):
                # Siempre es la propia máquina (RFC 6761), resuelva como resuelva nuestro DNS
                reason = f"{host} es la propia máquina"
            else:
                bad = [ip for ip in await self._resolve(host) if is_non_public_ip(ip)]
                reason = f"{host} resuelve a la dirección interna {bad[0]}" if bad else None
            self._host_checks[host] = reason
        return self._host_checks[host]

    async def _guard_request(self, request: httpx.Request) -> None:
        reason = await self.blocked_reason(str(request.url))
        if reason:
            raise PrivateAddressError(
                f"Bloqueado: {reason}. Por seguridad no se visitan localhost ni redes internas; "
                "usa --allow-private (o SCRAPER_ALLOW_PRIVATE=1) si es intencional.", request=request)

    async def __aexit__(self, *exc):
        await self.close()

    async def close(self):
        # Cada recurso por separado: un fallo al cerrar no debe tapar el resultado ya calculado.
        if self._client:
            with contextlib.suppress(Exception):
                await self._client.aclose()
            self._client = None
        if self._browser:
            with contextlib.suppress(Exception):
                await self._browser.close()
            self._browser = None
        if self._pw:
            with contextlib.suppress(Exception):
                await self._pw.stop()
            self._pw = None

    # ---------- HTTP ----------
    async def _read_capped(self, resp: httpx.Response) -> bytes:
        cl = resp.headers.get("content-length", "")
        if cl.isdigit() and int(cl) > self.max_bytes:
            raise _TooLarge()
        buf = bytearray()
        async for chunk in resp.aiter_bytes():
            buf += chunk
            if len(buf) > self.max_bytes:
                raise _TooLarge()
        return bytes(buf)

    async def fetch_http(self, url: str) -> FetchResult:
        """GET con tope de tamaño y reintentos cortos ante 5xx, 429 y cortes de conexión."""
        deadline = self.timeout * 2 + 15   # presupuesto total, incluidos los reintentos
        try:
            return await asyncio.wait_for(self._fetch_http(url), timeout=deadline)
        except asyncio.TimeoutError:
            return FetchResult(url=url, error=f"timeout (más de {deadline:.0f} s en total)")

    async def _fetch_http(self, url: str) -> FetchResult:
        attempt = 0
        while True:
            r = FetchResult(url=url, method="http")
            wait: float | None = None
            try:
                async with self._client.stream("GET", url) as resp:
                    r.status, r.final_url = resp.status_code, str(resp.url)
                    r.content_type = resp.headers.get("content-type", "").lower()
                    if resp.status_code in TRANSIENT_STATUS and attempt < MAX_RETRIES:
                        ra = _retry_after_seconds(resp.headers.get("retry-after"))
                        wait = min(ra, MAX_RETRY_AFTER) if ra is not None else 1.0 * (attempt + 1)
                    else:
                        body = await self._read_capped(resp)
            except _TooLarge:
                r.error = f"Respuesta demasiado grande (más de {self.max_bytes // (1024 * 1024)} MB)"
                r.no_browser = True
                return r
            except PrivateAddressError as e:
                r.error = str(e)
                r.no_browser = True
                r.blocked_private = True
                return r
            except httpx.TimeoutException:
                r.error = "timeout"
                return r
            except (httpx.ConnectError, httpx.UnsupportedProtocol, httpx.TooManyRedirects) as e:
                # DNS inexistente, conexión rechazada, SSL inválido...: el navegador fallaría igual
                r.error = f"{type(e).__name__}: {e}"
                r.no_browser = True
                return r
            except (httpx.ReadError, httpx.RemoteProtocolError, httpx.WriteError) as e:
                if attempt < MAX_RETRIES:
                    attempt += 1
                    await asyncio.sleep(1.0 * attempt)
                    continue
                r.error = f"{type(e).__name__}: {e}"
                return r
            except httpx.HTTPError as e:
                r.error = f"{type(e).__name__}: {e}"
                return r

            if wait is not None:
                attempt += 1
                await asyncio.sleep(wait)
                continue

            r.kind = classify(r.content_type, body)
            if r.kind == "pdf":
                r.content_type = r.content_type or "application/pdf"
                r.data = body
            elif r.kind == "binary":
                r.data = body
            else:
                r.text = decode_body(body, r.content_type)
            if r.status >= 400:
                r.error = f"HTTP {r.status}"
            return r

    # ---------- Navegador ----------
    async def _get_browser(self):
        async with self._browser_lock:
            if self._browser_error:
                raise RuntimeError(self._browser_error)
            if self._browser is not None:
                if self._browser.is_connected():
                    return self._browser
                # Chromium se cerró o se cayó: relanzarlo
                with contextlib.suppress(Exception):
                    await self._browser.close()
                self._browser = None
            try:
                from playwright.async_api import async_playwright
            except ImportError:
                self._browser_error = "Playwright no está instalado (pip install playwright)."
                raise RuntimeError(self._browser_error) from None

            if self._pw is None:
                self._pw = await async_playwright().start()
            launch_kwargs: dict = {"headless": True}
            proxy = browser_proxy_settings()
            if proxy:
                launch_kwargs["proxy"] = proxy
            exe = os.environ.get("SCRAPER_BROWSER_PATH")
            channel = os.environ.get("SCRAPER_BROWSER_CHANNEL")
            # Orden: ruta explícita > canal explícito > Chromium de Playwright > Chrome > Edge
            attempts = []
            if exe:
                attempts.append({"executable_path": exe})
            if channel:
                attempts.append({"channel": channel})
            attempts += [{}, {"channel": "chrome"}, {"channel": "msedge"}]
            errors = []
            for extra in attempts:
                try:
                    self._browser = await self._pw.chromium.launch(**launch_kwargs, **extra)
                    return self._browser
                except Exception as e:  # noqa: BLE001
                    errors.append(f"{extra or 'chromium'}: {str(e).splitlines()[0] if str(e) else type(e).__name__}")
            # Fallo definitivo: liberamos Playwright y recordamos el error para no reintentar
            # (en un crawl, cada página volvería a probar todos los navegadores).
            with contextlib.suppress(Exception):
                await self._pw.stop()
            self._pw = None
            self._browser_error = (
                "No se pudo abrir un navegador. Ejecuta `python -m playwright install chromium` "
                "o define SCRAPER_BROWSER_CHANNEL=chrome|msedge. Detalle: " + " | ".join(errors)
            )
            raise RuntimeError(self._browser_error)

    async def fetch_browser(
        self,
        url: str,
        wait_for: str | None = None,
        wait_ms: int = 0,
        screenshot_path: str | None = None,
        timeout_ms: int | None = None,
        actions: list[dict] | None = None,
    ) -> FetchResult:
        timeout_ms = timeout_ms or int(self.timeout * 1000)
        actions = parse_actions(actions)
        step_ms = min(timeout_ms, 15_000)
        # goto + networkidle + wait_for + wait_ms + acciones + captura, con margen
        deadline = ((timeout_ms * (3 if wait_for else 2) + wait_ms) / 1000 + 15
                    + actions_budget_s(actions, step_ms))
        try:
            return await asyncio.wait_for(
                self._fetch_browser(url, wait_for, wait_ms, screenshot_path, timeout_ms, actions),
                timeout=deadline)
        except asyncio.TimeoutError:
            return FetchResult(url=url, method="browser", error=f"timeout del navegador (más de {deadline:.0f} s)")

    @staticmethod
    def _track_navigation(page) -> dict:
        """Cuenta las peticiones de navegación del marco principal y guarda la última respuesta
        de documento: así se sabe si una acción hizo navegar y con qué código HTTP terminó."""
        nav = {"requests": 0, "committed": 0, "response": None}

        def on_request(req):
            with contextlib.suppress(Exception):
                if req.is_navigation_request() and req.frame == page.main_frame:
                    nav["requests"] += 1

        def on_response(resp):
            with contextlib.suppress(Exception):
                if resp.request.is_navigation_request() and resp.frame == page.main_frame:
                    nav["response"] = resp

        def on_navigated(frame):
            if frame == page.main_frame:
                nav["committed"] += 1

        page.on("request", on_request)
        page.on("response", on_response)
        page.on("framenavigated", on_navigated)
        return nav

    @staticmethod
    async def _settle(page, nav: dict | None = None, before: tuple[int, int] | None = None,
                      timeout_ms: int = 5000) -> None:
        """Tras un clic o una tecla: espera (con tope) a que la página termine de cargar o navegar.

        Si la acción lanzó una navegación (aunque sea con un setTimeout breve o un formulario
        lento), espera a que el documento nuevo sustituya al anterior antes de seguir."""
        if nav is not None and before is not None:
            loop = asyncio.get_running_loop()
            start = loop.time()
            # ¿Empezó una navegación? Margen corto para clics que navegan con retraso
            while nav["requests"] == before[0] and loop.time() - start < 1.0:
                await asyncio.sleep(0.05)
            if nav["requests"] > before[0]:
                limit = start + timeout_ms / 1000
                while nav["committed"] == before[1] and loop.time() < limit:
                    await asyncio.sleep(0.05)
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("networkidle", timeout=timeout_ms)

    async def _run_actions(self, page, actions: list[dict], step_ms: int,
                           nav: dict | None = None) -> tuple[int, str | None]:
        """Ejecuta las acciones en orden. Se detiene en la primera que falla y devuelve
        (completadas, aviso). La página se extrae igualmente tal como haya quedado."""
        for i, a in enumerate(actions, 1):
            try:
                before = (nav["requests"], nav["committed"]) if nav else None
                if "click" in a:
                    await page.click(a["click"], timeout=step_ms)
                    await self._settle(page, nav, before, step_ms)
                elif "type" in a:
                    await page.fill(a["type"], a["text"], timeout=step_ms)
                elif "press" in a:
                    if a.get("selector"):
                        await page.press(a["selector"], a["press"], timeout=step_ms)
                    else:
                        await page.keyboard.press(a["press"])
                    await self._settle(page, nav, before, step_ms)
                elif a.get("scroll") == "bottom":
                    # Scroll infinito: baja hasta que la altura deja de crecer (con tope de vueltas)
                    last = None
                    for _ in range(SCROLL_BOTTOM_ROUNDS):
                        await page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
                        await page.wait_for_timeout(800)
                        height = await page.evaluate("document.documentElement.scrollHeight")
                        if height == last:
                            break
                        last = height
                elif "scroll" in a:
                    await page.evaluate("y => window.scrollBy(0, y)", a["scroll"])
                    await page.wait_for_timeout(300)
                elif "wait" in a:
                    await page.wait_for_timeout(a["wait"])
                elif "wait_for" in a:
                    await page.wait_for_selector(a["wait_for"], timeout=step_ms)
            except Exception as e:  # noqa: BLE001 - se devuelve lo que haya en la página
                detail = (str(e).splitlines()[0] if str(e) else type(e).__name__).rstrip(".")
                return i - 1, (f"La acción {i} ({describe_action(a)}) falló: {detail}. "
                               "Se devuelve la página tal como quedó.")
        return len(actions), None

    async def _fetch_browser(self, url, wait_for, wait_ms, screenshot_path, timeout_ms,
                             actions: list[dict] | None = None) -> FetchResult:
        r = FetchResult(url=url, method="browser")
        reason = await self.blocked_reason(url)
        if reason:
            r.error = (f"Bloqueado: {reason}. Por seguridad no se visitan localhost ni redes internas; "
                       "usa --allow-private (o SCRAPER_ALLOW_PRIVATE=1) si es intencional.")
            r.blocked_private = True
            return r
        context = page = None
        blocked_nav: dict = {}     # navegación principal bloqueada: {"url": ..., "reason": ...}
        try:
            browser = await self._get_browser()
            context = await browser.new_context(
                user_agent=USER_AGENT, locale=self.locale, viewport={"width": 1366, "height": 900},
                extra_http_headers={"Accept-Language": self.headers["Accept-Language"]},
                # Sus peticiones podrían esquivar el filtro de abajo y no aportan nada al extraer
                service_workers="block",
            )

            def _deny(req, target: str, reason: str) -> None:
                with contextlib.suppress(Exception):
                    if req.is_navigation_request() and req.frame.parent_frame is None:
                        blocked_nav.setdefault("url", target)
                        blocked_nav.setdefault("reason", reason)

            if not screenshot_path or not self.allow_private:
                async def _filter(route):
                    req = route.request
                    # Recursos pesados que no aportan texto (salvo si se pidió captura)
                    if not screenshot_path and req.resource_type in ("image", "media", "font"):
                        await route.abort()
                        return
                    if self.allow_private:
                        await route.continue_()
                        return
                    # Peticiones del JavaScript de la página hacia la red interna
                    reason = await self.blocked_reason(req.url)
                    if reason:
                        _deny(req, req.url, reason)
                        await route.abort("blockedbyclient")
                        return
                    # Playwright no pasa por este filtro los saltos de una redirección: la petición
                    # se hace aquí sin seguir redirecciones y se revisa el destino antes de
                    # entregar la respuesta al navegador (que pedirá el siguiente salto, y este
                    # vuelve a pasar por el filtro). Cuesta algo de velocidad (~1,4x en páginas
                    # con muchos recursos) y deja sin datos los streams que no terminan (SSE).
                    try:
                        resp = await route.fetch(max_redirects=0, timeout=timeout_ms)
                    except Exception:  # noqa: BLE001 - error de red: igual que si fallara la carga
                        await route.abort("failed")
                        return
                    if 300 <= resp.status < 400 and resp.headers.get("location"):
                        target = urljoin(req.url, resp.headers["location"])
                        reason = await self.blocked_reason(target)
                        if reason:
                            _deny(req, target, reason)
                            await route.abort("blockedbyclient")
                            return
                    await route.fulfill(response=resp)
                await context.route("**/*", _filter)
            page = await context.new_page()
            nav = self._track_navigation(page)
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            try:  # networkidle con tope: muchas SPAs nunca quedan 100 % inactivas
                await page.wait_for_load_state("networkidle", timeout=min(10000, timeout_ms))
            except Exception:  # noqa: BLE001
                pass
            if wait_for:
                try:
                    await page.wait_for_selector(wait_for, timeout=timeout_ms)
                except Exception as e:  # noqa: BLE001 - se devuelve lo que sí cargó
                    r.warning = (f"No apareció el selector {wait_for!r} en {timeout_ms} ms "
                                 f"({type(e).__name__}); se devuelve lo que había cargado.")
            if wait_ms:
                await page.wait_for_timeout(wait_ms)
            if actions:
                r.actions_done, warn = await self._run_actions(page, actions, min(timeout_ms, 15_000), nav)
                # Si las acciones llevaron a otro documento, el código HTTP es el de ese documento
                resp = nav["response"] or resp
                if warn:
                    r.warning = f"{r.warning} {warn}" if r.warning else warn
            r.status = resp.status if resp else None
            r.final_url = page.url
            r.content_type = (resp.headers.get("content-type", "") if resp else "text/html").lower()
            r.kind = "html"
            r.text = await page.content()
            if screenshot_path:
                Path(screenshot_path).parent.mkdir(parents=True, exist_ok=True)
                await page.screenshot(path=screenshot_path, full_page=True)
                r.screenshot = str(Path(screenshot_path).resolve())
            if r.status and r.status >= 400:
                r.error = f"HTTP {r.status}"
        except Exception as e:  # noqa: BLE001
            r.error = f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"
        finally:
            if blocked_nav:   # la página (o una redirección suya) apuntaba a la red interna
                r.error = (f"Bloqueado: {blocked_nav['url']} ({blocked_nav['reason']}). Por seguridad no se "
                           "visitan localhost ni redes internas; usa --allow-private (o "
                           "SCRAPER_ALLOW_PRIVATE=1) si es intencional.")
                r.blocked_private = True
                r.text = None
            if page:
                with contextlib.suppress(Exception):
                    await page.close()
            if context:
                with contextlib.suppress(Exception):
                    await context.close()
        return r

    # ---------- Scrape ----------
    def _cache_key(self, target, render_js, only_main_content, wait_for=None, wait_ms=0, actions=None) -> str:
        # El idioma forma parte de la clave: la versión en inglés no debe servir la española
        key = [target, render_js, only_main_content, wait_for, wait_ms, self.headers.get("Accept-Language", "")]
        if actions:   # solo si hay acciones, para no invalidar la caché existente
            key.append(actions)
        return json.dumps(key, sort_keys=True)

    def is_cached(self, url: str, render_js: bool | None = None, only_main_content: bool = True) -> bool:
        target = clean_url(url)
        return bool(target) and self.cache.has(self._cache_key(target, render_js, only_main_content))

    async def scrape(
        self,
        url: str,
        render_js: bool | None = None,   # None = automático, False = nunca navegador
        only_main_content: bool = True,
        wait_for: str | None = None,
        wait_ms: int = 0,
        screenshot_path: str | None = None,
        use_cache: bool = True,
        actions: list[dict] | str | None = None,
    ) -> dict:
        """Devuelve un dict con el documento completo (sin paginar). Nunca lanza excepciones.

        `actions` (ver parse_actions) se ejecutan en el navegador antes de extraer el contenido:
        pulsar «cargar más», cambiar de pestaña, bajar en un scroll infinito, buscar..."""
        try:
            actions = parse_actions(actions)
        except ValueError as e:
            return {"success": False, "url": url, "error": str(e)}
        try:
            return await self._scrape(url, render_js, only_main_content, wait_for, wait_ms,
                                      screenshot_path, use_cache, actions)
        except Exception as e:  # noqa: BLE001 - un fallo de conversión no debe tumbar un crawl
            return {"success": False, "url": url, "error": f"{type(e).__name__}: {e}"}

    async def _scrape(self, url, render_js, only_main_content, wait_for, wait_ms, screenshot_path, use_cache,
                      actions=None):
        local = local_path(url)
        if local is not None:
            out = {"url": url, **await asyncio.to_thread(read_local, local, only_main_content, self.max_bytes)}
            if render_js or wait_for or wait_ms or screenshot_path or actions:
                out["warning"] = ("--js, --wait-for, --wait-ms, --screenshot y --actions no se aplican a "
                                  "archivos locales; se ignoraron.")
            return out
        target = clean_url(url)
        if not target:
            return {"success": False, "url": url,
                    "error": "URL inválida (solo http/https) y no existe un archivo con esa ruta"}
        key = self._cache_key(target, render_js, only_main_content, wait_for, wait_ms, actions)
        if use_cache and not screenshot_path:
            cached = self.cache.get(key)
            if cached:
                cached["url"] = url
                cached["cached"] = True
                return cached

        warnings: list[str] = []
        res: FetchResult | None = None
        converted: dict | None = None
        converted_for: FetchResult | None = None
        if render_js is not True:
            res = await self.fetch_http(target)

        if render_js is False:
            need_browser = False
            if wait_for or screenshot_path or actions:
                warnings.append("--wait-for, --screenshot y --actions necesitan navegador; "
                                "se ignoraron por --no-js.")
        else:
            need_browser = (
                render_js is True
                or res is None
                or (res.error is not None and res.status not in (404, 410) and not res.no_browser)
                or bool(wait_for or screenshot_path or actions)
            )
            if not need_browser and res.error is None and res.kind == "html" and res.text is not None:
                # Una sola pasada: decide si hace falta navegador y, si no, ya trae la conversión
                converted = await asyncio.to_thread(
                    convert_html, res.text, res.final_url or target, only_main_content, res.status, True)
                converted_for = res
                need_browser = converted["spa"] or converted["blocked"]
        # PDF, JSON, texto o binario nunca necesitan navegador
        if need_browser and not (res and res.error is None and res.kind != "html"):
            br = await self.fetch_browser(target, wait_for, wait_ms, screenshot_path, actions=actions)
            if res is None and br.error:
                # --js con un PDF/JSON: Chromium no los muestra (p. ej. "Download is starting")
                alt = await self.fetch_http(target)
                if alt.error is None and alt.kind in ("pdf", "json", "text"):
                    res, br = alt, None
            if br is not None:
                if br.error and res is not None and res.error:
                    br.error = f"http: {res.error}; navegador: {br.error}"
                # Si el navegador llegó a ejecutar las acciones, su resultado manda aunque sea un
                # error (p. ej. un clic que lleva a un 404): la versión HTTP no refleja lo pedido
                if not br.error or res is None or res.text is None or (actions and br.actions_done is not None):
                    res = br
                else:
                    res.method = "http (navegador falló: " + br.error + ")"
                    if br.warning:
                        warnings.append(br.warning)
                    if actions:
                        warnings.append("No se ejecutaron las acciones porque el navegador falló; "
                                        "se devuelve la página sin ellas.")

        if res.warning:
            warnings.append(res.warning)
        out: dict = {"success": False, "url": url, "final_url": res.final_url or target,
                     "status": res.status, "method": res.method, "content_type": res.content_type}
        if res.screenshot:
            out["screenshot"] = res.screenshot
        if actions:
            out["actions_done"] = res.actions_done or 0
            out["actions_total"] = len(actions)

        if res.error:
            out["error"] = res.error
            if res.blocked_private:
                out["blocked_private"] = True
        elif res.kind == "pdf" and res.data is not None:
            try:
                markdown, meta = await asyncio.to_thread(pdf_to_markdown, res.data)
                out.update(success=True, markdown=markdown, metadata=meta, links=[], external_links=[])
            except Exception as e:  # noqa: BLE001
                out["error"] = f"No se pudo leer el PDF: {e}"
        elif res.kind == "binary":
            out["error"] = f"Contenido binario no soportado ({res.content_type or 'sin content-type'})."
        elif res.kind in ("json", "text") and res.text is not None:
            text = res.text
            if res.kind == "json":
                with contextlib.suppress(ValueError):
                    text = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
            out.update(success=True, markdown=text.strip(), metadata={}, links=[], external_links=[])
        elif res.text is not None:
            base = res.final_url or target
            if converted is not None and converted_for is res and not converted["spa"]:
                conv = converted
            else:
                conv = await asyncio.to_thread(convert_html, res.text, base, only_main_content, res.status)
            if conv["blocked"]:
                out["error"] = ("El sitio devolvió un muro anti-bots/captcha en lugar del contenido. "
                                "Prueba más tarde, con --wait-ms, o usa otra fuente.")
                out["blocked"] = True
            else:
                out.update(success=True, **{k: v for k, v in conv.items() if k not in ("spa", "blocked")})
        else:
            out["error"] = "Respuesta vacía"

        if warnings:
            out["warning"] = " ".join(warnings)
        # Si alguna acción falló, no se guarda: la próxima llamada debe volver a intentarlo
        if out["success"] and use_cache and (not actions or out["actions_done"] == len(actions)):
            self.cache.set(key, {k: v for k, v in out.items() if k not in ("screenshot", "warning")})
        return out

    # ---------- Map ----------
    async def _fetch_text(self, url: str) -> tuple[int | None, str | None]:
        """(status, texto) de robots.txt/sitemaps con tope de tamaño; descomprime gzip si hace
        falta. status=None significa que no hubo respuesta (DNS, conexión, timeout)."""
        try:
            async with self._client.stream("GET", url) as resp:
                status = resp.status_code
                if status != 200:
                    return status, None
                data = await self._read_capped(resp)
                encoding = resp.encoding
        except _TooLarge:
            return 200, None
        except httpx.HTTPError:
            return None, None
        if data[:2] == b"\x1f\x8b":   # solo por bytes mágicos: httpx ya quita Content-Encoding: gzip
            try:
                d = zlib.decompressobj(16 + zlib.MAX_WBITS)
                data = d.decompress(data, self.max_bytes)
            except zlib.error:
                return status, None
        return status, data.decode(encoding or "utf-8", errors="replace")

    async def _get_text(self, url: str) -> str | None:
        return (await self._fetch_text(url))[1]

    async def robots(self, url: str) -> RobotsRules:
        """Reglas de robots.txt del host de `url`, descargadas una sola vez por host."""
        p = urlparse(url)
        origin = f"{p.scheme}://{p.netloc}"
        task = self._robots_cache.get(origin)
        if task is None:
            task = asyncio.ensure_future(self._load_robots(origin))
            self._robots_cache[origin] = task
        return await asyncio.shield(task)

    async def _load_robots(self, origin: str) -> RobotsRules:
        status, txt = await self._fetch_text(f"{origin}/robots.txt")
        if status == 200 and txt is not None:
            parser = Protego.parse(txt)
            return RobotsRules("ok", parser, list(parser.sitemaps))
        if status is not None and 400 <= status < 500:
            return RobotsRules("missing", detail=f"HTTP {status}")
        # RFC 9309 §2.3.1.4: si robots.txt no responde (5xx, red), se asume todo prohibido
        return RobotsRules("unreachable", detail=f"HTTP {status}" if status else "sin respuesta")

    async def map(
        self,
        url: str,
        search: str | None = None,
        limit: int = 500,
        include_subdomains: bool = False,
        use_sitemap: bool = True,
        respect_robots: bool = True,
        since: str | datetime | None = None,
        sort: str = "default",
    ) -> dict:
        """URLs de un sitio (sitemap + enlaces de la portada), sin descargarlas.

        `since` deja solo las URLs cuyo <lastmod> del sitemap sea igual o posterior (las que no
        tienen fecha se descartan). `sort="lastmod"` ordena de más reciente a más antigua."""
        target = clean_url(url)
        if not target:
            return {"success": False, "url": url, "error": "URL inválida"}
        if sort not in ("default", "lastmod"):
            return {"success": False, "url": url, "error": f"sort no válido: {sort!r} (default o lastmod)"}
        try:
            cutoff = parse_since(since) if isinstance(since, str) else since
        except ValueError as e:
            return {"success": False, "url": url, "error": str(e)}
        if cutoff is not None and cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=timezone.utc)

        # Primero la portada: si redirige a otro host (http->https, a .com.mx...), ese es el sitio real
        page = await self.scrape(url, only_main_content=True)
        base = target
        final = page.get("final_url")
        if page.get("success") and final and not same_site(final, target):
            base = clean_url(final) or target
        p = urlparse(base)
        root = f"{p.scheme}://{p.netloc}"

        found: dict[str, str] = {}
        lastmods: dict[str, datetime] = {}
        sources: dict[str, int] = {}
        keys: set[str] = set()
        rules = await self.robots(base) if (use_sitemap or respect_robots) else None
        base_host = urlparse(base).netloc
        skipped_robots = 0

        def add(u: str | None, src: str, lastmod: datetime | None = None):
            nonlocal skipped_robots
            if u and same_site(u, base, include_subdomains) and dedupe_key(u) not in keys:
                keys.add(dedupe_key(u))
                # map no descarga páginas: solo filtra con las reglas del host base, y solo si
                # robots.txt existe (si no responde, se avisa en vez de vaciar la lista)
                if (respect_robots and rules is not None and rules.status == "ok"
                        and urlparse(u).netloc == base_host and not rules.can_fetch(u)):
                    skipped_robots += 1
                    return
                found[u] = src
                sources[src] = sources.get(src, 0) + 1
                if lastmod is not None:
                    lastmods[u] = lastmod

        # Con --search, --since o --sort leemos más del sitemap: el filtro/orden se aplica después
        cap = 10_000 if (search or cutoff is not None or sort == "lastmod") else limit * 3
        sitemaps_skipped_old = 0
        if use_sitemap:
            queue = deque(rules.sitemaps or [f"{root}/sitemap.xml", f"{root}/sitemap_index.xml"])
            seen_maps: set[str] = set()
            while queue and len(seen_maps) < 50 and len(found) < cap:
                sm = queue.popleft()
                if sm in seen_maps:
                    continue
                seen_maps.add(sm)
                xml = await self._get_text(sm)
                if not xml:
                    continue
                is_index, entries = parse_sitemap(xml)
                for loc, lastmod in entries:
                    if is_index:
                        # Un sitemap hijo sin cambios desde la fecha de corte no puede traer URLs nuevas
                        if cutoff is not None and lastmod is not None and lastmod < cutoff:
                            sitemaps_skipped_old += 1
                            continue
                        queue.append(loc)
                    else:
                        add(clean_url(loc), "sitemap", lastmod)
        from_sitemap = sources.get("sitemap", 0)

        # Siempre añade los enlaces de la propia página (cubre sitios sin sitemap)
        for u in page.get("links", []) + page.get("external_links", []):
            add(u, "page_links")
        add(base, "page_links")

        if not page.get("success") and from_sitemap == 0:
            return {"success": False, "url": url, "error": f"No se pudo leer la portada: {page.get('error')}",
                    "status": page.get("status"), "urls": [], "total_found": 0, "sources": sources}

        urls = list(found)
        filtered_by_date = 0
        if cutoff is not None:
            kept = [u for u in urls if u in lastmods and lastmods[u] >= cutoff]
            filtered_by_date = len(urls) - len(kept)
            urls = kept
        if search:
            terms = [_fold(t) for t in search.split()]
            scored = [(sum(t in _fold(unquote(u)) for t in terms), u) for u in urls]
            urls = [u for s, u in sorted(scored, key=lambda x: -x[0]) if s > 0]
        if sort == "lastmod":   # orden estable: sin fecha al final, en el orden que tenían
            oldest = datetime.min.replace(tzinfo=timezone.utc)
            urls.sort(key=lambda u: (u in lastmods, lastmods.get(u, oldest)), reverse=True)
        total = len(urls)
        out = {"success": True, "url": url, "total_found": total, "sources": sources,
               "urls": urls[:limit], "truncated": total > limit, "skipped_by_robots": skipped_robots}
        dated = {u: format_w3c_date(lastmods[u]) for u in out["urls"] if u in lastmods}
        if dated:
            out["lastmod"] = dated
        if cutoff is not None:
            out["since"] = format_w3c_date(cutoff)
            out["filtered_by_date"] = filtered_by_date
            if sitemaps_skipped_old:
                out["sitemaps_skipped_old"] = sitemaps_skipped_old
        if base != target:
            out["redirected_to"] = base
        warnings = []
        if not page.get("success"):
            warnings.append(f"No se pudo leer la portada ({page.get('error')}); solo se usó el sitemap.")
        if respect_robots and rules is not None and rules.status == "unreachable":
            warnings.append(f"robots.txt no respondió ({rules.detail}): las URLs no se filtraron y "
                            "crawl se negará a rastrear este sitio.")
        if (cutoff is not None or sort == "lastmod") and not lastmods:
            warnings.append("El sitemap no trae fechas <lastmod>: no se puede filtrar ni ordenar por fecha"
                            + (" (por eso no quedó ninguna URL)." if cutoff is not None else "."))
        if warnings:
            out["warning"] = " ".join(warnings)
        return out

    # ---------- Crawl ----------
    async def crawl(
        self,
        url: str,
        max_depth: int = 2,
        max_pages: int = 20,
        include: list[str] | None = None,
        exclude: list[str] | None = None,
        concurrency: int = 3,
        delay: float = 0.5,
        respect_robots: bool = True,
        include_subdomains: bool = False,
        only_main_content: bool = True,
        render_js: bool | None = None,
        use_sitemap: bool = False,
        out_dir: str | None = None,
        page_chars: int = 2000,
        max_time: float | None = None,
    ) -> dict:
        start = clean_url(url)
        if not start:
            return {"success": False, "url": url, "error": "URL inválida"}
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        inc = [re.compile(x) for x in include or []]
        exc = [re.compile(x) for x in exclude or []]
        state = {"site": start}
        next_slot: dict[str, float] = {}       # host -> próximo instante permitido por Crawl-delay
        crawl_delays: dict[str, float] = {}

        async def robots_ok(u: str) -> bool:
            # Cada host (subdominios incluidos) usa su propio robots.txt, descargado una vez
            return not respect_robots or (await self.robots(u)).can_fetch(u)

        def in_scope(u: str) -> bool:
            # Los filtros se evalúan sobre la URL normalizada (query ordenada, sin barra final)
            norm = normalize_url(u) or u
            if not same_site(u, state["site"], include_subdomains):
                return False
            if SKIP_EXTENSIONS.search(urlparse(u).path):
                return False
            if inc and not any(r.search(norm) for r in inc):
                return False
            return not any(r.search(norm) for r in exc)

        if respect_robots:
            rules = await self.robots(start)
            if rules.status == "unreachable":
                return {"success": False, "url": url, "error": (
                    f"robots.txt de {urlparse(start).netloc} no respondió ({rules.detail}). Según RFC 9309 "
                    "eso equivale a prohibir el rastreo: reintenta más tarde, usa scrape para páginas "
                    "sueltas o --ignore-robots solo si tienes permiso del sitio.")}
            if not rules.can_fetch(start):
                return {"success": False, "url": url, "error": "robots.txt prohíbe rastrear la URL inicial "
                        "(usa --ignore-robots solo si tienes permiso del sitio)."}

        seen: set[str] = {dedupe_key(start)}
        frontier: deque[tuple[str, int]] = deque([(start, 0)])
        if use_sitemap and max_depth >= 1:
            m = await self.map(url, limit=max_pages * 5, include_subdomains=include_subdomains,
                               respect_robots=respect_robots)
            for u in m.get("urls", []):
                k = dedupe_key(u)
                if k not in seen and in_scope(u) and await robots_ok(u):
                    seen.add(k)
                    frontier.append((u, 1))
        pages: list[dict] = []
        processed: set[str] = set()      # claves de las URLs finales ya guardadas
        counters = {"skipped_robots": 0, "duplicates": 0, "skipped_private": 0}
        timed_out = False
        out_path = Path(out_dir) if out_dir else None
        jsonl = None
        if out_path:
            out_path.mkdir(parents=True, exist_ok=True)
            jsonl = out_path / "index.jsonl"
            with contextlib.suppress(OSError):
                jsonl.write_text("", encoding="utf-8")

        async def wait_turn(u: str) -> None:
            """Respeta Crawl-delay: reserva el siguiente hueco libre del host y espera hasta él."""
            if not respect_robots:
                return
            d = (await self.robots(u)).crawl_delay
            if not d:
                return
            host = urlparse(u).netloc
            crawl_delays[host] = d
            now = loop.time()
            slot = max(now, next_slot.get(host, 0.0))
            next_slot[host] = slot + d
            if slot > now:
                await asyncio.sleep(slot - now)

        async def visit(u: str, depth: int) -> dict:
            if not self.is_cached(u, render_js, only_main_content):
                await wait_turn(u)
            res = await self.scrape(u, render_js=render_js, only_main_content=only_main_content)
            if delay and not res.get("cached"):
                await asyncio.sleep(delay)   # cortesía: el worker descansa antes de tomar otra URL
            return {**res, "url": res.get("url", u), "depth": depth}

        async def handle(res: dict) -> None:
            final = res.get("final_url") or res["url"]
            entry = {
                "url": res["url"], "depth": res["depth"], "success": res.get("success", False),
                "status": res.get("status"), "title": (res.get("metadata") or {}).get("title", ""),
            }
            if final != res["url"]:
                entry["final_url"] = final
            is_start = res["depth"] == 0 and dedupe_key(res["url"]) == dedupe_key(start)

            if res.get("success"):
                if is_start and not same_site(final, state["site"]):
                    # La URL inicial redirigió a otro host: ese es el sitio a recorrer
                    state["site"] = clean_url(final) or state["site"]
                elif not is_start and (not same_site(final, state["site"], include_subdomains)
                                       or not await robots_ok(final)):
                    entry.update(success=False, error=f"Redirigió fuera del alcance: {final}")
                    res = {**res, "success": False, "links": [], "external_links": []}

            if res.get("success"):
                fkey = dedupe_key(final)
                if fkey in processed:
                    counters["duplicates"] += 1
                    return              # otra URL ya redirigió a esta misma página
                processed.add(fkey)
                seen.add(fkey)
                canonical = (res.get("metadata") or {}).get("canonical")
                if canonical and same_site(canonical, state["site"], include_subdomains):
                    seen.add(dedupe_key(canonical))
                text = res.get("markdown", "")
                entry["chars"] = len(text)
                entry["tokens_estimated"] = await asyncio.to_thread(estimate_tokens, text)
                if out_path:
                    slug = re.sub(r"[^a-zA-Z0-9]+", "-", urlparse(final).path).strip("-") or "index"
                    fname = f"{len(pages):03d}-{slug[:60]}.md"
                    header = (f"---\nurl: {final}\n"
                              f"title: {json.dumps(entry['title'], ensure_ascii=False)}\n---\n\n")
                    try:
                        (out_path / fname).write_text(header + text, encoding="utf-8")
                        entry["file"] = str((out_path / fname).resolve())
                    except OSError as e:
                        entry["file_error"] = f"{type(e).__name__}: {e}"
                if page_chars:
                    entry["markdown"] = text[:window_end(text, 0, page_chars)]
                    entry["truncated"] = len(text) > len(entry["markdown"])
            elif "error" not in entry:
                entry["error"] = res.get("error")
            pages.append(entry)
            if jsonl:
                with contextlib.suppress(OSError):
                    with jsonl.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({k: v for k, v in entry.items() if k != "markdown"},
                                            ensure_ascii=False) + "\n")

            if res.get("success") and res["depth"] < max_depth:
                for link in res.get("links", []) + res.get("external_links", []):
                    k = dedupe_key(link)
                    if k in seen:
                        continue
                    seen.add(k)
                    if not in_scope(link):
                        continue
                    if await self.blocked_reason(link):     # host interno: ni su robots.txt se pide
                        counters["skipped_private"] += 1
                        continue
                    if await robots_ok(link):
                        frontier.append((link, res["depth"] + 1))
                    else:
                        counters["skipped_robots"] += 1

        def remaining() -> float | None:
            return None if not max_time else max_time - (loop.time() - t0)

        # Pool de workers: en cuanto termina una página se lanza la siguiente (sin esperar a
        # la más lenta de un lote). Como mucho `concurrency` descargas a la vez.
        conc = max(1, min(concurrency, MAX_CONCURRENCY))
        in_flight: dict[asyncio.Task, tuple[str, int]] = {}
        try:
            while True:
                left = remaining()
                if left is not None and left <= 0:
                    timed_out = True
                    break
                while frontier and len(in_flight) < conc and len(pages) + len(in_flight) < max_pages:
                    u, d = frontier.popleft()
                    in_flight[asyncio.create_task(visit(u, d))] = (u, d)
                if not in_flight:
                    break
                done, _ = await asyncio.wait(in_flight, timeout=left, return_when=asyncio.FIRST_COMPLETED)
                for t in [t for t in in_flight if t in done]:   # en orden de lanzamiento
                    u, d = in_flight.pop(t)
                    try:
                        res = t.result()
                    except Exception as e:  # noqa: BLE001
                        res = {"success": False, "url": u, "depth": d, "error": f"{type(e).__name__}: {e}"}
                    await handle(res)
        finally:
            if in_flight:
                for t in in_flight:
                    t.cancel()
                await asyncio.gather(*in_flight, return_exceptions=True)
                # Lo no terminado vuelve a la cola para contarse como pendiente
                frontier.extendleft(reversed(list(in_flight.values())))
        partial = timed_out and bool(frontier)
        skipped_robots, duplicates = counters["skipped_robots"], counters["duplicates"]

        ok = sum(1 for p in pages if p["success"])
        summary = {
            "success": ok > 0, "url": url, "pages_crawled": len(pages),
            "pages_failed": len(pages) - ok, "pending_urls": len(frontier),
            "skipped_by_robots": skipped_robots, "duplicates_skipped": duplicates,
            "skipped_private": counters["skipped_private"],
            "partial": partial, "elapsed_s": round(loop.time() - t0, 1),
        }
        if crawl_delays:
            summary["crawl_delay"] = max(crawl_delays.values())
        if concurrency > MAX_CONCURRENCY:
            summary["warning"] = (f"--concurrency {concurrency} se limitó a {MAX_CONCURRENCY} "
                                  "para no saturar el sitio.")
        if state["site"] != start:
            summary["redirected_to"] = state["site"]
        if not ok:
            first = pages[0].get("error") if pages else "no se visitó ninguna página"
            summary["error"] = f"No se pudo leer ninguna página. Primera: {first}"
        summary["pages"] = pages
        if out_path:
            with contextlib.suppress(OSError):
                (out_path / "index.json").write_text(
                    json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            summary["out_dir"] = str(out_path.resolve())
        return summary

    # ---------- Búsqueda ----------
    async def search(self, query: str, limit: int = 10, page: int = 1, provider: str | None = None,
                     site: str | None = None, scrape_results: int = 0, only_main_content: bool = True,
                     render_js: bool | None = None, page_chars: int = 2000, use_cache: bool = True) -> dict:
        """Busca en la web y devuelve título, URL y resumen de cada resultado. Con scrape_results=N
        además lee las N primeras páginas (los primeros page_chars caracteres de cada una).
        Nunca lanza excepciones."""
        query = " ".join((query or "").split())
        out: dict = {"success": False, "query": query}
        if not query:
            out["error"] = "La búsqueda está vacía."
            return out
        try:
            prov = search_provider(provider)
        except ValueError as e:
            out["error"] = str(e)
            return out
        limit = max(1, min(int(limit), MAX_SEARCH_RESULTS))
        page = max(1, int(page))
        q = f"{query} site:{site.strip()}" if site and site.strip() else query
        out.update(provider=prov, page=page)
        lang, region = _primary_lang(self.headers["Accept-Language"])
        endpoint = os.environ.get("SCRAPER_SEARXNG_URL", "") if prov == "searxng" else ""
        key = "search:" + json.dumps([prov, endpoint, q, page, limit, lang, region])

        res = self.cache.get(key) if use_cache else None
        if res is not None:
            out["cached"] = True
        else:
            try:
                res = await self._search_once(prov, q, page, limit, lang, region)
            except httpx.HTTPError as e:
                res = {"error": f"No se pudo consultar {prov}: {type(e).__name__}: {e}"}
            except ValueError:   # respuesta que no es JSON (p. ej. una página de error del proxy)
                res = {"error": f"{prov} no devolvió JSON válido; revisa la dirección o la clave configuradas."}
            if not res.get("error") and use_cache:
                self.cache.set(key, res)
        if res.get("error"):
            out["error"] = res["error"]
            if res.get("blocked"):
                out["blocked"] = True
            return out

        seen: set[str] = set()
        hits = []
        for h in res.get("results", []):
            k = dedupe_key(h["url"])
            if k not in seen:
                seen.add(k)
                hits.append({"position": len(hits) + 1, **h})
            if len(hits) >= limit:
                break
        out.update(success=True, results_total=len(hits))
        if res.get("more") and hits:
            out["next_page"] = page + 1
        warnings = [res["warning"]] if res.get("warning") else []
        if not hits:
            warnings.append("Sin resultados: prueba con otras palabras, sin --site o con otro --lang.")

        n = max(0, min(int(scrape_results), MAX_SEARCH_SCRAPE, len(hits)))
        if int(scrape_results) > MAX_SEARCH_SCRAPE:
            warnings.append(f"--scrape se limitó a {MAX_SEARCH_SCRAPE} páginas.")
        if n:
            sem = asyncio.Semaphore(3)

            async def read(hit: dict) -> None:
                async with sem:
                    r = await self.scrape(hit["url"], render_js=render_js,
                                          only_main_content=only_main_content, use_cache=use_cache)
                hit["final_url"] = r.get("final_url") or hit["url"]
                hit["method"] = r.get("method")
                if not r.get("success"):
                    hit["scrape_error"] = r.get("error") or "Error desconocido"
                    return
                text = r.get("markdown") or ""
                hit["markdown_chars"] = len(text)
                hit["truncated"] = page_chars > 0 and len(text) > page_chars
                hit["markdown"] = text[:page_chars] if page_chars > 0 else ""

            await asyncio.gather(*(read(h) for h in hits[:n]))
            out["pages_scraped"] = sum(1 for h in hits[:n] if "markdown" in h)
        if warnings:
            out["warning"] = " ".join(warnings)
        out["results"] = hits
        return out

    async def _search_once(self, prov: str, q: str, page: int, limit: int, lang: str, region: str) -> dict:
        """Una consulta al buscador: {"results": [...], "more": bool} o {"error": ...}. El buscador lo
        configura el usuario (no viene de una página), así que no pasa por el filtro anti-SSRF: una
        instancia SearXNG propia suele estar en localhost."""
        headers = {"User-Agent": self.headers["User-Agent"],
                   "Accept-Language": self.headers["Accept-Language"]}
        async with httpx.AsyncClient(timeout=self.timeout, headers=headers, follow_redirects=True,
                                     verify=_ssl_context()) as client:
            if prov == "searxng":
                base = os.environ.get("SCRAPER_SEARXNG_URL", "").strip().rstrip("/")
                if not base:
                    return {"error": "Falta SCRAPER_SEARXNG_URL con la dirección de la instancia SearXNG."}
                if base.endswith("/search"):
                    base = base[: -len("/search")]
                params = {"q": q, "format": "json", "pageno": page}
                if lang:
                    params["language"] = f"{lang}-{region}" if region else lang
                r = await client.get(base + "/search", params=params, headers={"Accept": "application/json"})
                if r.status_code == 403:
                    return {"error": "La instancia SearXNG no permite format=json: actívalo en settings.yml "
                                     "(search: formats: [html, json]) o usa otra instancia."}
                if r.status_code == 429:
                    return {"error": "La instancia SearXNG limitó las peticiones (429); espera o usa otra."}
                r.raise_for_status()
                hits = parse_searxng(r.json())
                return {"results": hits, "more": bool(hits)}

            if prov == "brave":
                api_key = os.environ.get("BRAVE_API_KEY", "").strip()
                if not api_key:
                    return {"error": "Falta BRAVE_API_KEY con la clave de la API de Brave Search."}
                if page > 10:
                    return {"error": "La API de Brave Search solo da hasta 10 páginas de resultados."}
                params = {"q": q, "count": min(limit, 20), "offset": page - 1}
                if lang:
                    params["search_lang"] = lang
                if region:
                    params["country"] = region
                hdrs = {"Accept": "application/json", "X-Subscription-Token": api_key}
                r = await client.get(BRAVE_ENDPOINT, params=params, headers=hdrs)
                if r.status_code == 422 and (lang or region):   # idioma o país no admitidos
                    params.pop("search_lang", None)
                    params.pop("country", None)
                    r = await client.get(BRAVE_ENDPOINT, params=params, headers=hdrs)
                if r.status_code in (401, 403):
                    return {"error": "Brave rechazó la clave (BRAVE_API_KEY no válida o sin permisos)."}
                if r.status_code == 429:
                    return {"error": "Se alcanzó el límite de la API de Brave Search (429); espera o revisa tu plan."}
                r.raise_for_status()
                hits, more = parse_brave(r.json())
                out = {"results": hits, "more": more and page < 10}
                if limit > 20:
                    out["warning"] = "Brave devuelve como máximo 20 resultados por página; usa --page."
                return out

            # DuckDuckGo (versión HTML, sin JavaScript): sin clave, pero bloquea clientes automáticos a menudo
            if page > 1:
                return {"error": "Con DuckDuckGo solo está disponible la primera página. " + SEARCH_SETUP_HINT}
            data = {"q": q, "kl": f"{region.lower()}-{lang}" if lang and region else "wt-wt"}
            r = await client.post(DUCKDUCKGO_ENDPOINT, data=data,
                                  headers={"Referer": "https://html.duckduckgo.com/"})
            if r.status_code >= 400 and r.status_code != 403:
                r.raise_for_status()
            hits, challenged = parse_duckduckgo(r.text)
            if challenged or r.status_code == 403:
                return {"error": "DuckDuckGo respondió con una verificación anti-bots en lugar de resultados "
                                 "(suele bloquear a clientes automáticos). " + SEARCH_SETUP_HINT,
                        "blocked": True}
            return {"results": hits, "more": False}

    # ---------- Lugares y negocios ----------
    async def places(self, query: str, near: str | None = None, limit: int = 20, provider: str | None = None,
                     radius_m: int | None = None, bbox: str | None = None, tags: list[str] | None = None,
                     emails: bool = False, use_cache: bool = True, area: str | None = None,
                     details: bool = False, max_time: float | None = None, estado: str | None = None,
                     keep_all: bool = False, synonyms: bool = True, resume: bool = False,
                     compare: str | None = None, verify_emails: bool = False,
                     municipio: str | list[str] | None = None) -> dict:
        """Negocios y lugares por categoría o nombre cerca de un sitio, en una ciudad (area) o en un
        estado de México entero (estado). Si el giro es conocido se buscan también sus sinónimos y se
        quitan los resultados que no son del giro (keep_all=True los deja marcados con relevant=false).
        Con emails=True visita la web de cada uno para buscar correos, redes sociales y WhatsApp.
        resume=True continúa un recorrido de Google Maps que se cortó; compare=archivo marca los
        nuevos frente a una lista guardada antes y devuelve los que ya no aparecen. estado puede ser una
        lista (se busca uno tras otro) y municipio limita el estado a uno o varios municipios.
        Nunca lanza excepciones."""
        estados = [e for e in (" ".join(x.split()) for x in ([estado] if isinstance(estado, str) else estado or [])) if e]
        municipios = [m for m in (" ".join(x.split()) for x in ([municipio] if isinstance(municipio, str)
                                                                  else municipio or [])) if m]
        if len(estados) > 1:
            if municipios:
                return {"success": False, "query": query,
                        "error": "--municipio va con un solo --estado (el estado al que pertenecen)."}
            return await self._places_states(query, estados, limit, provider, tags, emails, use_cache, details,
                                             max_time, keep_all, synonyms, resume, compare, verify_emails)
        estado = estados[0] if estados else None
        query = " ".join((query or "").split())
        near = " ".join((near or "").split()) or None
        area = " ".join((area or "").split()) or None
        estado = " ".join((estado or "").split()) or None
        tags = [t for t in (tags or []) if t.strip()]
        out: dict = {"success": False, "query": query}
        if near:
            out["near"] = near
        if area:
            out["area"] = area
        if not query and not tags:
            out["error"] = "Indica qué buscar (p. ej. \"cafeterías\") o una etiqueta con --tag."
            return out
        previous = None
        if compare:
            try:
                previous = load_places_file(compare)
            except (OSError, ValueError) as e:
                out["error"] = f"No se pudo leer la lista anterior {compare}: {e}"
                return out
        try:
            prov = places_provider(provider)
            box = parse_bbox(bbox) if bbox else None
            tag_filters = [parse_osm_tag(t) for t in tags]
        except ValueError as e:
            out["error"] = str(e)
            return out
        if radius_m is not None and not 1 <= int(radius_m) <= MAX_PLACES_RADIUS:
            out["error"] = f"El radio debe estar entre 1 y {MAX_PLACES_RADIUS} metros."
            return out
        if box and radius_m is not None:
            out["error"] = "Usa --radius o --bbox, no ambos."
            return out
        if area and (near or box or radius_m is not None):
            out["error"] = "--area ya define la zona: no la combines con --near, --bbox ni --radius."
            return out
        state = polygon = None
        if estado:
            if area or near or box or radius_m is not None:
                out["error"] = "--estado ya define la zona: no lo combines con --area, --near, --bbox ni --radius."
                return out
            state = mx_state(estado)
            if not state:
                out["error"] = (f"No reconozco el estado «{estado}». --estado es para los 32 estados de México "
                                "(p. ej. \"Aguascalientes\", \"Nuevo León\", \"CDMX\"); para otra zona usa --area.")
                return out
            out["estado"] = state[1]
            try:
                geo = await self.geocode(f"{state[1]}, México", use_cache, state=True)
            except httpx.HTTPError as e:
                geo = None
                if prov != "denue":
                    out["error"] = f"No se pudo ubicar «{state[1]}»: {type(e).__name__}: {e}"
                    return out
            if geo and geo.get("bbox"):
                box = tuple(geo["bbox"])
                polygon = geo.get("polygon")
            elif prov != "denue":
                out["error"] = f"No encontré el contorno de «{state[1]}» en OpenStreetMap; usa --area o --bbox."
                return out
        mun_names: set[str] = set()
        if municipios:
            if not state:
                out["error"] = "--municipio necesita --estado (p. ej. --estado Aguascalientes --municipio \"Jesús María\")."
                return out
            polys, boxes, names = [], [], []
            for m in municipios:
                geo = None
                try:
                    for q in (f"Municipio de {m}, {state[1]}, México", f"{m}, {state[1]}, México"):
                        geo = await self.geocode(q, use_cache, municipio=True)
                        if geo and _fold(state[1].split()[0]) in _fold(geo.get("name") or ""):
                            break
                        geo = None
                except httpx.HTTPError as e:
                    out["error"] = f"No se pudo ubicar el municipio «{m}»: {type(e).__name__}: {e}"
                    return out
                if not geo or not geo.get("bbox"):
                    out["error"] = (f"No encontré el municipio «{m}» en {state[1]} en OpenStreetMap; revisa el "
                                    "nombre (p. ej. \"Jesús María\") o usa --area.")
                    return out
                polys += _polygons(geo["polygon"])
                boxes.append(geo["bbox"])
                names.append(geo["short_name"])
            polygon = {"type": "MultiPolygon", "coordinates": polys}
            box = (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))
            mun_names = {_fold(n) for n in names}
            out["municipios"] = names
        if area:          # la ciudad o colonia entera: su rectángulo según OpenStreetMap
            try:
                geo = await self.geocode(area, use_cache)
            except httpx.HTTPError as e:
                out["error"] = f"No se pudo ubicar «{area}»: {type(e).__name__}: {e}"
                return out
            if not geo or not geo.get("bbox"):
                out["error"] = (f"No encontré «{area}»; escribe ciudad, estado y país "
                                "(p. ej. \"Aguascalientes, México\") o usa --bbox.")
                return out
            box = tuple(geo["bbox"])
        auto = not (provider or os.environ.get("SCRAPER_PLACES_PROVIDER"))
        if prov in ("osm", "denue", "gmaps", "todas") and not near and not box and not state:
            src = {"osm": "OpenStreetMap", "denue": "el DENUE", "gmaps": "Google Maps"}.get(prov, "todas las fuentes")
            out["error"] = f"Con {src} indica dónde buscar: --near \"Ciudad, Estado\", --area o --bbox."
            return out
        if prov in ("gmaps", "todas") and not query:
            out["error"] = "Con Google Maps hace falta texto de búsqueda (--tag es solo para OpenStreetMap)."
            return out
        warnings = []
        if tags and prov == "denue" and not query:
            if auto:
                prov = "osm"
            else:
                out["error"] = "--tag es solo para OpenStreetMap; con el DENUE escribe qué buscar."
                return out
        if tags and prov in ("google", "denue", "gmaps"):
            warnings.append(f"--tag solo aplica a OpenStreetMap; se ignoró con {prov}.")
        if prov == "google" and not query:
            out["error"] = "Con Google Places hace falta texto de búsqueda (--tag es solo para OpenStreetMap)."
            return out
        cap = {"google": MAX_PLACES_GOOGLE, "denue": MAX_PLACES_DENUE, "gmaps": MAX_PLACES_GMAPS,
               "todas": MAX_PLACES_ALL}.get(prov, MAX_PLACES_OSM)
        if int(limit) > cap:
            warnings.append(f"--limit se redujo a {cap}, el máximo con {prov}.")
        limit = max(1, min(int(limit), cap))
        out["provider"] = prov
        lang, region = _primary_lang(self.headers["Accept-Language"])
        endpoints = [os.environ.get("SCRAPER_NOMINATIM_URL", ""), os.environ.get("SCRAPER_OVERPASS_URL", "")]
        topic = place_topic(query) if query else None
        queries = topic_queries(query, topic if synonyms else None)
        if state and max_time is None:
            max_time = GMAPS_MAX_SECONDS_STATE
        key = "places:" + json.dumps([prov, auto, endpoints, query, near, limit, radius_m, box, tag_filters, lang, region,
                                      details if prov in ("gmaps", "todas") else False, state, synonyms, 2])

        res = self.cache.get(key) if use_cache and not resume else None
        if res is not None:
            out["cached"] = True
        else:
            try:
                if prov == "google":
                    res = await self._places_google(query, near, limit, radius_m, box, lang, region, use_cache)
                elif prov == "gmaps":
                    res = await self._places_gmaps(query, near, radius_m, box, limit, details, use_cache,
                                                   max_time, queries, polygon, resume)
                elif prov == "todas":
                    res = await self._places_all(query, near, radius_m, box, limit, tag_filters, lang,
                                                 region, details, use_cache, max_time, topic, queries, polygon,
                                                 state, synonyms, resume)
                elif prov == "denue":
                    res = await self._places_denue(query, near, radius_m, box, use_cache, topic, state, synonyms)
                    if res.get("outside_mexico") and auto:
                        prov = "osm"
                        res = await self._places_osm(query, near, min(limit, MAX_PLACES_OSM), radius_m, box,
                                                     tag_filters, lang, use_cache)
                        res["warning"] = " ".join(x for x in (
                            "El lugar está fuera de México (el DENUE solo cubre México); se usó OpenStreetMap.",
                            res.get("warning")) if x)
                    elif res.get("outside_mexico"):
                        res = {"error": "El DENUE solo tiene negocios de México; usa --provider osm."}
                else:
                    res = await self._places_osm(query, near, limit, radius_m, box, tag_filters, lang, use_cache)
                out["provider"] = prov
            except httpx.HTTPError as e:
                res = {"error": f"No se pudo consultar {prov}: {type(e).__name__}: {e}"}
            except ValueError:
                res = {"error": f"{prov} no devolvió JSON válido; inténtalo de nuevo en un momento."}
            res.setdefault("provider", prov)
            if not res.get("error") and not res.get("partial") and use_cache:
                self.cache.set(key, res)
        if res.get("error"):
            out["error"] = res["error"]
            return out

        found = res.get("places", [])
        if mun_names:        # el DENUE trae el estado entero: se queda lo de esos municipios
            found = [p for p in found if in_polygon(p["lat"], p["lon"], polygon)
                     or _fold(p.get("municipio") or "") in mun_names]
        elif polygon:        # el rectángulo del estado incluye pedazos de los vecinos (el DENUE ya viene por estado)
            found = [p for p in found if "denue" in (p.get("sources") or [res.get("provider", prov)])
                     or in_polygon(p["lat"], p["lon"], polygon)]
        if topic:
            found = [{**p, "relevant": place_relevant(p, topic, res.get("provider", prov))} for p in found]
            off = [p for p in found if not p["relevant"]]
            if off and not keep_all:
                found = [p for p in found if p["relevant"]]
                for p in found:
                    p.pop("relevant", None)
                cats = Counter(p.get("category") or "sin categoría" for p in off).most_common(4)
                out["filtered_out"] = len(off)
                warnings.append(f"Quité {len(off)} resultados que no parecen ser {topic['name']} ("
                                + ", ".join(f"{c}: {n}" for c, n in cats)
                                + "). Usa --keep-all para conservarlos marcados con relevant=false.")
            elif not keep_all:
                for p in found:
                    p.pop("relevant", None)
            out["topic"] = topic["name"]
        places = [{"position": i + 1, **p} for i, p in enumerate(found[:limit])]
        if len(found) > limit:
            warnings.append(f"Hay {len(found)} resultados; se devuelven {limit} (sube --limit para ver más).")
        for k in ("center", "radius_m", "bbox", "tiles", "searches", "sources", "partial", "blocked", "resumed"):
            if res.get(k) is not None:
                out[k] = res[k]
        if res.get("provider"):          # resultado de caché tras un cambio automático de fuente
            out["provider"] = res["provider"]
        if out["provider"] == "osm":
            out["attribution"] = OSM_ATTRIBUTION
        elif out["provider"] == "denue":
            out["attribution"] = DENUE_ATTRIBUTION
        elif out["provider"] == "gmaps":
            out["attribution"] = GMAPS_ATTRIBUTION
        elif out["provider"] == "todas":
            out["attribution"] = " ".join(
                {"denue": DENUE_ATTRIBUTION + ".", "osm": OSM_ATTRIBUTION, "gmaps": GMAPS_ATTRIBUTION,
                 "google": ""}.get(s, "") for s in res.get("sources") or []).strip()
        if res.get("warning"):
            warnings.append(res["warning"])
        if not places:
            warnings.append("Sin resultados: prueba otra palabra, un radio mayor (--radius) o una etiqueta "
                            "de OSM (--tag amenity=...).")
        for p in places:
            tidy_place(p)
        topic_name = topic["name"] if topic else None
        for p in places:
            spec = find_specialties(" ".join([p.get("name") or "", p.get("category") or "", p.get("legal_name") or "",
                                              *(p.get("other_names") or [])]), topic_name)
            if spec:
                p["specialty"] = spec
        await self._enrich_places(out, places, warnings, emails, verify_emails, use_cache, topic_name,
                                  previous, compare, res.get("sources") or [out.get("provider")],
                                  bool(res.get("partial") or res.get("blocked") or len(found) > limit))
        return out

    async def _places_states(self, query, estados, limit, provider, tags, emails, use_cache, details, max_time,
                             keep_all, synonyms, resume, compare, verify_emails) -> dict:
        """--estado repetido: un estado tras otro con las mismas opciones; la lista final los junta."""
        out: dict = {"success": False, "query": query}
        previous = None
        if compare:
            try:
                previous = load_places_file(compare)
            except (OSError, ValueError) as e:
                out["error"] = f"No se pudo leer la lista anterior {compare}: {e}"
                return out
        parts, warnings, done = [], [], []
        for i, e in enumerate(estados):
            o = await self.places(query, limit=limit, provider=provider, tags=tags, use_cache=use_cache,
                                  details=details, max_time=max_time, estado=e, keep_all=keep_all,
                                  synonyms=synonyms, resume=resume)
            if not o.get("success"):
                out["error"] = f"{e}: {o.get('error')}"
                return out
            parts.append(o)
            done.append(o["estado"])
            if o.get("warning"):
                warnings.append(f"{o['estado']}: {o['warning']}")
            if o.get("blocked"):
                left = estados[i + 1:]
                if left:
                    warnings.append("Google Maps bloqueó la búsqueda: no se buscó en " + ", ".join(left)
                                    + ". Espera y repite con --resume.")
                break
        places = [p for o in parts for p in o["places"]]
        for i, p in enumerate(places, 1):
            p["position"] = i
        out["estados"] = done
        out["by_state"] = {o["estado"]: o["results_total"] for o in parts}
        for k in ("provider", "topic", "attribution"):
            if parts[0].get(k):
                out[k] = parts[0][k]
        sources = list(dict.fromkeys(x for o in parts for x in o.get("sources") or []))
        if sources:
            out["sources"] = sources
        if any(o.get("searches") for o in parts):
            out["searches"] = sum(o.get("searches") or 0 for o in parts)
        if any(o.get("partial") for o in parts) or len(done) < len(estados):
            out["partial"] = True
        if any(o.get("blocked") for o in parts):
            out["blocked"] = next(o["blocked"] for o in parts if o.get("blocked"))
        await self._enrich_places(out, places, warnings, emails, verify_emails, use_cache,
                                  next((t["name"] for t in PLACE_TOPICS if t["name"] == out.get("topic")), None),
                                  previous, compare, sources or [out.get("provider")], bool(out.get("partial")))
        return out

    async def _enrich_places(self, out: dict, places: list[dict], warnings: list[str], emails: bool,
                             verify_emails: bool, use_cache: bool, topic_name: str | None, previous: list | None,
                             compare: str | None, used_sources: list[str], incomplete: bool) -> None:
        """Correos y redes (emails), revisión de dominios de correo, calificación de contacto y
        comparación con una lista anterior. Completa out (success, results_total, places, warning)."""
        if emails and places:
            await self._find_emails(places, use_cache, topic_name)
            webs = Counter(p["website_status"].split(":")[0] for p in places if p.get("website_status"))
            if webs:
                out["websites"] = dict(webs)
            out["social_found"] = sum(1 for p in places if p.get("facebook") or p.get("instagram") or p.get("social"))
            out["whatsapp_found"] = sum(1 for p in places if p.get("whatsapp"))
        if (emails or verify_emails) and any(p.get("emails") for p in places):
            check = await self._check_email_domains(places, use_cache)
            if check:
                out["emails_invalid"] = check["invalid"]
                if check.get("warning"):
                    warnings.append(check["warning"])
        if emails:
            out["emails_found"] = sum(1 for p in places if p.get("emails"))
        for p in places:
            if p.get("emails"):
                p["email_type"] = email_type(p["emails"][0])
            p["contact_score"] = contact_score(p)
        if previous is not None:
            gone = compare_places(places, previous)
            out["compare"] = {"file": str(Path(compare).resolve()), "previous": len(previous),
                              "new": sum(1 for p in places if p["change"] == "nuevo"),
                              "unchanged": sum(1 for p in places if p["change"] == "sin cambio"),
                              "gone": len(gone)}
            out["gone"] = gone
            used = set(used_sources)
            missing = sorted({x for q in previous for x in (q.get("sources") or [])} - used)
            if missing:
                warnings.append("La lista anterior traía fuentes que esta búsqueda no usó (" + ", ".join(missing)
                                + "): sus lugares salen como «ya no aparece» aunque sigan existiendo.")
            if incomplete:
                warnings.append("La búsqueda quedó incompleta o recortada por --limit: algunos «ya no aparece» "
                                "pueden seguir existiendo.")
        out.update(success=True, results_total=len(places))
        if warnings:
            out["warning"] = " ".join(warnings)
        out["places"] = places

    def _tool_client(self, timeout: float | None = None) -> httpx.AsyncClient:
        """Cliente para servicios que configura el usuario (Nominatim, Overpass, Google): no pasa por
        el filtro anti-SSRF y se identifica como la herramienta, como piden sus políticas de uso."""
        return httpx.AsyncClient(timeout=timeout or self.timeout, follow_redirects=True, verify=_ssl_context(),
                                 headers={"User-Agent": TOOL_USER_AGENT,
                                          "Accept-Language": self.headers["Accept-Language"]})

    async def geocode(self, place: str, use_cache: bool = True, state: bool = False,
                      municipio: bool = False) -> dict | None:
        """Coordenadas de un lugar con Nominatim (OpenStreetMap): {lat, lon, name, bbox} o None.
        Con state=True busca solo estados y con municipio=True solo límites municipales (o alcaldías);
        en los dos casos añade su contorno simplificado (polygon, GeoJSON)."""
        endpoint = os.environ.get("SCRAPER_NOMINATIM_URL", "").strip() or NOMINATIM_ENDPOINT
        kind = ["state"] if state else ["municipio"] if municipio else []
        key = "geocode2:" + json.dumps([endpoint, place, self.headers["Accept-Language"]] + kind)
        if use_cache and (hit := self.cache.get(key)) is not None:
            return hit.get("result")
        lang, _ = _primary_lang(self.headers["Accept-Language"])
        params = {"q": place, "format": "jsonv2", "limit": 1}
        if state:
            params.update(featureType="state", polygon_geojson=1, polygon_threshold=0.003)
        elif municipio:
            params.update(limit=5, polygon_geojson=1, polygon_threshold=0.001)
        if lang:
            params["accept-language"] = lang
        async with self._tool_client() as client:
            r = await client.get(endpoint, params=params)
            if r.status_code in (403, 429):
                raise httpx.HTTPStatusError(
                    f"Nominatim rechazó la petición (HTTP {r.status_code}); espera un momento.",
                    request=r.request, response=r)
            r.raise_for_status()
            data = r.json()
        result = None
        if municipio and isinstance(data, list):
            data = [d for d in data if d.get("category") == "boundary" and _polygons(d.get("geojson"))
                    and d.get("addresstype") in ("county", "municipality", "borough", "city_district", "city")]
        if isinstance(data, list) and data:
            d = data[0]
            result = {"lat": float(d["lat"]), "lon": float(d["lon"]), "name": d.get("display_name")}
            try:          # Nominatim: [sur, norte, oeste, este]
                s, n, w, e = (float(x) for x in d.get("boundingbox") or ())
                if s < n and w < e:
                    result["bbox"] = [s, w, n, e]
            except (TypeError, ValueError):
                pass
            if (state or municipio) and _polygons(d.get("geojson")):
                result["polygon"] = d["geojson"]
            if municipio:
                result["short_name"] = re.sub(r"^(?:municipio|alcald[ií]a|delegaci[oó]n) de\s+", "",
                                              d.get("name") or place.split(",")[0], flags=re.I)
        if use_cache:
            self.cache.set(key, {"result": result})
        return result

    async def _places_osm(self, query, near, limit, radius_m, box, tag_filters, lang, use_cache) -> dict:
        center = None
        res: dict = {}
        if near:
            geo = await self.geocode(near, use_cache)
            if not geo:
                return {"error": f"No encontré «{near}» en OpenStreetMap; escribe ciudad, estado y país "
                                 "(p. ej. \"Aguascalientes, México\") o usa --bbox."}
            center = (geo["lat"], geo["lon"])
            res["center"] = {"lat": geo["lat"], "lon": geo["lon"], "name": geo.get("name")}
        if box:
            area = "({:.6f},{:.6f},{:.6f},{:.6f})".format(*box)
            res["bbox"] = list(box)
            if not center:
                center = ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)
        else:
            radius = int(radius_m or DEFAULT_PLACES_RADIUS)
            area = f"(around:{radius},{center[0]:.6f},{center[1]:.6f})"
            res["radius_m"] = radius
        filters, name_re = osm_filters(query)
        filters += [f for f in tag_filters if f not in filters]
        if not filters and not name_re:
            return {"error": "No entendí qué buscar; usa palabras como \"farmacias\" o --tag amenity=pharmacy."}
        ql = build_overpass_query(filters, name_re, area, min(max(limit * 5, 100), 1000))
        custom = os.environ.get("SCRAPER_OVERPASS_URL", "").strip()
        endpoints = (custom,) if custom else OVERPASS_ENDPOINTS
        data, failures = None, []
        # Las instancias públicas a veces tardan 30-40 s en una búsqueda por nombre: margen amplio
        async with self._tool_client(timeout=max(self.timeout, OVERPASS_TIMEOUT + 15)) as client:
            for endpoint in endpoints:
                host = urlparse(endpoint).hostname or endpoint
                try:
                    r = await client.post(endpoint, data={"data": ql})
                except httpx.TimeoutException:
                    failures.append(f"{host}: tiempo agotado")
                    continue
                except httpx.TransportError as e:
                    failures.append(f"{host}: {type(e).__name__}")
                    continue
                if r.status_code == 400:
                    return {"error": "Overpass rechazó la consulta (HTTP 400); revisa las etiquetas de --tag."}
                if r.status_code != 200:
                    failures.append(f"{host}: HTTP {r.status_code}")
                    continue
                if "json" not in r.headers.get("content-type", ""):
                    m = re.search(r"Error</strong>:\s*(.*?)</p>", r.text, re.S)
                    failures.append(f"{host}: " + (_strip_tags(m.group(1)).strip()[:120] if m else "no devolvió JSON"))
                    continue
                d = r.json()
                remark = (d.get("remark") or "").lower()
                if "runtime error" in remark or "timed out" in remark:
                    failures.append(f"{host}: {d['remark'].strip()[:120]}")
                    continue
                data = d
                break
        if data is None:
            return {"error": "Ninguna instancia de Overpass respondió (" + "; ".join(failures) + "). "
                             "Suelen estar saturadas un rato: repite en unos minutos o usa un radio menor."}
        res["places"] = parse_overpass(data, center)
        if name_re and not tag_filters:
            res["warning"] = ("No reconocí la categoría; busqué negocios cuyo nombre contiene esas palabras. "
                              "Para una categoría exacta usa --tag (p. ej. --tag shop=car_repair).")
        return res

    async def _places_denue(self, query, near, radius_m, box, use_cache, topic=None, state=None,
                            synonyms=True) -> dict:
        """Búsqueda en el DENUE del INEGI (API oficial y gratuita, requiere INEGI_DENUE_TOKEN). La API
        solo busca hasta 5 km alrededor de un punto: las zonas mayores se dividen en partes. Con
        state=(clave, nombre) consulta el estado entero por actividad SCIAN o por palabra."""
        token = os.environ.get("INEGI_DENUE_TOKEN", "").strip()
        if not token:
            return {"error": "Falta INEGI_DENUE_TOKEN con el token gratuito de la API del DENUE "
                             "(se pide en inegi.org.mx/servicios/api_denue.html)."}
        if state:
            return await self._denue_state(query, box, token, topic, state)
        res: dict = {}
        if box:
            s, w, n, e = box
            center = ((s + n) / 2, (w + e) / 2)
            res["bbox"] = list(box)
            half_diag = haversine_m(s, w, n, e) / 2
            if half_diag <= MAX_DENUE_RADIUS:
                queries = [(center, int(half_diag) + 1)]
            else:
                queries = [(pt, MAX_DENUE_RADIUS) for pt in denue_tiles(box)]
        else:
            geo = await self.geocode(near, use_cache)
            if not geo:
                return {"error": f"No encontré «{near}»; escribe ciudad, estado y país "
                                 "(p. ej. \"Aguascalientes, México\") o usa --bbox."}
            center = (geo["lat"], geo["lon"])
            radius = int(radius_m or MAX_DENUE_RADIUS)
            res.update(center={"lat": geo["lat"], "lon": geo["lon"], "name": geo.get("name")}, radius_m=radius)
            if radius <= MAX_DENUE_RADIUS:
                queries = [(center, radius)]
            else:
                queries = [(pt, MAX_DENUE_RADIUS) for pt in denue_tiles(circle_box(*center, radius))]
        if not in_mexico(*center):
            return {"outside_mexico": True}
        if len(queries) > MAX_DENUE_TILES:
            return {"error": f"La zona es demasiado grande para el DENUE: harían falta {len(queries)} búsquedas "
                             f"de 5 km y el máximo es {MAX_DENUE_TILES}. Usa una zona más chica (--radius, "
                             "--bbox o --area con una ciudad en vez de un estado)."}
        conds = denue_conditions(query)
        if not conds:
            return {"error": "Escribe qué buscar (p. ej. \"abogados\" o el nombre del negocio)."}
        if topic and synonyms:          # otras palabras del giro; lo ajeno se descarta luego por clave SCIAN
            conds += [w for w in topic["denue"] if _fold(w) not in (_fold(c) for c in conds)]
        if len(queries) > 1:
            res["tiles"] = len(queries)

        sem = asyncio.Semaphore(DENUE_CONCURRENCY)
        async with self._tool_client(timeout=max(self.timeout, 30.0)) as client:
            async def one(pt, radius, cond):
                async with sem:
                    return await self._denue_request(client, cond, pt, radius, token)
            results = await asyncio.gather(*(one(pt, r, c) for pt, r in queries for c in conds))
        merged: dict[str, dict] = {}
        for rows in results:
            if isinstance(rows, dict):          # error
                return rows
            for p in parse_denue(rows, center):
                merged.setdefault(p.get("id") or f"{p['name']}|{p['lat']}|{p['lon']}", p)
        places = list(merged.values())
        if box:
            s, w, n, e = box
            places = [p for p in places if s <= p["lat"] <= n and w <= p["lon"] <= e]
        else:
            places = [p for p in places if p.get("distance_m", 0) <= res["radius_m"]]
        res["places"] = sorted(places, key=lambda p: p.get("distance_m", 0))
        notes = []
        if len(conds) > 1:
            notes.append(f"Busqué «{conds[0].replace(',', ' ')}» y también "
                         + ", ".join(f"«{c.replace(',', ' ')}»" for c in conds[1:])
                         + ", que es como el DENUE nombra esa actividad.")
        if len(queries) > 1:
            notes.append(f"El DENUE busca hasta 5 km por consulta: dividí la zona en {len(queries)} partes "
                         "y junté los resultados sin repetidos.")
        if notes:
            res["warning"] = " ".join(notes)
        return res

    async def _denue_state(self, query, box, token, topic, state) -> dict:
        """El estado entero: por clase/rama SCIAN si el giro es conocido (BuscarAreaAct) o por palabra
        (BuscarEntidad), en páginas de 5000 filas."""
        code, name = state
        res: dict = {"state": name}
        center = None
        if box:
            res["bbox"] = list(box)
            center = ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)
        paths = []
        if topic:
            for sc in topic["scian"]:
                slots = {2: 0, 3: 1, 4: 2, 6: 3}[len(sc)]
                act = ["0", "0", "0", "0"]
                act[slots] = sc
                paths.append(lambda a, b, act=act: f"BuscarAreaAct/{code}/0/0/0/0/{'/'.join(act)}/0/{a}/{b}/0")
        else:
            for cond in denue_conditions(query):
                paths.append(lambda a, b, cond=cond: f"BuscarEntidad/{quote(cond, safe=',')}/{code}/{a}/{b}")
        if not paths:
            return {"error": "Escribe qué buscar (p. ej. \"abogados\" o el nombre del negocio)."}
        sem = asyncio.Semaphore(DENUE_CONCURRENCY)
        async with self._tool_client(timeout=max(self.timeout, 60.0)) as client:
            async def pages(path):
                rows, start = [], 1
                while len(rows) < MAX_PLACES_ALL:
                    async with sem:
                        part = await self._denue_get(
                            client, f"{DENUE_BASE}/{path(start, start + DENUE_PAGE - 1)}/{quote(token, safe='')}")
                    if isinstance(part, dict):
                        return part
                    rows += part
                    if len(part) < DENUE_PAGE:
                        break
                    start += DENUE_PAGE
                return rows
            results = await asyncio.gather(*(pages(pth) for pth in paths))
        merged: dict[str, dict] = {}
        for rows in results:
            if isinstance(rows, dict):
                return rows
            for p in parse_denue(rows, center):
                merged.setdefault(p.get("id") or f"{p['name']}|{p['lat']}|{p['lon']}", p)
        res["places"] = sorted(merged.values(), key=lambda p: p.get("distance_m", 0))
        res["warning"] = (f"Consulté el DENUE de todo {name} por actividad SCIAN "
                          f"({', '.join(topic['scian'])}: {topic['name']})." if topic else
                          f"Consulté el DENUE de todo {name} por la palabra «{query}» (giro no reconocido: "
                          "busca en el nombre y la actividad).")
        return res

    async def _denue_request(self, client, cond, pt, radius, token) -> list | dict:
        """Una consulta al DENUE: lista de filas, o {"error": ...}."""
        url = (f"{DENUE_ENDPOINT}/{quote(cond, safe=',')}/{pt[0]:.6f},{pt[1]:.6f}/"
               f"{int(radius)}/{quote(token, safe='')}")
        return await self._denue_get(client, url)

    async def _denue_get(self, client, url) -> list | dict:
        r = await client.get(url, headers={"Accept": "application/json"})
        body = r.text.strip()
        if "no autorizado" in body[:200].lower() or r.status_code in (401, 403):
            return {"error": "El INEGI rechazó el token: revisa INEGI_DENUE_TOKEN "
                             "(se pide gratis en inegi.org.mx/servicios/api_denue.html)."}
        if r.status_code == 429:
            return {"error": "El DENUE limitó las peticiones (429); espera un momento."}
        r.raise_for_status()
        if body.startswith('"'):        # el DENUE a veces manda el JSON dentro de una cadena JSON
            try:
                inner = json.loads(body)
            except ValueError:
                inner = None
            if isinstance(inner, str):
                body = inner.strip()
        if not body or body in ("[]", "null") or body.lower().startswith("no hay resultados"):
            return []
        if not body.startswith(("[", "{")):
            if "captcha" in body.lower() or "bot" in body.lower():
                return {"error": "El sitio del INEGI respondió con una verificación anti-bots en lugar "
                                 "de datos; espera un rato y repite.", "blocked": True}
            return {"error": f"El DENUE respondió algo inesperado: {body[:150]}"}
        data = json.loads(body)
        return data if isinstance(data, list) else []

    async def _places_gmaps(self, query, near, radius_m, box, limit, details, use_cache, max_time=None,
                            queries=None, polygon=None, resume=False) -> dict:
        """Google Maps leído con el navegador, como lo vería una persona. La lista de una búsqueda
        llega como mucho a ~120 lugares, así que si se llena la zona se divide en cuatro y se repite.
        queries: varias búsquedas (sinónimos) que se recorren a la vez; polygon: contorno del estado
        (las zonas que quedan fuera no se buscan)."""
        queries = list(queries or [query])
        res: dict = {}
        circle = None
        if box:
            area = tuple(box)
            center = ((area[0] + area[2]) / 2, (area[1] + area[3]) / 2)
            res["bbox"] = list(box)
        else:
            geo = await self.geocode(near, use_cache)
            if not geo:
                return {"error": f"No encontré «{near}»; escribe ciudad, estado y país "
                                 "(p. ej. \"Aguascalientes, México\") o usa --bbox."}
            center = (geo["lat"], geo["lon"])
            radius = int(radius_m or DEFAULT_PLACES_RADIUS)
            circle = (center, radius)
            area = circle_box(*center, radius)
            res.update(center={"lat": geo["lat"], "lon": geo["lon"], "name": geo.get("name")}, radius_m=radius)
        hl = (self.locale or "es").split("-")[0]
        deadline = time.monotonic() + float(max_time or GMAPS_MAX_SECONDS)
        found: dict[str, dict] = {}
        state = {"searches": 0, "blocked": None, "partial": False, "errors": []}
        ckpt_key = json.dumps(["gmaps", queries, [round(x, 6) for x in area], circle and circle[1],
                               hashlib.sha1(json.dumps(polygon).encode()).hexdigest() if polygon else None, hl])
        ckpt = load_checkpoint(ckpt_key) if resume else None
        prev_searches = 0
        if ckpt:
            found = {p["id"]: p for p in ckpt.get("found", []) if p.get("id")}
            prev_searches = int(ckpt.get("searches") or 0)
            res["resumed"] = True

        def inside(p):
            if polygon:
                return in_polygon(p["lat"], p["lon"], polygon)
            if circle:
                return haversine_m(center[0], center[1], p["lat"], p["lon"]) <= circle[1]
            return area[0] <= p["lat"] <= area[2] and area[1] <= p["lon"] <= area[3]

        browser = await self._get_browser()
        context = await browser.new_context(
            user_agent=USER_AGENT, locale=self.locale, viewport={"width": 1366, "height": 900},
            extra_http_headers={"Accept-Language": self.headers["Accept-Language"]})
        try:
            async def _light(route):
                if route.request.resource_type in ("image", "media", "font"):
                    await route.abort()
                else:
                    await route.continue_()
            await context.route("**/*", _light)
            pages: asyncio.Queue = asyncio.Queue()
            for _ in range(GMAPS_CONCURRENCY):
                pages.put_nowait(await context.new_page())

            async def run(item):
                q, cell_box = item
                page = await pages.get()
                try:
                    return await self._gmaps_search(page, q, cell_box, hl, center, deadline)
                finally:
                    pages.put_nowait(page)

            level = [(q, area) for q in queries]
            if ckpt:
                level = [(q, tuple(b)) for q, b in ckpt["level"]]
            while level:
                todo, rest = [], []
                for i, b in enumerate(level):
                    if state["searches"] >= MAX_GMAPS_SEARCHES or time.monotonic() > deadline:
                        state["partial"] = True
                        rest = level[i:]
                        break
                    state["searches"] += 1
                    todo.append(b)
                outcomes = await asyncio.gather(*(run(b) for b in todo), return_exceptions=True)
                nxt = []
                for (q, b), oc in zip(todo, outcomes):
                    if isinstance(oc, Exception):
                        state["errors"].append(f"{type(oc).__name__}: {str(oc).splitlines()[0] if str(oc) else ''}")
                        continue
                    if oc.get("blocked"):
                        state["blocked"] = oc["blocked"]
                        rest.append((q, b))          # se repetirá al continuar con --resume
                        continue
                    s, w, n, e = b
                    in_cell = 0
                    for p in oc["places"]:
                        if inside(p):
                            found.setdefault(p["id"], p)
                        if s <= p["lat"] <= n and w <= p["lon"] <= e:
                            in_cell += 1
                    width = max(haversine_m(s, w, s, e), haversine_m(s, w, n, w))
                    big = width > GMAPS_MIN_TILE_M * 2
                    # Google rellena la lista con lugares de fuera: solo se divide si la zona en sí está llena,
                    # salvo las zonas muy grandes (un estado), donde con el zoom lejano la lista sale corta
                    if big and ((oc["full"] and in_cell >= GMAPS_SPLIT_MIN)
                                or (width > GMAPS_FORCE_SPLIT_M and in_cell > 0)):
                        mlat, mlon = (s + n) / 2, (w + e) / 2
                        nxt += [(q, c) for c in ((s, w, mlat, mlon), (s, mlon, mlat, e), (mlat, w, n, mlon),
                                                 (mlat, mlon, n, e)) if box_touches_polygon(c, polygon)]
                # punto de control tras cada ronda: si se corta (tope, bloqueo o el proceso muere) se sigue aquí
                save_checkpoint(ckpt_key, {"found": list(found.values()), "level": [[q, list(b)] for q, b in rest + nxt],
                                           "searches": prev_searches + state["searches"]})
                if state["blocked"] or rest:
                    state["partial"] = True
                    break
                level = nxt
            if not state["partial"]:
                drop_checkpoint(ckpt_key)
            places = sorted(found.values(), key=lambda p: p.get("distance_m", 0))
            if details and places and not state["blocked"]:
                await self._gmaps_details(pages, places[:limit], deadline, state)
        finally:
            with contextlib.suppress(Exception):
                await context.close()

        res["places"] = places
        res["searches"] = prev_searches + state["searches"]
        notes = [f"Leí {res['searches']} búsquedas de Google Maps (la lista de cada una llega a ~120; "
                 "las zonas llenas se dividieron en partes)."]
        if len(queries) > 1:
            notes.append("Busqué en Google Maps «" + "», «".join(queries) + "».")
        if state["blocked"]:
            res["blocked"] = True
            if not places:
                return {"error": state["blocked"], "blocked": True}
            notes.append(state["blocked"] + " Se devuelve lo reunido hasta ese momento.")
        if state["partial"]:
            res["partial"] = True
            if not state["blocked"]:
                notes.append("Se alcanzó el tope de búsquedas o de tiempo: puede haber más lugares.")
            notes.append("Repite el mismo comando con --resume para continuar donde se quedó.")
        if state["errors"] and not places:
            return {"error": "Google Maps no respondió: " + "; ".join(state["errors"][:3])}
        if state["errors"]:
            notes.append(f"{len(state['errors'])} búsquedas fallaron.")
        res["warning"] = " ".join(notes)
        return res

    async def _gmaps_search(self, page, query, box, hl, center, deadline) -> dict:
        """Una búsqueda en Google Maps centrada en el rectángulo: {places, full} o {blocked}."""
        s, w, n, e = box
        lat, lon = (s + n) / 2, (w + e) / 2
        width = max(haversine_m(lat, w, lat, e), haversine_m(s, lon, n, lon) * 1.5)
        url = GMAPS_SEARCH_URL.format(q=quote(query), lat=lat, lon=lon, z=gmaps_zoom(width, lat), hl=hl)
        timeout = max(self.timeout, 30) * 1000
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        if "consent.google." in page.url:
            # Aviso de cookies (Europa): se eligen las opciones que menos datos comparten
            for label in ("Rechazar todo", "Reject all"):
                btn = page.get_by_role("button", name=label)
                if await btn.count():
                    await btn.first.click()
                    await page.wait_for_load_state("domcontentloaded")
                    break
        if "/sorry/" in page.url or await page.locator("form#captcha-form, #recaptcha").count():
            return {"blocked": "Google mostró su verificación anti-bots («tráfico inusual»); espera un rato "
                               "(a veces horas) antes de volver a usar Google Maps."}
        feed = page.locator('div[role="feed"]')
        try:
            await feed.wait_for(timeout=15000)
        except Exception:  # noqa: BLE001
            # Un solo resultado abre la ficha directamente; o no hubo resultados
            if await page.locator("h1").count() and _GM_COORDS.search(page.url):
                name = (await page.locator("h1").first.inner_text()).strip()
                p = parse_gmaps_card(name, "", page.url, None, center)
                return {"places": [p] if p else [], "full": False}
            return {"places": [], "full": False}
        last, still, end = -1, 0, False
        while time.monotonic() < deadline:
            n_cards = await page.locator('div[role="feed"] a[href*="/maps/place/"]').count()
            end = bool(await page.get_by_text(re.compile(r"final de la lista|end of the list", re.I)).count())
            if end or n_cards >= 125:
                break
            still = still + 1 if n_cards == last else 0
            if still >= 3:
                break
            last = n_cards
            await feed.evaluate("el => el.scrollBy(0, el.scrollHeight)")
            await page.wait_for_timeout(1000)
        rows = await page.evaluate("""() => Array.from(
            document.querySelectorAll('div[role="feed"] a[href*="/maps/place/"]')).map(a => {
              const c = a.parentElement;
              const w = c && c.querySelector('a[data-value="Sitio web"], a[data-value="Website"], ' +
                                             'a[aria-label^="Sitio web"], a[aria-label^="Visit"]');
              return [a.getAttribute('aria-label') || '', c ? c.innerText : '', a.href, w ? w.href : null];
            })""")
        places = [p for p in (parse_gmaps_card(*r, center=center) for r in rows) if p]
        # Google pone "final de la lista" también cuando corta en ~120: lo que cuenta es el tamaño
        return {"places": places, "full": len(rows) >= GMAPS_LIST_CAP}

    async def _gmaps_details(self, pages, places, deadline, state) -> None:
        """Abre la ficha de cada lugar para la dirección completa, el teléfono y la web."""
        async def one(p):
            if time.monotonic() > deadline or state["blocked"]:
                state["partial"] = True
                return
            page = await pages.get()
            try:
                await page.goto(p["maps_url"], wait_until="domcontentloaded", timeout=max(self.timeout, 30) * 1000)
                if "/sorry/" in page.url:
                    state["blocked"] = "Google mostró su verificación anti-bots al abrir las fichas."
                    return
                await page.locator("h1").first.wait_for(timeout=12000)
                info = await page.evaluate("""() => {
                  const a = (s, at) => { const e = document.querySelector(s); return e ? e.getAttribute(at) : null };
                  return { addr: a('button[data-item-id="address"]', 'aria-label'),
                           phone: a('button[data-item-id^="phone:tel:"]', 'data-item-id'),
                           web: a('a[data-item-id="authority"]', 'href'),
                           plus: a('button[data-item-id="oloc"]', 'aria-label') } }""")
                if info.get("addr"):
                    p["address"] = info["addr"].split(":", 1)[-1].strip()
                if info.get("phone"):
                    p["phone"] = info["phone"].split("tel:", 1)[-1]
                if info.get("web") and (web := _web(info["web"])):
                    p["website"] = web
                if info.get("plus"):
                    p["plus_code"] = info["plus"].split(":", 1)[-1].strip()
            except Exception:  # noqa: BLE001 - una ficha que falla no tumba el resto
                pass
            finally:
                pages.put_nowait(page)
        await asyncio.gather(*(one(p) for p in places))

    async def _places_all(self, query, near, radius_m, box, limit, tag_filters, lang, region, details,
                          use_cache, max_time=None, topic=None, queries=None, polygon=None, state=None,
                          synonyms=True, resume=False) -> dict:
        """Todas las fuentes a la vez (Google Maps, DENUE si hay token, Google Places API si hay
        clave y OpenStreetMap), unidas sin repetidos."""
        jobs = {"gmaps": self._places_gmaps(query, near, radius_m, box, limit, details, use_cache, max_time,
                                            queries, polygon, resume)}
        if os.environ.get("INEGI_DENUE_TOKEN", "").strip():
            jobs["denue"] = self._places_denue(query, near, radius_m, box, use_cache, topic, state, synonyms)
        if os.environ.get("GOOGLE_PLACES_API_KEY", "").strip():
            jobs["google"] = self._places_google(query, near, MAX_PLACES_GOOGLE, radius_m, box, lang, region, use_cache)
        jobs["osm"] = self._places_osm(query, near, MAX_PLACES_OSM, radius_m, box, tag_filters, lang, use_cache)
        outcomes = await asyncio.gather(*jobs.values(), return_exceptions=True)
        names = {"gmaps": "Google Maps", "denue": "DENUE", "google": "Google Places API", "osm": "OpenStreetMap"}
        lists, notes, used, res = [], [], [], {}
        for src, oc in zip(jobs, outcomes):
            if isinstance(oc, Exception):
                notes.append(f"{names[src]} falló ({type(oc).__name__}).")
                continue
            if oc.get("outside_mexico"):
                continue
            if oc.get("error"):
                notes.append(f"{names[src]}: {oc['error']}")
                continue
            for k in ("center", "radius_m", "bbox", "tiles"):
                if oc.get(k) is not None:
                    res.setdefault(k, oc[k])
            if oc.get("partial"):
                res["partial"] = True
            if oc.get("blocked"):
                res["blocked"] = True
            if src == "gmaps" and oc.get("searches"):
                res["searches"] = oc["searches"]
            if src == "gmaps" and oc.get("resumed"):
                res["resumed"] = True
            if src == "gmaps" and (oc.get("partial") or oc.get("blocked")) and oc.get("warning"):
                notes.append(oc["warning"])
            lists.append((src, oc.get("places", [])))
            used.append(src)
            notes.append(f"{names[src]}: {len(oc.get('places', []))}.")
        if not lists:
            return {"error": "Ninguna fuente respondió. " + " ".join(notes)}
        c = res.get("center")
        center = (c["lat"], c["lon"]) if c else (
            ((res["bbox"][0] + res["bbox"][2]) / 2, (res["bbox"][1] + res["bbox"][3]) / 2) if res.get("bbox") else None)
        order = {"gmaps": 0, "google": 1, "denue": 2, "osm": 3}
        res["places"] = merge_places(sorted(lists, key=lambda x: order[x[0]]), center)
        res["sources"] = used
        res["warning"] = ("Resultados por fuente antes de quitar repetidos: " + " ".join(notes) +
                          f" Total sin repetidos: {len(res['places'])}.")
        return res

    async def _places_google(self, query, near, limit, radius_m, box, lang, region, use_cache) -> dict:
        api_key = os.environ.get("GOOGLE_PLACES_API_KEY", "").strip()
        if not api_key:
            return {"error": "Falta GOOGLE_PLACES_API_KEY con una clave de Places API (New)."}
        res: dict = {}
        center = None
        body: dict = {"textQuery": f"{query}, {near}" if near else query, "pageSize": min(limit, 20)}
        if lang:
            body["languageCode"] = lang
        if region:
            body["regionCode"] = region.lower()
        if box:
            s, w, n, e = box
            body["locationRestriction"] = {"rectangle": {"low": {"latitude": s, "longitude": w},
                                                         "high": {"latitude": n, "longitude": e}}}
            res["bbox"] = list(box)
            center = ((s + n) / 2, (w + e) / 2)
        elif radius_m and near:
            geo = await self.geocode(near, use_cache)
            if not geo:
                return {"error": f"No encontré «{near}» para centrar el radio; escribe ciudad, estado y país."}
            center = (geo["lat"], geo["lon"])
            res.update(center={"lat": geo["lat"], "lon": geo["lon"], "name": geo.get("name")},
                       radius_m=int(radius_m))
            body["locationBias"] = {"circle": {"center": {"latitude": center[0], "longitude": center[1]},
                                               "radius": float(radius_m)}}
        hdrs = {"X-Goog-Api-Key": api_key, "Content-Type": "application/json",
                "X-Goog-FieldMask": ",".join(f"places.{f}" for f in GOOGLE_FIELDS) + ",nextPageToken"}
        places: list[dict] = []
        async with self._tool_client() as client:
            for _ in range(3):
                r = await client.post(GOOGLE_PLACES_ENDPOINT, json=body, headers=hdrs)
                if r.status_code in (401, 403):
                    return {"error": "Google rechazó la clave: revisa GOOGLE_PLACES_API_KEY y que "
                                     "\"Places API (New)\" esté activada en tu proyecto con facturación."}
                if r.status_code == 429:
                    return {"error": "Se agotó la cuota de Google Places (429); espera o revisa tu proyecto."}
                if r.status_code == 400:
                    msg = ((r.json() if r.content else {}).get("error") or {}).get("message", "")
                    return {"error": f"Google rechazó la búsqueda (HTTP 400): {msg}".strip()}
                r.raise_for_status()
                data = r.json()
                places += parse_google_places(data, center)
                token = data.get("nextPageToken")
                if len(places) >= limit or not token:
                    break
                body["pageToken"] = token
        res["places"] = places[:limit]
        return res

    async def _check_email_domains(self, places: list[dict], use_cache: bool) -> dict | None:
        """Comprueba en el DNS (registros MX, o A como respaldo) que el dominio de cada correo recibe
        correo; los que no, pasan de emails a emails_invalid. No envía nada ni se conecta al servidor."""
        try:
            import dns.asyncresolver
            import dns.exception
            import dns.resolver
        except ImportError:
            return {"invalid": 0, "warning": "Sin dnspython no se revisó si los dominios de los correos existen "
                                              "(python -m pip install dnspython)."}
        resolver = dns.asyncresolver.Resolver()
        resolver.lifetime = 6
        sem = asyncio.Semaphore(10)

        async def accepts(domain: str) -> bool | None:
            key = "mx:" + domain
            hit = self.cache.get(key) if use_cache else None
            if hit is not None:
                return hit["ok"]
            async with sem:
                ok = await _mail_domain_ok(resolver, domain, dns)
            if ok is not None:
                self.cache.set(key, {"ok": ok})
            return ok

        domains = sorted({e.rsplit("@", 1)[-1].lower() for p in places for e in p.get("emails") or [] if "@" in e})
        verdict = dict(zip(domains, await asyncio.gather(*(accepts(d) for d in domains))))
        invalid = 0
        for p in places:
            bad = [e for e in p.get("emails") or [] if verdict.get(e.rsplit("@", 1)[-1].lower()) is False]
            if bad:
                p["emails"] = [e for e in p["emails"] if e not in bad]
                p["emails_invalid"] = bad
                invalid += len(bad)
                if not p["emails"]:
                    del p["emails"]
        unknown = sum(1 for v in verdict.values() if v is None)
        res = {"invalid": invalid}
        if unknown:
            res["warning"] = f"No se pudo revisar el dominio de {unknown} correo(s) (el DNS no respondió); se dejaron."
        return res

    async def _find_emails(self, places: list[dict], use_cache: bool, topic_name: str | None = None) -> None:
        sem = asyncio.Semaphore(3)

        async def one(p: dict) -> None:
            if not p.get("website"):
                return
            async with sem:
                try:
                    site = await self._site_emails(p["website"], use_cache)
                except Exception as e:  # noqa: BLE001 - un sitio roto no tumba la lista
                    site = {"emails": [], "social": {}, "checked": 0, "error": f"{type(e).__name__}: {e}",
                            "status": "no responde"}
            found, err = site["emails"], site.get("error")
            p["emails"] = list(dict.fromkeys([*(p.get("emails") or []), *found]))
            if not p["emails"]:
                del p["emails"]
            set_social(p, site.get("social") or {})
            p["email_pages_checked"] = site["checked"]
            if site.get("status"):
                p["website_status"] = site["status"]
            spec = find_specialties(site.get("text") or "", topic_name)
            if spec:
                p["specialty"] = list(dict.fromkeys([*(p.get("specialty") or []), *spec]))
            if err and not found and not p.get("emails"):
                p["email_error"] = err

        await asyncio.gather(*(one(p) for p in places))

    async def _site_emails(self, url: str, use_cache: bool) -> dict:
        """Correos, redes sociales y WhatsApp publicados en la web de un negocio: la página indicada y,
        si no hay correo, hasta 3 páginas de contacto del mismo sitio. Respeta robots.txt y el filtro
        anti-SSRF; sin navegador. Devuelve {emails, social, checked, error, status, text}: status dice
        si la web funciona y text es un extracto del texto visible (para la especialidad)."""
        key = "contacts2:" + dedupe_key(url)
        if use_cache and (hit := self.cache.get(key)) is not None:
            return hit
        queue, checked, err, status = [url], 0, None, None
        found: dict[str, None] = {}
        social: dict = {}
        texts: list[str] = []
        i = 0
        while i < len(queue) and i < MAX_EMAIL_PAGES:
            u = queue[i]
            i += 1
            rules = await self.robots(u)
            if not rules.can_fetch(u):
                err = err or "robots.txt no permite leer esa página"
                if i == 1:
                    status = ("sin revisar (dirección interna)" if await self.blocked_reason(u) else
                              "no responde" if rules.status == "unreachable" else "sin revisar (robots.txt)")
                continue
            r = await self.fetch_http(u)
            checked += 1
            if i == 1:
                status = ("sin revisar (dirección interna)" if r.blocked_private else
                          website_status(u, r.final_url, r.status, r.text if r.kind == "html" else None, r.error))
            if r.error or r.kind != "html" or not r.text:
                err = err or (r.error or f"la página no es HTML ({r.kind})")
                continue
            texts.append(BeautifulSoup(r.text, "lxml").get_text(" ", strip=True)[:20_000])
            for e in extract_emails(r.text):
                found[e] = None
            for k, v in extract_social(r.text, r.final_url or u).items():
                social.setdefault(k, v)
            if found:
                break
            if i == 1:
                base = r.final_url or u
                queue += [c for c in contact_links(r.text, base) if same_site(c, base)]
        res = {"emails": list(found)[:MAX_EMAILS_PER_PLACE], "social": social, "checked": checked, "error": err,
               "status": status, "text": " ".join(texts)[:40_000]}
        if use_cache:
            self.cache.set(key, res)
        return res


# --------------------------------------------------------------------------- #
# Atajos de alto nivel (compatibles con la versión anterior)
# --------------------------------------------------------------------------- #

async def scrape_url(url: str, render_js: bool | None = None, only_main_content: bool = True,
                     max_chars: int = 15000, offset: int = 0, **kw) -> dict:
    async with Scraper(cache_ttl=kw.pop("cache_ttl", 3600), timeout=kw.pop("timeout", 20.0)) as s:
        res = await s.scrape(url, render_js=render_js, only_main_content=only_main_content, **kw)
    if res.get("success"):
        res.update(paginate(res.pop("markdown"), offset, max_chars))
    return res
