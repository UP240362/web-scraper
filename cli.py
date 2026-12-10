"""
Interfaz de línea de comandos para agentes. Siempre imprime JSON por stdout.

  python cli.py scrape URL [--offset N] [--max-chars N] [--js|--no-js] [--full] ...
  python cli.py map URL [--search "palabras"] [--limit N]
  python cli.py crawl URL [--max-depth N] [--max-pages N] [--include REGEX] [--exclude REGEX] ...

Atajo: `python cli.py URL` equivale a `python cli.py scrape URL`.
Código de salida: 0 si success=true, 1 si hubo error (el JSON trae "error").
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from scraper import Scraper, paginate  # noqa: E402

COMMANDS = {"scrape", "map", "crawl"}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cli.py", description="Scraper tipo Firecrawl: web a Markdown para LLMs.")
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp):
        sp.add_argument("url", help="URL objetivo (http/https)")
        sp.add_argument("--timeout", type=float, default=20.0, help="Timeout HTTP en segundos (20)")
        sp.add_argument("--cache-ttl", type=int, default=3600, help="Segundos de vida de la caché; 0 la desactiva (3600)")
        sp.add_argument("--no-cache", action="store_true", help="Ignora la caché y descarga de nuevo")

    s = sub.add_parser("scrape", help="Una URL (HTML o PDF) a Markdown limpio")
    common(s)
    js = s.add_mutually_exclusive_group()
    js.add_argument("--js", action="store_true", help="Forzar navegador (Playwright)")
    js.add_argument("--no-js", action="store_true", help="Nunca usar navegador")
    s.add_argument("--full", action="store_true", help="Página completa, no solo el contenido principal")
    s.add_argument("--max-chars", type=int, default=15000, help="Tamaño de la ventana de Markdown (15000; 0 = todo)")
    s.add_argument("--offset", type=int, default=0, help="Posición inicial; usa next_offset de la respuesta anterior")
    s.add_argument("--wait-for", help="Selector CSS a esperar (activa el navegador)")
    s.add_argument("--wait-ms", type=int, default=0, help="Espera extra tras cargar, en ms (solo navegador)")
    s.add_argument("--screenshot", help="Guarda una captura de página completa en esta ruta .png")
    s.add_argument("--no-links", action="store_true", help="No incluir listas de enlaces")
    s.add_argument("--max-links", type=int, default=100, help="Máximo de enlaces por lista (100)")
    s.add_argument("--save", help="Guarda el Markdown completo en este archivo .md")

    m = sub.add_parser("map", help="Lista las URLs de un sitio sin descargarlas (sitemap + enlaces)")
    common(m)
    m.add_argument("--search", help="Filtra/ordena URLs que contengan estas palabras")
    m.add_argument("--limit", type=int, default=500, help="Máximo de URLs (500)")
    m.add_argument("--subdomains", action="store_true", help="Incluir subdominios")
    m.add_argument("--no-sitemap", action="store_true", help="No leer robots.txt/sitemap.xml")

    c = sub.add_parser("crawl", help="Recorre un sitio (BFS) y convierte cada página a Markdown")
    common(c)
    c.add_argument("--max-depth", type=int, default=2, help="Profundidad máxima desde la URL inicial (2)")
    c.add_argument("--max-pages", type=int, default=20, help="Límite de páginas (20)")
    c.add_argument("--include", action="append", default=[], help="Regex que la URL debe cumplir (repetible)")
    c.add_argument("--exclude", action="append", default=[], help="Regex que descarta URLs (repetible)")
    c.add_argument("--concurrency", type=int, default=3, help="Peticiones simultáneas (3)")
    c.add_argument("--delay", type=float, default=0.5, help="Pausa en segundos tras cada página (0.5)")
    c.add_argument("--ignore-robots", action="store_true", help="No respetar robots.txt")
    c.add_argument("--subdomains", action="store_true", help="Incluir subdominios")
    c.add_argument("--full", action="store_true", help="Página completa, no solo el contenido principal")
    c.add_argument("--js", action="store_true", help="Forzar navegador en todas las páginas")
    c.add_argument("--use-sitemap", action="store_true", help="Sembrar la cola con las URLs del sitemap")
    c.add_argument("--out-dir", help="Carpeta donde guardar cada página como .md + index.json")
    c.add_argument("--page-chars", type=int, default=2000,
                   help="Caracteres de Markdown por página en el JSON (2000; 0 = ninguno)")
    return p


async def run(args) -> dict:
    ttl = 0 if args.no_cache else args.cache_ttl
    async with Scraper(timeout=args.timeout, cache_ttl=ttl) as s:
        if args.command == "scrape":
            render = True if args.js else (False if args.no_js else None)
            res = await s.scrape(
                args.url, render_js=render, only_main_content=not args.full,
                wait_for=args.wait_for, wait_ms=args.wait_ms,
                screenshot_path=args.screenshot, use_cache=not args.no_cache,
            )
            if res.get("success"):
                full = res.pop("markdown")
                if args.save:
                    Path(args.save).parent.mkdir(parents=True, exist_ok=True)
                    Path(args.save).write_text(full, encoding="utf-8")
                    res["saved_to"] = str(Path(args.save).resolve())
                page = paginate(full, args.offset, args.max_chars)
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
        if args.command == "map":
            return await s.map(args.url, search=args.search, limit=args.limit,
                               include_subdomains=args.subdomains, use_sitemap=not args.no_sitemap)
        return await s.crawl(
            args.url, max_depth=args.max_depth, max_pages=args.max_pages,
            include=args.include, exclude=args.exclude, concurrency=args.concurrency,
            delay=args.delay, respect_robots=not args.ignore_robots,
            include_subdomains=args.subdomains, only_main_content=not args.full,
            render_js=True if args.js else None, use_sitemap=args.use_sitemap,
            out_dir=args.out_dir, page_chars=args.page_chars,
        )


def main(argv: list[str] | None = None) -> int:
    # Windows: la consola suele usar cp1252; forzamos UTF-8 para acentos y emojis
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] not in COMMANDS and not argv[0].startswith("-"):
        argv.insert(0, "scrape")
    args = build_parser().parse_args(argv)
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
