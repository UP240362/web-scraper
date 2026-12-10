"""
Motor de scraping tipo Firecrawl.

Tubería: Adquisición híbrida (HTTP rápido -> Playwright si hace falta JS)
         -> Limpieza (trafilatura / BeautifulSoup)
         -> Formato (Markdown listo para un LLM, paginado).

Modos:
  - scrape: una URL a Markdown + metadatos + enlaces (HTML o PDF).
  - map:    lista URLs de un sitio (robots.txt, sitemap.xml, enlaces de la portada).
  - crawl:  recorrido BFS con profundidad, límite, filtros y concurrencia.

Compatible con Windows, macOS y Linux. Requiere Python 3.10+.
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import hashlib
import json
import os
import re
import ssl
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse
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

MIN_TEXT_CHARS = 200          # menos texto visible que esto => probablemente SPA
SPA_MARKERS = (
    re.compile(r'<div[^>]+id=["\'](root|app|__next|__nuxt|svelte)["\'][^>]*>\s*</div>', re.I),
    re.compile(r"__NEXT_DATA__|__NUXT__|window\.__INITIAL_STATE__", re.I),
    re.compile(r"(enable|habilita|activa)\s+javascript", re.I),
)
BLOCK_MARKERS = re.compile(
    r"<title>\s*(Client Challenge|Just a moment\.*|Attention Required|Access denied|Acceso denegado|"
    r"Are you a robot\??|Verify you are human|Robot Check|Pardon Our Interruption)\s*</title>|"
    r"cf-challenge|challenge-platform|g-recaptcha|h-captcha|px-captcha|_Incapsula_Resource|"
    r"perimeterx|datadome",
    re.I,
)
TRACKING_PARAMS = re.compile(r"^(utm_\w+|fbclid|gclid|mc_cid|mc_eid|ref|ref_src|_hsenc|_hsmi|yclid)$", re.I)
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


def normalize_url(url: str, base: str | None = None) -> str | None:
    """Normaliza una URL: absoluta, sin fragmento, sin parámetros de rastreo,
    parámetros ordenados, host en minúsculas. Devuelve None si no es http(s)."""
    url = (url or "").strip()
    if not url or url.startswith(("mailto:", "javascript:", "tel:", "data:", "#")):
        return None
    if base:
        url = urljoin(base, url)
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.netloc:
        return None
    query = urlencode(sorted((k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                             if not TRACKING_PARAMS.match(k)))
    path = p.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    netloc = p.netloc.lower()
    if netloc.endswith(":80") and p.scheme == "http":
        netloc = netloc[:-3]
    if netloc.endswith(":443") and p.scheme == "https":
        netloc = netloc[:-4]
    return urlunparse((p.scheme, netloc, path, "", query, ""))


def dedupe_key(url: str) -> str:
    """Clave para no visitar dos veces la misma página (ignora http/https y www.)."""
    p = urlparse(url)
    return _bare_host(p.netloc) + (p.path or "/") + ("?" + p.query if p.query else "")


def same_site(url: str, base_url: str, include_subdomains: bool = False) -> bool:
    a, b = _bare_host(urlparse(url).netloc), _bare_host(urlparse(base_url).netloc)
    return a == b or (include_subdomains and (a.endswith("." + b) or b.endswith("." + a)))


def extract_links(html: str, base_url: str) -> tuple[list[str], list[str]]:
    """Devuelve (enlaces_internos, enlaces_externos), normalizados y sin duplicados."""
    soup = BeautifulSoup(html, "html.parser")
    base_tag = soup.find("base", href=True)
    base = urljoin(base_url, base_tag["href"]) if base_tag else base_url
    internal, external = {}, {}
    for a in soup.find_all("a", href=True):
        u = normalize_url(a["href"], base)
        if not u:
            continue
        (internal if same_site(u, base_url) else external).setdefault(u, None)
    return list(internal), list(external)


# --------------------------------------------------------------------------- #
# Caché en disco
# --------------------------------------------------------------------------- #

class DiskCache:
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


# --------------------------------------------------------------------------- #
# Limpieza y conversión
# --------------------------------------------------------------------------- #

def _strip_noise(soup: BeautifulSoup) -> None:
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "template", "canvas"]):
        tag.decompose()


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
            return _tidy(extracted)

    # Respaldo: página completa sin scripts/estilos (y sin nav/footer si se pidió solo el principal)
    soup = BeautifulSoup(html, "html.parser")
    _strip_noise(soup)
    if only_main_content:
        for tag in soup(["nav", "footer", "header", "aside", "form"]):
            tag.decompose()
        root = soup.find("main") or soup.find("article") or soup.body or soup
    else:
        root = soup.body or soup
    return _tidy(md(str(root), heading_style="ATX", strip=["img"]))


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


def looks_blocked(html: str) -> bool:
    """True si la página es un muro anti-bots/captcha en lugar del contenido real."""
    return bool(BLOCK_MARKERS.search(html)) and visible_text_len(html) < 1500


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
    except Exception:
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


def pdf_to_markdown(data: bytes) -> tuple[str, dict]:
    # Se importan aquí para no exigirlos si nunca se usan PDFs. pymupdf4llm imprime avisos
    # por stdout al importarse y al convertir: los desviamos a stderr para no romper el JSON.
    with contextlib.redirect_stdout(sys.stderr):
        import pymupdf
        import pymupdf4llm

    doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        with contextlib.redirect_stdout(sys.stderr):
            text = pymupdf4llm.to_markdown(doc, show_progress=False)
        info = {k: v for k, v in (doc.metadata or {}).items() if v}
        meta = {"title": info.get("title", ""), "author": info.get("author", ""), "pages": doc.page_count}
        return _tidy(text), {k: v for k, v in meta.items() if v}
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
    text: str | None = None
    data: bytes | None = None
    error: str | None = None
    method: str = "http"
    screenshot: str | None = None


def _ssl_context() -> ssl.SSLContext | bool:
    """Respeta SSL_CERT_FILE / REQUESTS_CA_BUNDLE (proxies corporativos)."""
    for var in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        path = os.environ.get(var)
        if path and Path(path).is_file():
            return ssl.create_default_context(cafile=path)
    return True


class Scraper:
    """Mantiene un cliente HTTP y un navegador compartidos. Úsalo con `async with`."""

    def __init__(self, timeout: float = 20.0, cache_ttl: int = 3600, headers: dict | None = None):
        self.timeout = timeout
        self.cache = DiskCache(cache_ttl)
        self.headers = {**DEFAULT_HEADERS, **(headers or {})}
        self._client: httpx.AsyncClient | None = None
        self._pw = None
        self._browser = None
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
        if self._client:
            await self._client.aclose()
            self._client = None
        try:
            if self._browser:
                await self._browser.close()
        finally:
            self._browser = None
            if self._pw:
                await self._pw.stop()
                self._pw = None

    # ---------- HTTP ----------
    async def fetch_http(self, url: str) -> FetchResult:
        r = FetchResult(url=url, method="http")
        try:
            resp = await self._client.get(url)
        except httpx.TimeoutException:
            r.error = "timeout"
            return r
        except httpx.HTTPError as e:
            r.error = f"{type(e).__name__}: {e}"
            return r
        r.status, r.final_url = resp.status_code, str(resp.url)
        r.content_type = resp.headers.get("content-type", "").lower()
        if "pdf" in r.content_type or resp.content[:5] == b"%PDF-":
            r.content_type = r.content_type or "application/pdf"
            r.data = resp.content
        else:
            r.text = resp.text
        if resp.status_code >= 400:
            r.error = f"HTTP {resp.status_code}"
        return r

    # ---------- Navegador ----------
    async def _get_browser(self):
        async with self._browser_lock:
            if self._browser:
                return self._browser
            from playwright.async_api import async_playwright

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
                    errors.append(f"{extra or 'chromium'}: {str(e).splitlines()[0]}")
            raise RuntimeError(
                "No se pudo abrir un navegador. Ejecuta `playwright install chromium` "
                "o define SCRAPER_BROWSER_CHANNEL=chrome|msedge. Detalle: " + " | ".join(errors)
            )

    async def fetch_browser(
        self,
        url: str,
        wait_for: str | None = None,
        wait_ms: int = 0,
        screenshot_path: str | None = None,
        timeout_ms: int = 30000,
    ) -> FetchResult:
        r = FetchResult(url=url, method="browser")
        context = page = None
        try:
            browser = await self._get_browser()
            context = await browser.new_context(
                user_agent=USER_AGENT, locale="es-MX", viewport={"width": 1366, "height": 900},
                extra_http_headers={"Accept-Language": self.headers["Accept-Language"]},
            )
            # Bloquea recursos pesados que no aportan texto
            await context.route(
                re.compile(r".*\.(png|jpe?g|gif|webp|avif|mp4|webm|woff2?|ttf)(\?.*)?$", re.I),
                lambda route: route.abort(),
            )
            page = await context.new_page()
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            try:  # networkidle con tope: muchas SPAs nunca quedan 100 % inactivas
                await page.wait_for_load_state("networkidle", timeout=min(10000, timeout_ms))
            except Exception:  # noqa: BLE001
                pass
            if wait_for:
                await page.wait_for_selector(wait_for, timeout=timeout_ms)
            if wait_ms:
                await page.wait_for_timeout(wait_ms)
            r.status = resp.status if resp else None
            r.final_url = page.url
            r.content_type = (resp.headers.get("content-type", "") if resp else "text/html").lower()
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
                await page.close()
            if context:
                await context.close()
        return r

    # ---------- Scrape ----------
    async def scrape(
        self,
        url: str,
        render_js: bool | None = None,   # None = automático
        only_main_content: bool = True,
        wait_for: str | None = None,
        wait_ms: int = 0,
        screenshot_path: str | None = None,
        use_cache: bool = True,
    ) -> dict:
        """Devuelve un dict con el documento completo (sin paginar)."""
        norm = normalize_url(url)
        if not norm:
            return {"success": False, "url": url, "error": "URL inválida (solo http/https)"}
        key = json.dumps([norm, render_js, only_main_content, wait_for, wait_ms])
        if use_cache and not screenshot_path:
            cached = self.cache.get(key)
            if cached:
                cached["cached"] = True
                return cached

        res: FetchResult | None = None
        if render_js is not True:
            res = await self.fetch_http(url)
        need_browser = (
            render_js is True
            or res is None
            or (res.error and res.status not in (404, 410))  # 403/429/timeout: el navegador a veces pasa
            or (not res.error and res.text is not None and "html" in (res.content_type or "html")
                and (looks_like_spa(res.text) or looks_blocked(res.text)))
            or bool(wait_for or screenshot_path)
        )
        if need_browser and not (res and res.data):  # un PDF nunca necesita navegador
            br = await self.fetch_browser(url, wait_for, wait_ms, screenshot_path)
            if br.error and res is not None and res.error:
                br.error = f"http: {res.error}; navegador: {br.error}"
            if not br.error or res is None or res.text is None:
                res = br
            elif res is not None:
                res.method = "http (navegador falló: " + br.error + ")"

        out: dict = {"success": False, "url": url, "final_url": res.final_url or url,
                     "status": res.status, "method": res.method, "content_type": res.content_type}
        if res.screenshot:
            out["screenshot"] = res.screenshot

        if res.data is not None:  # PDF
            try:
                markdown, meta = pdf_to_markdown(res.data)
                out.update(success=True, markdown=markdown, metadata=meta, links=[], external_links=[])
            except Exception as e:  # noqa: BLE001
                out["error"] = f"No se pudo leer el PDF: {e}"
        elif res.text is not None and not res.error and looks_blocked(res.text):
            out["error"] = ("El sitio devolvió un muro anti-bots/captcha en lugar del contenido. "
                            "Prueba más tarde, con --wait-ms, o usa otra fuente.")
            out["blocked"] = True
        elif res.text is not None and not res.error:
            base = res.final_url or url
            internal, external = extract_links(res.text, base)
            out.update(
                success=True,
                markdown=html_to_markdown(res.text, base, only_main_content),
                metadata=extract_metadata(res.text, base),
                links=internal,
                external_links=external,
            )
        else:
            out["error"] = res.error or "Respuesta vacía"

        if out["success"] and use_cache:
            self.cache.set(key, {k: v for k, v in out.items() if k != "screenshot"})
        return out

    # ---------- Map ----------
    async def _get_text(self, url: str) -> str | None:
        try:
            resp = await self._client.get(url)
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            return None
        data = resp.content
        if url.endswith(".gz") or data[:2] == b"\x1f\x8b":
            try:
                data = gzip.decompress(data)
            except OSError:
                return None
        return data.decode(resp.encoding or "utf-8", errors="replace")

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
        base = normalize_url(url)
        if not base:
            return {"success": False, "url": url, "error": "URL inválida"}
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

        if use_sitemap:
            _, sitemaps = await self.robots(base)
            queue = deque(sitemaps or [f"{root}/sitemap.xml", f"{root}/sitemap_index.xml"])
            seen_maps: set[str] = set()
            while queue and len(seen_maps) < 50 and len(found) < limit * 3:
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
                    loc = loc.strip().replace("&amp;", "&")
                    if is_index:
                        queue.append(loc)
                    else:
                        add(normalize_url(loc), "sitemap")

        # Siempre añade los enlaces de la propia página (cubre sitios sin sitemap)
        page = await self.scrape(url, only_main_content=False)
        for u in page.get("links", []):
            add(u, "page_links")
        add(base, "page_links")

        urls = list(found)
        if search:
            terms = [t.lower() for t in search.split()]
            scored = [(sum(t in u.lower() for t in terms), u) for u in urls]
            urls = [u for s, u in sorted(scored, key=lambda x: -x[0]) if s > 0]
        total = len(urls)
        return {"success": True, "url": url, "total_found": total, "sources": sources,
                "urls": urls[:limit], "truncated": total > limit}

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
    ) -> dict:
        start = normalize_url(url)
        if not start:
            return {"success": False, "url": url, "error": "URL inválida"}
        inc = [re.compile(x) for x in include or []]
        exc = [re.compile(x) for x in exclude or []]
        rp = None
        if respect_robots:
            rp, _ = await self.robots(start)

        def allowed(u: str) -> bool:
            if not same_site(u, start, include_subdomains):
                return False
            path = urlparse(u).path
            if SKIP_EXTENSIONS.search(path):
                return False
            if inc and not any(r.search(u) for r in inc) and u != start:
                return False
            if any(r.search(u) for r in exc):
                return False
            if rp and not rp.can_fetch(USER_AGENT, u):
                return False
            return True

        seen: set[str] = {dedupe_key(start)}
        frontier: list[tuple[str, int]] = [(start, 0)]
        if use_sitemap:
            m = await self.map(url, limit=max_pages * 5)
            for u in m.get("urls", []):
                if dedupe_key(u) not in seen and allowed(u):
                    seen.add(dedupe_key(u))
                    frontier.append((u, 1))
        pages: list[dict] = []
        skipped_robots = 0
        sem = asyncio.Semaphore(max(1, concurrency))
        out_path = Path(out_dir) if out_dir else None
        if out_path:
            out_path.mkdir(parents=True, exist_ok=True)

        async def visit(u: str, depth: int) -> tuple[dict, list[str]]:
            async with sem:
                res = await self.scrape(u, render_js=render_js, only_main_content=only_main_content)
                if delay:
                    await asyncio.sleep(delay)
            return {**res, "depth": depth}, res.get("links", [])

        while frontier and len(pages) < max_pages:
            batch = frontier[: max_pages - len(pages)]
            frontier = frontier[len(batch):]
            results = await asyncio.gather(*(visit(u, d) for u, d in batch))
            next_level: list[tuple[str, int]] = []
            for res, links in results:
                entry = {
                    "url": res["url"], "depth": res["depth"], "success": res.get("success", False),
                    "status": res.get("status"), "title": (res.get("metadata") or {}).get("title", ""),
                }
                if not res.get("success"):
                    entry["error"] = res.get("error")
                else:
                    text = res.get("markdown", "")
                    entry["chars"] = len(text)
                    if out_path:
                        slug = re.sub(r"[^a-zA-Z0-9]+", "-", urlparse(res["url"]).path).strip("-") or "index"
                        fname = f"{len(pages):03d}-{slug[:60]}.md"
                        header = f"---\nurl: {res['url']}\ntitle: {json.dumps(entry['title'], ensure_ascii=False)}\n---\n\n"
                        (out_path / fname).write_text(header + text, encoding="utf-8")
                        entry["file"] = str((out_path / fname).resolve())
                    if page_chars:
                        entry["markdown"] = paginate(text, 0, page_chars)["markdown"]
                        entry["truncated"] = len(text) > len(entry["markdown"])
                pages.append(entry)
                if res["depth"] < max_depth:
                    for link in links:
                        if dedupe_key(link) in seen:
                            continue
                        seen.add(dedupe_key(link))
                        if allowed(link):
                            next_level.append((link, res["depth"] + 1))
                        elif rp and same_site(link, start, include_subdomains) and not rp.can_fetch(USER_AGENT, link):
                            skipped_robots += 1
            frontier += next_level

        summary = {
            "success": True, "url": url, "pages_crawled": len(pages),
            "pages_failed": sum(1 for p in pages if not p["success"]),
            "pending_urls": len(frontier), "skipped_by_robots": skipped_robots,
            "pages": pages,
        }
        if out_path:
            (out_path / "index.json").write_text(
                json.dumps({k: v for k, v in summary.items()}, ensure_ascii=False, indent=2), encoding="utf-8")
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
