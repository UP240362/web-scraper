"""
Interfaz de línea de comandos para agentes. Siempre imprime JSON por stdout.

  python cli.py scrape URL [--offset N] [--max-tokens N | --max-chars N] [--js|--no-js] [--full] ...
  python cli.py map URL [--search "palabras"] [--limit N]
  python cli.py crawl URL [--max-depth N] [--max-pages N] [--include REGEX] [--exclude REGEX] [--max-time S] ...
  python cli.py search "palabras" [--limit N] [--site dominio] [--scrape N] [--provider searxng|brave|duckduckgo]
  python cli.py places "cafeterías" (--near "Ciudad, Estado" [--radius 2km] | --area "Ciudad, Estado" | --estado Estado) [--provider todas] [--emails] [--out lugares.csv]

`scrape` también acepta la ruta de un archivo local (PDF, HTML, CSV/TSV, JSON, Markdown, texto, XML).

Atajo: `python cli.py URL` (o una ruta de archivo) equivale a `python cli.py scrape URL`.
Código de salida: 0 si success=true, 1 si hubo error (el JSON trae "error").
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from scraper import (DEFAULT_MAX_TOKENS, MAX_CONCURRENCY, MAX_PLACES_ALL, MAX_PLACES_DENUE, MAX_PLACES_OSM, MAX_PLACES_RADIUS,  # noqa: E402
                     MAX_SEARCH_RESULTS, MAX_SEARCH_SCRAPE, PLACES_OUT_EXTS, PLACES_PROVIDERS, SEARCH_PROVIDERS, Scraper,
                     accept_language, local_path, paginate, parse_actions, parse_bbox, parse_osm_tag,
                     parse_since, write_places_file)

COMMANDS = {"scrape", "map", "crawl", "search", "places"}


class ArgumentError(Exception):
    pass


class JsonArgumentParser(argparse.ArgumentParser):
    """Los errores de argumentos también salen como JSON (el agente siempre recibe JSON)."""

    def error(self, message):
        raise ArgumentError(f"{self.prog}: {message}")


def _lang(value: str) -> str:
    try:
        accept_language(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None
    return value


def _actions(value: str) -> list[dict]:
    """JSON en línea o @ruta a un archivo .json con la lista de acciones."""
    if value.startswith("@"):
        try:
            value = Path(value[1:]).read_text(encoding="utf-8-sig")
        except OSError as e:
            raise argparse.ArgumentTypeError(f"no se pudo leer {value[1:]!r}: {e}") from None
    try:
        return parse_actions(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def _since(value: str) -> str:
    try:
        parse_since(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None
    return value


def _non_negative(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"no es un entero: {value!r}") from None
    if n < 0:
        raise argparse.ArgumentTypeError("no puede ser negativo")
    return n


def _concurrency(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"no es un entero: {value!r}") from None
    if n < 1:
        raise argparse.ArgumentTypeError("debe ser al menos 1")
    return n


def _bounded(lo: int, hi: int):
    def check(value: str) -> int:
        try:
            n = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError(f"no es un entero: {value!r}") from None
        if not lo <= n <= hi:
            raise argparse.ArgumentTypeError(f"debe estar entre {lo} y {hi}")
        return n
    return check


def _distance(value: str) -> int:
    """Metros: 800, 800m, 2km o 1.5km."""
    m = re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*(km|m)?\s*", value.lower())
    if not m:
        raise argparse.ArgumentTypeError(f"distancia no válida: {value!r} (usa 800, 800m o 2km)")
    n = float(m.group(1).replace(",", ".")) * (1000 if m.group(2) == "km" else 1)
    if not 1 <= n <= MAX_PLACES_RADIUS:
        raise argparse.ArgumentTypeError(f"debe estar entre 1 m y {MAX_PLACES_RADIUS // 1000} km")
    return round(n)


def _checked(fn):
    def check(value: str) -> str:
        try:
            fn(value)
        except ValueError as e:
            raise argparse.ArgumentTypeError(str(e)) from None
        return value
    return check


def _out_file(value: str) -> str:
    if Path(value).suffix.lower() not in PLACES_OUT_EXTS:
        raise argparse.ArgumentTypeError("debe terminar en .csv, .jsonl, .xlsx (Excel), .html (mapa) o .vcf (contactos)")
    return value


def _prev_file(value: str) -> str:
    if Path(value).suffix.lower() not in (".csv", ".jsonl"):
        raise argparse.ArgumentTypeError("debe ser un .csv o .jsonl guardado antes con --out")
    return value


def build_parser() -> argparse.ArgumentParser:
    p = JsonArgumentParser(prog="cli.py", description="web-scraper: web y PDFs a Markdown para LLMs.")
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp, target=True):
        if target:
            sp.add_argument("url", help="URL objetivo (http/https)")
        sp.add_argument("--timeout", type=float, default=20.0, help="Timeout HTTP en segundos (20)")
        sp.add_argument("--cache-ttl", type=int, default=3600, help="Segundos de vida de la caché; 0 la desactiva (3600)")
        sp.add_argument("--no-cache", action="store_true", help="Ignora la caché y descarga de nuevo")
        sp.add_argument("--allow-private", action="store_true",
                        help="Permitir localhost y redes internas (bloqueadas por defecto contra SSRF)")
        sp.add_argument("--lang", type=_lang, default=None,
                        help="Idioma pedido al sitio: 'en', 'pt-BR' o un Accept-Language completo "
                             "(por defecto SCRAPER_ACCEPT_LANGUAGE o español de México)")

    s = sub.add_parser("scrape", help="Una URL o un archivo local (HTML, PDF, CSV, JSON...) a Markdown limpio")
    s.add_argument("url", help="URL (http/https) o ruta de un archivo local (también file://...)")
    common(s, target=False)
    js = s.add_mutually_exclusive_group()
    js.add_argument("--js", action="store_true", help="Forzar navegador (Playwright)")
    js.add_argument("--no-js", action="store_true", help="Nunca usar navegador")
    s.add_argument("--full", action="store_true", help="Página completa, no solo el contenido principal")
    size = s.add_mutually_exclusive_group()
    size.add_argument("--max-tokens", type=_non_negative, default=DEFAULT_MAX_TOKENS,
                      help=f"Tamaño de la ventana de Markdown en tokens estimados ({DEFAULT_MAX_TOKENS}; 0 = todo)")
    size.add_argument("--max-chars", type=_non_negative, default=None,
                      help="Tamaño de la ventana en caracteres, en lugar de tokens (0 = todo)")
    s.add_argument("--offset", type=int, default=0, help="Posición inicial; usa next_offset de la respuesta anterior")
    s.add_argument("--content-hash", default=None,
                   help="content_hash de la respuesta anterior; si la página cambió se marca content_changed")
    s.add_argument("--wait-for", help="Selector CSS a esperar (activa el navegador)")
    s.add_argument("--wait-ms", type=int, default=0, help="Espera extra tras cargar, en ms (solo navegador)")
    s.add_argument("--screenshot", help="Guarda una captura de página completa en esta ruta .png")
    s.add_argument("--actions", type=_actions, default=None,
                   help='Acciones antes de extraer (activa el navegador), JSON o @archivo.json: '
                        '[{"click": "#mas"}, {"scroll": "bottom"}, {"type": "#q", "text": "hola"}, '
                        '{"press": "Enter"}, {"wait": 1000}, {"wait_for": ".resultado"}]')
    s.add_argument("--no-links", action="store_true", help="No incluir listas de enlaces")
    s.add_argument("--max-links", type=int, default=100, help="Máximo de enlaces por lista (100)")
    s.add_argument("--save", help="Guarda el Markdown completo en este archivo .md")

    m = sub.add_parser("map", help="Lista las URLs de un sitio sin descargarlas (sitemap + enlaces)")
    common(m)
    m.add_argument("--search", help="Filtra/ordena URLs que contengan estas palabras")
    m.add_argument("--limit", type=int, default=500, help="Máximo de URLs (500)")
    m.add_argument("--subdomains", action="store_true", help="Incluir subdominios")
    m.add_argument("--no-sitemap", action="store_true", help="No leer robots.txt/sitemap.xml")
    m.add_argument("--ignore-robots", action="store_true", help="No quitar las URLs que robots.txt prohíbe")
    m.add_argument("--since", type=_since, default=None,
                   help="Solo URLs cuyo <lastmod> del sitemap sea igual o posterior: 2024-05-01 o relativo "
                        "(7d, 2w, 3m, 1y). Las URLs sin fecha se descartan")
    m.add_argument("--sort", choices=("default", "lastmod"), default="default",
                   help="lastmod = más recientes primero según el sitemap (default: orden del sitio "
                        "o relevancia con --search)")

    c = sub.add_parser("crawl", help="Recorre un sitio (BFS) y convierte cada página a Markdown")
    common(c)
    c.add_argument("--max-depth", type=int, default=2, help="Profundidad máxima desde la URL inicial (2)")
    c.add_argument("--max-pages", type=int, default=20, help="Límite de páginas (20)")
    c.add_argument("--include", action="append", default=[], help="Regex que la URL debe cumplir (repetible)")
    c.add_argument("--exclude", action="append", default=[], help="Regex que descarta URLs (repetible)")
    c.add_argument("--concurrency", type=_concurrency, default=3, help=f"Peticiones simultáneas (3; máximo {MAX_CONCURRENCY})")
    c.add_argument("--delay", type=float, default=0.5, help="Pausa en segundos tras cada página (0.5)")
    c.add_argument("--ignore-robots", action="store_true", help="No respetar robots.txt")
    c.add_argument("--subdomains", action="store_true", help="Incluir subdominios")
    c.add_argument("--full", action="store_true", help="Página completa, no solo el contenido principal")
    cjs = c.add_mutually_exclusive_group()
    cjs.add_argument("--js", action="store_true", help="Forzar navegador en todas las páginas")
    cjs.add_argument("--no-js", action="store_true", help="Nunca usar navegador")
    c.add_argument("--use-sitemap", action="store_true", help="Sembrar la cola con las URLs del sitemap")
    c.add_argument("--out-dir", help="Carpeta donde guardar cada página como .md + index.json")
    c.add_argument("--page-chars", type=int, default=2000,
                   help="Caracteres de Markdown por página en el JSON (2000; 0 = ninguno)")
    c.add_argument("--max-time", type=float, default=None,
                   help="Tiempo máximo total en segundos; al agotarse devuelve lo rastreado (partial=true)")

    q = sub.add_parser("search", help="Busca en la web: título, URL y resumen de cada resultado")
    q.add_argument("query", nargs="+", help="Palabras a buscar")
    common(q, target=False)
    q.add_argument("--limit", type=_bounded(1, MAX_SEARCH_RESULTS), default=10,
                   help=f"Máximo de resultados (10; hasta {MAX_SEARCH_RESULTS})")
    q.add_argument("--page", type=_bounded(1, 100), default=1, help="Página de resultados; usa next_page (1)")
    q.add_argument("--site", help="Solo resultados de este dominio (añade site:dominio)")
    q.add_argument("--provider", choices=SEARCH_PROVIDERS, default=None,
                   help="Buscador (auto = SCRAPER_SEARXNG_URL > BRAVE_API_KEY > duckduckgo)")
    q.add_argument("--scrape", type=_bounded(0, MAX_SEARCH_SCRAPE), default=0, metavar="N",
                   help=f"Lee también las N primeras páginas encontradas (0; hasta {MAX_SEARCH_SCRAPE})")
    q.add_argument("--page-chars", type=_non_negative, default=2000,
                   help="Caracteres de Markdown por página leída con --scrape (2000; 0 = ninguno)")
    q.add_argument("--full", action="store_true", help="Con --scrape: página completa, no solo el contenido principal")
    qjs = q.add_mutually_exclusive_group()
    qjs.add_argument("--js", action="store_true", help="Con --scrape: forzar navegador")
    qjs.add_argument("--no-js", action="store_true", help="Con --scrape: nunca usar navegador")

    pl = sub.add_parser("places", help="Negocios y lugares cerca de un sitio (OpenStreetMap, DENUE del INEGI o Google Places API)")
    pl.add_argument("query", nargs="*", help="Qué buscar: categoría (cafeterías, farmacias...) o nombre")
    common(pl, target=False)
    pl.add_argument("--near", help="Dónde: \"Aguascalientes, México\", una colonia, una dirección...")
    pl.add_argument("--radius", type=_distance, default=None,
                    help="Radio alrededor de --near: 800, 800m o 2km (5km por defecto; máximo 50km)")
    pl.add_argument("--area", default=None,
                    help="Toda una ciudad o colonia (\"Aguascalientes, México\"): busca en su rectángulo completo")
    pl.add_argument("--estado", action="append", default=None,
                    help="Un estado de México entero (\"Aguascalientes\", \"Nuevo León\", \"CDMX\"): el DENUE "
                         "por actividad en todo el estado y Google Maps zona por zona dentro de su contorno. "
                         "Repetible: --estado Aguascalientes --estado Zacatecas")
    pl.add_argument("--municipio", action="append", default=None,
                    help="Con --estado: solo ese municipio o alcaldía (repetible): --municipio \"Jesús María\"")
    pl.add_argument("--bbox", type=_checked(parse_bbox), default=None,
                    help="Rectángulo minLat,minLon,maxLat,maxLon en lugar de --near/--radius")
    pl.add_argument("--tag", action="append", default=[], type=_checked(parse_osm_tag),
                    help="Etiqueta de OpenStreetMap, p. ej. shop=car_repair (repetible)")
    pl.add_argument("--limit", type=_bounded(1, MAX_PLACES_ALL), default=20,
                    help=f"Máximo de lugares (20; OSM hasta {MAX_PLACES_OSM}, DENUE y gmaps hasta {MAX_PLACES_DENUE}, todas hasta {MAX_PLACES_ALL}, Google API hasta 60)")
    pl.add_argument("--provider", choices=PLACES_PROVIDERS, default=None,
                    help="Fuente: auto (Google Places API si hay clave, DENUE si hay token, si no OpenStreetMap), "
                         "gmaps (Google Maps con navegador) o todas (todas juntas sin repetidos)")
    pl.add_argument("--keep-all", action="store_true",
                    help="No quitar los resultados que no parecen del giro (se marcan con relevant=false)")
    pl.add_argument("--no-synonyms", action="store_true",
                    help="Buscar solo la palabra escrita, sin los sinónimos del giro")
    pl.add_argument("--details", action="store_true",
                    help="Con gmaps/todas: abre la ficha de cada lugar para la dirección completa (más lento)")
    pl.add_argument("--max-time", type=float, default=None,
                    help="Con gmaps/todas: segundos máximos para Google Maps (1200 por defecto; 2400 con --estado)")
    pl.add_argument("--emails", action="store_true",
                    help="Visita la web de cada negocio (y hasta 3 páginas de contacto) para buscar correos, redes "
                         "sociales y WhatsApp; revisa que el dominio de cada correo reciba correo")
    pl.add_argument("--verify-emails", action="store_true",
                    help="Sin visitar webs: solo revisa en el DNS que los correos que ya trae la lista tengan un "
                         "dominio que recibe correo")
    pl.add_argument("--out", type=_out_file, action="append", default=None,
                    help="Guarda los lugares en .csv, .jsonl, .xlsx (Excel), .html (mapa) o .vcf (contactos); repetible")
    pl.add_argument("--compare", type=_prev_file, default=None,
                    help="Lista anterior (.csv o .jsonl de --out): marca los nuevos y añade los que ya no aparecen")
    pl.add_argument("--resume", action="store_true",
                    help="Continúa un recorrido de Google Maps que se cortó (tope de tiempo o bloqueo)")
    return p


async def run(args) -> dict:
    ttl = 0 if args.no_cache else args.cache_ttl
    async with Scraper(timeout=args.timeout, cache_ttl=ttl,
                       allow_private=True if args.allow_private else None, lang=args.lang) as s:
        if args.command == "scrape":
            render = True if args.js else (False if args.no_js else None)
            res = await s.scrape(
                args.url, render_js=render, only_main_content=not args.full,
                wait_for=args.wait_for, wait_ms=args.wait_ms,
                screenshot_path=args.screenshot, use_cache=not args.no_cache, actions=args.actions,
            )
            if res.get("success"):
                full = res.pop("markdown")
                if args.save:
                    Path(args.save).parent.mkdir(parents=True, exist_ok=True)
                    Path(args.save).write_text(full, encoding="utf-8")
                    res["saved_to"] = str(Path(args.save).resolve())
                if args.max_chars is not None:     # ventana por caracteres, si se pidió
                    page = paginate(full, args.offset, args.max_chars, expected_hash=args.content_hash)
                else:
                    page = paginate(full, args.offset, expected_hash=args.content_hash,
                                    max_tokens=args.max_tokens)
                if page.get("content_changed"):
                    note = ("La página cambió desde la llamada anterior (content_hash distinto): "
                            "los offsets previos ya no son fiables; vuelve a empezar desde offset 0.")
                    res["warning"] = f"{res['warning']} {note}" if res.get("warning") else note
                if args.no_links:
                    res.pop("links", None)
                    res.pop("external_links", None)
                else:
                    for k in ("links", "external_links"):
                        if k in res:
                            res[f"{k}_total"] = len(res[k])
                            res[k] = res[k][: args.max_links]
                # El Markdown va al final para que los metadatos se lean primero
                res = {**res, **{k: v for k, v in page.items() if k != "markdown"}, "markdown": page["markdown"]}
            return res
        if args.command == "search":
            return await s.search(
                " ".join(args.query), limit=args.limit, page=args.page, provider=args.provider,
                site=args.site, scrape_results=args.scrape, only_main_content=not args.full,
                render_js=True if args.js else (False if args.no_js else None),
                page_chars=args.page_chars, use_cache=not args.no_cache,
            )
        if args.command == "places":
            res = await s.places(
                " ".join(args.query), near=args.near, limit=args.limit, provider=args.provider,
                radius_m=args.radius, bbox=args.bbox, tags=args.tag, emails=args.emails,
                use_cache=not args.no_cache, area=args.area, details=args.details, max_time=args.max_time,
                estado=args.estado, municipio=args.municipio, keep_all=args.keep_all, synonyms=not args.no_synonyms,
                resume=args.resume, compare=args.compare, verify_emails=args.verify_emails,
            )
            if res.get("success") and args.out:
                where = (", ".join(res["municipios"]) + f" ({res.get('estado')})" if res.get("municipios")
                         else ", ".join(res.get("estados") or []) or res.get("estado") or res.get("area")
                         or res.get("near") or "")
                title = " ".join(args.query) + (f" — {where}" if where else "")
                rows = res["places"] + res.get("gone", [])      # los que ya no aparecen, al final
                saved, errors = [], []
                for out in args.out:
                    try:
                        saved.append(write_places_file(rows, out, title=title, provider=res.get("provider")))
                    except (OSError, ValueError) as e:
                        errors.append(f"No se pudo guardar {out}: {e}")
                if saved:
                    res["saved_to"] = saved[0] if len(saved) == 1 else saved
                if errors:
                    res["save_error"] = " ".join(errors)
            if res.get("success"):
                res = {k: v for k, v in res.items() if k not in ("places", "gone")} | {
                    "places": res["places"], **({"gone": res["gone"]} if "gone" in res else {})}
            return res
        if args.command == "map":
            return await s.map(args.url, search=args.search, limit=args.limit,
                               include_subdomains=args.subdomains, use_sitemap=not args.no_sitemap,
                               respect_robots=not args.ignore_robots, since=args.since, sort=args.sort)
        return await s.crawl(
            args.url, max_depth=args.max_depth, max_pages=args.max_pages,
            include=args.include, exclude=args.exclude, concurrency=args.concurrency,
            delay=args.delay, respect_robots=not args.ignore_robots,
            include_subdomains=args.subdomains, only_main_content=not args.full,
            render_js=True if args.js else (False if args.no_js else None), use_sitemap=args.use_sitemap,
            out_dir=args.out_dir, page_chars=args.page_chars, max_time=args.max_time,
        )


def main(argv: list[str] | None = None) -> int:
    # Windows: la consola suele usar cp1252; forzamos UTF-8 para acentos y emojis
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    argv = list(sys.argv[1:] if argv is None else argv)
    # Atajo: `cli.py URL` o `cli.py --js URL` equivalen a `cli.py scrape ...`
    if argv and argv[0] not in ("-h", "--help") and not any(a in COMMANDS for a in argv) and (
            not argv[0].startswith("-") or any(a.startswith(("http://", "https://", "file:")) for a in argv)
            or any(not a.startswith("-") and local_path(a) is not None for a in argv)):
        argv.insert(0, "scrape")
    try:
        args = build_parser().parse_args(argv)
    except ArgumentError as e:
        print(json.dumps({"success": False, "error": str(e)}, ensure_ascii=False, indent=2))
        return 1
    try:
        result = asyncio.run(run(args))
    except KeyboardInterrupt:
        result = {"success": False, "error": "Interrumpido"}
    except Exception as e:  # noqa: BLE001 - el agente siempre debe recibir JSON
        result = {"success": False, "url": getattr(args, "url", None), "error": f"{type(e).__name__}: {e}"}
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0 if result.get("success") else 1


if __name__ == "__main__":
    sys.exit(main())
