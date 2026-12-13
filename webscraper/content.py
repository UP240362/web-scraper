"""Decodificación, conversión de HTML y PDF a Markdown, metadatos, sitemaps y archivos locales."""

from __future__ import annotations

import contextlib
import html as html_lib
import importlib.util
import json
import re
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import trafilatura
from bs4 import BeautifulSoup
from markdownify import markdownify as md

from .util import (MAX_BYTES, MIN_TEXT_CHARS, PDF_MAX_PAGES, SPA_MARKERS, STRONG_BLOCK_MARKERS,
    WEAK_BLOCK_MARKERS, _links_from_soup, _soup)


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
