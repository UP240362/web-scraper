---
name: web-scraper
description: Convierte páginas web y PDFs en Markdown limpio, lista las URLs de un sitio y lo rastrea. Úsala para leer, resumir o extraer datos de una URL o de varias páginas de un sitio.
---

# Web scraper (tipo Firecrawl)

Herramienta local en Python que convierte la web en Markdown listo para un LLM. Tiene tres modos:
`scrape` (una URL), `map` (lista las URLs de un sitio) y `crawl` (recorre el sitio). Siempre
imprime **un único objeto JSON por stdout**. El código de salida es 0 si `success` es true y 1 si no.

Los scripts (`cli.py`, `scraper.py`, `requirements.txt`) están en la misma carpeta que este archivo.
Llámala con la ruta completa, por ejemplo `python "<carpeta-de-la-skill>/cli.py" ...`.

## Instalación (una sola vez)

```bash
pip install -r requirements.txt
playwright install chromium
```

Si `playwright install` no puede descargar Chromium, el script intenta usar Chrome o Edge ya
instalados. También puedes fijarlo con `SCRAPER_BROWSER_CHANNEL=chrome` o `msedge`, o con
`SCRAPER_BROWSER_PATH=<ruta al ejecutable>`.

## Qué modo usar

| Necesitas | Modo |
|---|---|
| Leer, resumir o extraer datos de **una** página o PDF | `scrape` |
| Saber qué páginas tiene un sitio, o encontrar la URL correcta | `map` (con `--search`) |
| Contenido de **varias** páginas de un sitio (docs, blog, catálogo) | `crawl`, o `map` y luego `scrape` de las URLs elegidas |

Prefiere `map` y luego `scrape` selectivo sobre `crawl` cuando solo necesitas algunas páginas: es
más rápido y gasta menos contexto.

## scrape

```bash
python cli.py scrape https://ejemplo.com/articulo
python cli.py https://ejemplo.com/articulo            # atajo equivalente
```

| Bandera | Para qué |
|---|---|
| `--max-chars N` | Tamaño de la ventana de Markdown (15000 por defecto; 0 = todo) |
| `--offset N` | Leer la siguiente parte: pasa el `next_offset` de la respuesta anterior |
| `--js` / `--no-js` | Forzar o prohibir el navegador. Por defecto es automático |
| `--wait-for "selector"` | Esperar un elemento CSS (activa el navegador) |
| `--wait-ms N` | Espera extra tras cargar, en ms (solo navegador) |
| `--full` | Página completa (menús, pies) en vez de solo el contenido principal |
| `--screenshot ruta.png` | Captura de página completa |
| `--save ruta.md` | Guarda el Markdown completo en un archivo |
| `--no-links`, `--max-links N` | Quitar o limitar las listas de enlaces |
| `--no-cache`, `--cache-ttl S` | La caché en disco dura 1 h por defecto |

Cómo funciona: primero intenta HTTP. Si la página trae poco texto visible (menos de unos 200
caracteres), parece una SPA (`<div id="root"></div>`, `__NEXT_DATA__`…), responde 403/429 o hace
timeout, abre Chromium headless y espera a `networkidle` con un tope de tiempo. Los PDF se detectan
por content-type y se convierten con pymupdf4llm.

### Cómo leer la respuesta

```json
{
  "success": true,
  "url": "...", "final_url": "...", "status": 200,
  "method": "http | browser",
  "content_type": "text/html",
  "metadata": {"title": "...", "author": "...", "date": "...", "description": "...",
               "language": "es", "og_image": "...", "canonical": "...", "json_ld": [ ... ]},
  "links": ["enlaces internos normalizados"], "links_total": 42,
  "external_links": ["..."], "external_links_total": 7,
  "offset": 0, "total_chars": 48210, "next_offset": 14873, "truncated": true,
  "markdown": "# Título\n\n..."
}
```

- **Paginación:** si `truncated` es true, hay más texto. Repite con `--offset <next_offset>` solo si
  lo necesitas. Cuando `next_offset` es null ya leíste todo.
- **Error:** `success: false` trae `error` y, si lo hubo, `status`. Un 404 no tiene arreglo.
  Con `"blocked": true` el sitio mostró un captcha o un muro anti-bots: dilo al usuario y busca
  otra fuente. No intentes saltarte la protección.
- `cached: true` indica que vino de la caché. Usa `--no-cache` si el usuario pide datos al minuto.
- `metadata.date` es una estimación de trafilatura; verifícala en el texto si es importante.

## map

```bash
python cli.py map https://ejemplo.com --search "precios planes" --limit 100
```

Lee `robots.txt`, los `sitemap.xml` (incluidos índices y `.gz`) y los enlaces de la portada, sin
descargar cada página. Responde con `urls`, `total_found`, `sources` (cuántas salieron de cada
fuente) y `truncated`. Con `--search`, las URLs se ordenan por cuántas palabras contienen y se
descartan las que no contienen ninguna. Otras banderas: `--subdomains` y `--no-sitemap`.

## crawl

```bash
python cli.py crawl https://docs.ejemplo.com --max-depth 2 --max-pages 30 \
  --include "/docs/" --exclude "/blog/" --out-dir ./rastreo
```

| Bandera | Por defecto | Para qué |
|---|---|---|
| `--max-depth` | 2 | Saltos desde la URL inicial |
| `--max-pages` | 20 | Tope de páginas |
| `--include REGEX` / `--exclude REGEX` | — | Filtros sobre la URL completa (repetibles) |
| `--concurrency` | 3 | Peticiones simultáneas |
| `--delay` | 0.5 | Pausa en segundos tras cada página, por cortesía |
| `--use-sitemap` | no | Sembrar la cola con el sitemap |
| `--out-dir` | — | Guarda cada página como `.md` más un `index.json` |
| `--page-chars` | 2000 | Caracteres de Markdown por página dentro del JSON |
| `--ignore-robots`, `--subdomains`, `--full`, `--js` | — | Igual que en los otros modos |

Respeta `robots.txt` por defecto. Responde con `pages_crawled`, `pages_failed`, `pending_urls`
(lo que quedó sin visitar por el límite), `skipped_by_robots` y `pages` (cada una con `url`,
`depth`, `title`, `chars`, `markdown` recortado y `file` si usaste `--out-dir`).

**Para más de unas 10 páginas usa siempre `--out-dir`** y lee después solo los archivos que
necesites. Así no llenas el contexto.

## Extracción estructurada

No hay otro LLM dentro del script: tú haces la extracción.

1. Haz `scrape` de la página (o `crawl` con `--out-dir` para varias).
2. Mira primero `metadata.json_ld`. Muchas tiendas, recetas y artículos ya traen los datos
   estructurados (precio, SKU, autor, fecha).
3. Llena el esquema que pidió el usuario con datos del Markdown. Usa `null` para lo que no
   aparezca; no inventes valores.
4. Si hay muchas páginas, extrae de cada archivo y junta el resultado en un JSON o CSV.

## Buenas prácticas

- Empieza con el `--max-chars` por defecto y pagina solo si hace falta.
- Si el Markdown sale vacío o es solo un menú, reintenta con `--js` y, si hace falta,
  `--wait-for` con el selector del contenido.
- Mantén `--delay` y `--concurrency` bajos en sitios pequeños. No rastrees sitios que lo prohíban.
- En Windows funciona igual con `python` o `py`. La salida siempre está en UTF-8.
