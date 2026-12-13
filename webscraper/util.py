"""Utilidades comunes: configuración, URLs, caché en disco, recorridos guardados, red y robots.txt."""

from __future__ import annotations

import contextlib
import email.utils
import hashlib
import importlib.util
import ipaddress
import json
import os
import re
import ssl
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup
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


CHECKPOINT_MAX_AGE = 7 * 86400  # un recorrido de Google Maps interrumpido se puede continuar durante una semana

# Rectángulo aproximado de México: fuera de él el DENUE no tiene datos
_MEXICO_BOX = (14.3, -118.7, 32.8, -86.5)


def in_mexico(lat: float, lon: float) -> bool:
    s, w, n, e = _MEXICO_BOX
    return s <= lat <= n and w <= lon <= e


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
