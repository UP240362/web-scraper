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

El código vive en el paquete webscraper/ (util, actions, content, tokens, search, contacts, places,
export, places_search y core). Este módulo es la fachada de siempre: reexporta todos sus nombres
para que `import scraper` y `from scraper import ...` sigan funcionando igual.
"""

from __future__ import annotations

import importlib

_MODULES = ("util", "actions", "content", "tokens", "search", "contacts", "places", "export",
            "places_search", "core")

for _name in _MODULES:
    globals().update({k: v for k, v in vars(importlib.import_module(f"webscraper.{_name}")).items()
                      if not k.startswith("__")})
del _name
