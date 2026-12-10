"""
Motor de scraping tipo Firecrawl.

Tubería: Adquisición híbrida (HTTP rápido -> Playwright si hace falta JS)
         -> Limpieza (trafilatura / BeautifulSoup)
         -> Formato (Markdown listo para un LLM, paginado).

Modos:
  - scrape: una URL a Markdown + metadatos + enlaces (HTML, PDF, JSON o texto).
  - map:    lista URLs de un sitio (robots.txt, sitemap.xml, enlaces de la portada).
  - crawl:  recorrido BFS con profundidad, límite, filtros, concurrencia y tiempo máximo.

Compatible con Windows, macOS y Linux. Requiere Python 3.10+.
"""

from __future__ import annotations

import asyncio
import contextlib
import email.utils
import hashlib
import html as html_lib
import json
import os
import re
import ssl
import sys
import time
import unicodedata
import zlib
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlparse, urlunparse
from urllib.robotparser import RobotFileParser

import httpx
import trafilatura
from bs4 import BeautifulSoup
from markdownify import markdownify as md

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf;q=0.8,*/*;q=0.7",
    "Accept-Language": "es-MX,es;q=0.9,en;q=0.8",
}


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

CACHE_DIR = Path(os.environ.get("SCRAPER_CACHE_DIR", Path.home() / ".cache" / "firecrawl-skill"))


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


def extract_links(html: str, base_url: str) -> tuple[list[str], list[str]]:
    """Devuelve (enlaces_internos, enlaces_externos), absolutos y sin duplicados."""
    soup = BeautifulSoup(html, "html.parser")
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


def decode_body(content: bytes, content_type: str = "") -> str:
    """Decodifica HTML/texto: BOM > charset del header > <meta charset> > UTF-8 > detección."""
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
    try:
        from charset_normalizer import from_bytes

        best = from_bytes(content).best()
        if best is not None:
            return str(best)
    except ImportError:
        pass
    return content.decode("cp1252", errors="replace")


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


def html_to_markdown(html: str, url: str, only_main_content: bool = True) -> str:
    if only_main_content:
        extracted = trafilatura.extract(
            html,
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
    soup = BeautifulSoup(html, "html.parser")
    _strip_noise(soup)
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


def visible_text_len(html: str) -> int:
    soup = BeautifulSoup(html, "html.parser")
    _strip_noise(soup)
    return len(re.sub(r"\s+", " ", soup.get_text(" ")).strip())


def looks_like_spa(html: str) -> bool:
    """True si el HTML probablemente necesita JavaScript para mostrar su contenido."""
    text_len = visible_text_len(html)
    if text_len < MIN_TEXT_CHARS:
        return True
    return text_len < 1000 and any(m.search(html) for m in SPA_MARKERS)


def looks_blocked(html: str, status: int | None = None) -> bool:
    """True si la página es un muro anti-bots/captcha en lugar del contenido real.

    Las señales fuertes (título de desafío, cf-challenge) bastan con poco texto visible.
    Las débiles (script de Cloudflare, reCAPTCHA en un formulario) solo cuentan si casi no hay
    texto o si el servidor respondió 403/503."""
    strong = STRONG_BLOCK_MARKERS.search(html) is not None
    weak = WEAK_BLOCK_MARKERS.search(html) is not None
    if not (strong or weak):
        return False
    text_len = visible_text_len(html)
    if strong and text_len < 1500:
        return True
    return weak and (text_len < 300 or status in (403, 503))


def extract_metadata(html: str, url: str) -> dict:
    meta: dict = {}
    try:
        m = trafilatura.extract_metadata(html, default_url=url)
        if m:
            d = m.as_dict()
            for k in ("title", "author", "date", "description", "sitename", "hostname", "categories", "tags"):
                v = d.get(k)
                if v:
                    meta[k] = v
    except Exception:  # noqa: BLE001
        pass

    soup = BeautifulSoup(html, "html.parser")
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

    # JSON-LD (productos, artículos, recetas...): muy útil para extracción estructurada
    json_ld = []
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            json_ld.append(json.loads(s.string or ""))
        except ValueError:
            continue
    if json_ld:
        meta["json_ld"] = json_ld[:5]
    return meta


def pdf_to_markdown(data: bytes, max_pages: int = PDF_MAX_PAGES) -> tuple[str, dict]:
    # Se importan aquí para no exigirlos si nunca se usan PDFs. pymupdf4llm imprime avisos
    # por stdout al importarse y al convertir: los desviamos a stderr para no romper el JSON.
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
        return _tidy(text), meta
    finally:
        doc.close()


def paginate(text: str, offset: int, max_chars: int) -> dict:
    """Corta el texto en una ventana [offset, offset+max_chars) intentando terminar en un párrafo."""
    total = len(text)
    offset = max(0, min(offset, total))
    end = min(total, offset + max_chars) if max_chars > 0 else total
    if end < total:
        cut = text.rfind("\n\n", offset + max_chars // 2, end)
        if cut != -1:
            end = cut
    return {
        "markdown": text[offset:end],
        "offset": offset,
        "total_chars": total,
        "next_offset": end if end < total else None,
        "truncated": end < total,
    }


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


def _ssl_context() -> ssl.SSLContext | bool:
    """Respeta SSL_CERT_FILE / REQUESTS_CA_BUNDLE (proxies corporativos)."""
    for var in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        path = os.environ.get(var)
        if path and Path(path).is_file():
            return ssl.create_default_context(cafile=path)
    return True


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


class Scraper:
    """Mantiene un cliente HTTP y un navegador compartidos. Úsalo con `async with`."""

    def __init__(self, timeout: float = 20.0, cache_ttl: int = 3600, headers: dict | None = None,
                 max_bytes: int = MAX_BYTES):
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.cache = DiskCache(cache_ttl)
        self.headers = {**DEFAULT_HEADERS, **(headers or {})}
        self._client: httpx.AsyncClient | None = None
        self._pw = None
        self._browser = None
        self._browser_error: str | None = None
        self._browser_lock = asyncio.Lock()

    async def __aenter__(self):
        self._client = httpx.AsyncClient(
            follow_redirects=True, timeout=self.timeout, headers=self.headers,
            verify=_ssl_context(), http2=False,
        )
        return self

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
            proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
            if proxy:
                launch_kwargs["proxy"] = {"server": proxy}
                no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy")
                if no_proxy:
                    launch_kwargs["proxy"]["bypass"] = no_proxy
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
    ) -> FetchResult:
        timeout_ms = timeout_ms or int(self.timeout * 1000)
        # goto + networkidle + wait_for + wait_ms + captura, con margen
        deadline = (timeout_ms * (3 if wait_for else 2) + wait_ms) / 1000 + 15
        try:
            return await asyncio.wait_for(
                self._fetch_browser(url, wait_for, wait_ms, screenshot_path, timeout_ms), timeout=deadline)
        except asyncio.TimeoutError:
            return FetchResult(url=url, method="browser", error=f"timeout del navegador (más de {deadline:.0f} s)")

    async def _fetch_browser(self, url, wait_for, wait_ms, screenshot_path, timeout_ms) -> FetchResult:
        r = FetchResult(url=url, method="browser")
        context = page = None
        try:
            browser = await self._get_browser()
            context = await browser.new_context(
                user_agent=USER_AGENT, locale="es-MX", viewport={"width": 1366, "height": 900},
                extra_http_headers={"Accept-Language": self.headers["Accept-Language"]},
            )
            if not screenshot_path:
                # Bloquea recursos pesados que no aportan texto (salvo si se pidió captura)
                async def _block(route):
                    if route.request.resource_type in ("image", "media", "font"):
                        await route.abort()
                    else:
                        await route.continue_()
                await context.route("**/*", _block)
            page = await context.new_page()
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
            if page:
                with contextlib.suppress(Exception):
                    await page.close()
            if context:
                with contextlib.suppress(Exception):
                    await context.close()
        return r

    # ---------- Scrape ----------
    async def scrape(
        self,
        url: str,
        render_js: bool | None = None,   # None = automático, False = nunca navegador
        only_main_content: bool = True,
        wait_for: str | None = None,
        wait_ms: int = 0,
        screenshot_path: str | None = None,
        use_cache: bool = True,
    ) -> dict:
        """Devuelve un dict con el documento completo (sin paginar). Nunca lanza excepciones."""
        try:
            return await self._scrape(url, render_js, only_main_content, wait_for, wait_ms,
                                      screenshot_path, use_cache)
        except Exception as e:  # noqa: BLE001 - un fallo de conversión no debe tumbar un crawl
            return {"success": False, "url": url, "error": f"{type(e).__name__}: {e}"}

    async def _scrape(self, url, render_js, only_main_content, wait_for, wait_ms, screenshot_path, use_cache):
        target = clean_url(url)
        if not target:
            return {"success": False, "url": url, "error": "URL inválida (solo http/https)"}
        key = json.dumps([target, render_js, only_main_content, wait_for, wait_ms])
        if use_cache and not screenshot_path:
            cached = self.cache.get(key)
            if cached:
                cached["url"] = url
                cached["cached"] = True
                return cached

        warnings: list[str] = []
        res: FetchResult | None = None
        if render_js is not True:
            res = await self.fetch_http(target)

        if render_js is False:
            need_browser = False
            if wait_for or screenshot_path:
                warnings.append("--wait-for y --screenshot necesitan navegador; se ignoraron por --no-js.")
        else:
            need_browser = (
                render_js is True
                or res is None
                or (res.error is not None and res.status not in (404, 410) and not res.no_browser)
                or (res.error is None and res.kind == "html" and res.text is not None
                    and (looks_like_spa(res.text) or looks_blocked(res.text, res.status)))
                or bool(wait_for or screenshot_path)
            )
        # PDF, JSON, texto o binario nunca necesitan navegador
        if need_browser and not (res and res.error is None and res.kind != "html"):
            br = await self.fetch_browser(target, wait_for, wait_ms, screenshot_path)
            if res is None and br.error:
                # --js con un PDF/JSON: Chromium no los muestra (p. ej. "Download is starting")
                alt = await self.fetch_http(target)
                if alt.error is None and alt.kind in ("pdf", "json", "text"):
                    res, br = alt, None
            if br is not None:
                if br.error and res is not None and res.error:
                    br.error = f"http: {res.error}; navegador: {br.error}"
                if not br.error or res is None or res.text is None:
                    res = br
                else:
                    res.method = "http (navegador falló: " + br.error + ")"
                    if br.warning:
                        warnings.append(br.warning)

        if res.warning:
            warnings.append(res.warning)
        out: dict = {"success": False, "url": url, "final_url": res.final_url or target,
                     "status": res.status, "method": res.method, "content_type": res.content_type}
        if res.screenshot:
            out["screenshot"] = res.screenshot

        if res.error:
            out["error"] = res.error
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
        elif res.text is not None and looks_blocked(res.text, res.status):
            out["error"] = ("El sitio devolvió un muro anti-bots/captcha en lugar del contenido. "
                            "Prueba más tarde, con --wait-ms, o usa otra fuente.")
            out["blocked"] = True
        elif res.text is not None:
            base = res.final_url or target
            internal, external = extract_links(res.text, base)
            out.update(
                success=True,
                markdown=html_to_markdown(res.text, base, only_main_content),
                metadata=extract_metadata(res.text, base),
                links=internal,
                external_links=external,
            )
        else:
            out["error"] = "Respuesta vacía"

        if warnings:
            out["warning"] = " ".join(warnings)
        if out["success"] and use_cache:
            self.cache.set(key, {k: v for k, v in out.items() if k not in ("screenshot", "warning")})
        return out

    # ---------- Map ----------
    async def _get_text(self, url: str) -> str | None:
        """Descarga robots.txt/sitemaps con tope de tamaño; descomprime gzip si hace falta."""
        try:
            async with self._client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    return None
                data = await self._read_capped(resp)
                encoding = resp.encoding
        except (httpx.HTTPError, _TooLarge):
            return None
        if data[:2] == b"\x1f\x8b":   # solo por bytes mágicos: httpx ya quita Content-Encoding: gzip
            try:
                d = zlib.decompressobj(16 + zlib.MAX_WBITS)
                data = d.decompress(data, self.max_bytes)
            except zlib.error:
                return None
        return data.decode(encoding or "utf-8", errors="replace")

    async def robots(self, base_url: str) -> tuple[RobotFileParser, list[str]]:
        p = urlparse(base_url)
        robots_url = f"{p.scheme}://{p.netloc}/robots.txt"
        rp = RobotFileParser(robots_url)
        txt = await self._get_text(robots_url)
        rp.parse((txt or "").splitlines())
        sitemaps = [ln.split(":", 1)[1].strip() for ln in (txt or "").splitlines()
                    if ln.lower().startswith("sitemap:")]
        return rp, sitemaps

    async def map(
        self,
        url: str,
        search: str | None = None,
        limit: int = 500,
        include_subdomains: bool = False,
        use_sitemap: bool = True,
    ) -> dict:
        target = clean_url(url)
        if not target:
            return {"success": False, "url": url, "error": "URL inválida"}

        # Primero la portada: si redirige a otro host (http->https, a .com.mx...), ese es el sitio real
        page = await self.scrape(url, only_main_content=True)
        base = target
        final = page.get("final_url")
        if page.get("success") and final and not same_site(final, target):
            base = clean_url(final) or target
        p = urlparse(base)
        root = f"{p.scheme}://{p.netloc}"

        found: dict[str, str] = {}
        sources: dict[str, int] = {}
        keys: set[str] = set()

        def add(u: str | None, src: str):
            if u and same_site(u, base, include_subdomains) and dedupe_key(u) not in keys:
                keys.add(dedupe_key(u))
                found[u] = src
                sources[src] = sources.get(src, 0) + 1

        # Con --search leemos más del sitemap: el filtro se aplica después
        cap = 10_000 if search else limit * 3
        if use_sitemap:
            _, sitemaps = await self.robots(base)
            queue = deque(sitemaps or [f"{root}/sitemap.xml", f"{root}/sitemap_index.xml"])
            seen_maps: set[str] = set()
            while queue and len(seen_maps) < 50 and len(found) < cap:
                sm = queue.popleft()
                if sm in seen_maps:
                    continue
                seen_maps.add(sm)
                xml = await self._get_text(sm)
                if not xml:
                    continue
                locs = re.findall(r"<loc>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</loc>", xml, re.I | re.S)
                is_index = re.search(r"<sitemapindex", xml, re.I) is not None
                for loc in locs:
                    loc = html_lib.unescape(loc.strip())
                    if is_index:
                        queue.append(loc)
                    else:
                        add(clean_url(loc), "sitemap")
        from_sitemap = sources.get("sitemap", 0)

        # Siempre añade los enlaces de la propia página (cubre sitios sin sitemap)
        for u in page.get("links", []) + page.get("external_links", []):
            add(u, "page_links")
        add(base, "page_links")

        if not page.get("success") and from_sitemap == 0:
            return {"success": False, "url": url, "error": f"No se pudo leer la portada: {page.get('error')}",
                    "status": page.get("status"), "urls": [], "total_found": 0, "sources": sources}

        urls = list(found)
        if search:
            terms = [_fold(t) for t in search.split()]
            scored = [(sum(t in _fold(unquote(u)) for t in terms), u) for u in urls]
            urls = [u for s, u in sorted(scored, key=lambda x: -x[0]) if s > 0]
        total = len(urls)
        out = {"success": True, "url": url, "total_found": total, "sources": sources,
               "urls": urls[:limit], "truncated": total > limit}
        if base != target:
            out["redirected_to"] = base
        if not page.get("success"):
            out["warning"] = f"No se pudo leer la portada ({page.get('error')}); solo se usó el sitemap."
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
        state = {"site": start, "rp": None}
        if respect_robots:
            state["rp"], _ = await self.robots(start)

        def robots_ok(u: str) -> bool:
            rp = state["rp"]
            return rp is None or rp.can_fetch(USER_AGENT, u)

        def allowed(u: str) -> bool:
            # Los filtros se evalúan sobre la URL normalizada (query ordenada, sin barra final)
            norm = normalize_url(u) or u
            if not same_site(u, state["site"], include_subdomains):
                return False
            if SKIP_EXTENSIONS.search(urlparse(u).path):
                return False
            if inc and not any(r.search(norm) for r in inc):
                return False
            if any(r.search(norm) for r in exc):
                return False
            return robots_ok(u)

        if not robots_ok(start):
            return {"success": False, "url": url, "error": "robots.txt prohíbe rastrear la URL inicial "
                    "(usa --ignore-robots solo si tienes permiso del sitio)."}

        seen: set[str] = {dedupe_key(start)}
        frontier: list[tuple[str, int]] = [(start, 0)]
        if use_sitemap and max_depth >= 1:
            m = await self.map(url, limit=max_pages * 5, include_subdomains=include_subdomains)
            for u in m.get("urls", []):
                if dedupe_key(u) not in seen and allowed(u):
                    seen.add(dedupe_key(u))
                    frontier.append((u, 1))
        pages: list[dict] = []
        processed: set[str] = set()      # claves de las URLs finales ya guardadas
        skipped_robots = duplicates = 0
        partial = False
        sem = asyncio.Semaphore(max(1, concurrency))
        out_path = Path(out_dir) if out_dir else None
        jsonl = None
        if out_path:
            out_path.mkdir(parents=True, exist_ok=True)
            jsonl = out_path / "index.jsonl"
            with contextlib.suppress(OSError):
                jsonl.write_text("", encoding="utf-8")

        async def visit(u: str, depth: int) -> dict:
            async with sem:
                res = await self.scrape(u, render_js=render_js, only_main_content=only_main_content)
                if delay and not res.get("cached"):
                    await asyncio.sleep(delay)
            return {**res, "depth": depth}

        def remaining() -> float | None:
            return None if not max_time else max_time - (loop.time() - t0)

        while frontier and len(pages) < max_pages:
            left = remaining()
            if left is not None and left <= 0:
                partial = True
                break
            batch = frontier[: max_pages - len(pages)]
            frontier = frontier[len(batch):]
            tasks = [asyncio.create_task(visit(u, d)) for u, d in batch]
            done, pending = await asyncio.wait(tasks, timeout=left)
            if pending:
                partial = True
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                # Lo no terminado vuelve a la cola para contarse como pendiente
                frontier = [item for item, t in zip(batch, tasks) if t in pending] + frontier
            results = []
            for (u, d), t in zip(batch, tasks):
                if t not in done:
                    continue
                try:
                    results.append(t.result())
                except Exception as e:  # noqa: BLE001
                    results.append({"success": False, "url": u, "depth": d, "error": f"{type(e).__name__}: {e}"})

            next_level: list[tuple[str, int]] = []
            for res in results:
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
                        if respect_robots:
                            state["rp"], _ = await self.robots(state["site"])
                    elif not is_start and (not same_site(final, state["site"], include_subdomains)
                                           or not robots_ok(final)):
                        entry.update(success=False, error=f"Redirigió fuera del alcance: {final}")
                        res = {**res, "success": False, "links": [], "external_links": []}

                if res.get("success"):
                    fkey = dedupe_key(final)
                    if fkey in processed:
                        duplicates += 1
                        continue        # otra URL ya redirigió a esta misma página
                    processed.add(fkey)
                    seen.add(fkey)
                    canonical = (res.get("metadata") or {}).get("canonical")
                    if canonical and same_site(canonical, state["site"], include_subdomains):
                        seen.add(dedupe_key(canonical))
                    text = res.get("markdown", "")
                    entry["chars"] = len(text)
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
                        entry["markdown"] = paginate(text, 0, page_chars)["markdown"]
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
                        if allowed(link):
                            next_level.append((link, res["depth"] + 1))
                        elif (state["rp"] and same_site(link, state["site"], include_subdomains)
                              and not robots_ok(link)):
                            skipped_robots += 1
            frontier += next_level

        ok = sum(1 for p in pages if p["success"])
        summary = {
            "success": ok > 0, "url": url, "pages_crawled": len(pages),
            "pages_failed": len(pages) - ok, "pending_urls": len(frontier),
            "skipped_by_robots": skipped_robots, "duplicates_skipped": duplicates,
            "partial": partial, "elapsed_s": round(loop.time() - t0, 1),
        }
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
