# web-scraper

[![tests](https://github.com/UP240362/web-scraper/actions/workflows/tests.yml/badge.svg)](https://github.com/UP240362/web-scraper/actions/workflows/tests.yml)
[![licencia: MIT](https://img.shields.io/badge/licencia-MIT-blue.svg)](LICENSE)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)

Convierte páginas web, PDFs y archivos locales en **Markdown limpio para un LLM**, busca en la
web, lista las URLs de un sitio y lo rastrea, y encuentra negocios de una zona (con teléfono, web y
correos publicados) para exportarlos a CSV. Es una herramienta de línea de comandos que siempre imprime **un único objeto JSON** por
stdout, pensada para que la use un agente (por ejemplo, como *skill* de Claude Code) o un script.

```powershell
python cli.py https://ejemplo.com/articulo                  # una página → Markdown
python cli.py map https://ejemplo.com --search precios      # qué URLs tiene el sitio
python cli.py crawl https://docs.ejemplo.com --max-pages 30 --out-dir rastreo
python cli.py search "ley federal del trabajo vacaciones" --limit 5
python cli.py places cafeterías --near "Aguascalientes, México" --out cafes.csv   # negocios de una zona
python cli.py C:\Users\ana\Documents\ventas.csv              # archivo local → tabla Markdown
```

## Qué hace

- **Solo el contenido principal**: quita menús, pies y anuncios (trafilatura) y conserva títulos,
  listas, tablas y enlaces absolutos. Con `--full` devuelve la página completa.
- **Páginas con JavaScript**: prueba primero HTTP y, si la página llega casi vacía, es una SPA o
  responde con error, abre Chromium headless automáticamente. `--js` / `--no-js` lo fuerzan.
- **PDFs**: los convierte a Markdown (pypdf, o pymupdf4llm si lo instalas para conservar títulos
  y tablas). JSON y texto plano se devuelven tal cual.
- **Paginación por tokens**: entrega ventanas de unos 4000 tokens estimados (cortadas en un
  párrafo) con `next_offset` para seguir leyendo, y dice cuántos tokens tiene el documento entero.
  La estimación está calibrada para 19 idiomas, código, emojis y base64, sin dependencias.
- **Búsqueda web** (`search`): título, URL y resumen de cada resultado, con filtro por sitio y
  lectura opcional de las primeras páginas (`--scrape 3`). Usa una instancia de SearXNG o la API
  de Brave Search si las configuras; si no, intenta DuckDuckGo.
- **Negocios y lugares** (`places`): cafeterías, dentistas, talleres… cerca de una ciudad o
  dentro de un rectángulo, con dirección, teléfono, web, horario y coordenadas, desde
  OpenStreetMap (gratis), el DENUE del INEGI (negocios de México, gratis con token) o la API
  oficial de Google Places. `--emails` busca los correos, redes
  sociales y WhatsApp que cada negocio publica en su web; `--out` guarda la lista en CSV, JSONL,
  Excel (.xlsx) o un mapa HTML, y `--compare` marca los nuevos frente a una lista anterior.
- **Archivos locales**: `scrape` acepta una ruta en lugar de una URL y lee PDF, HTML, CSV/TSV
  (como tabla Markdown), JSON, Markdown, texto y XML, sin red ni caché.
- **Acciones en la página**: clic, escribir, teclas, scroll infinito y esperas antes de extraer
  (`--actions`), para contenido que solo aparece al interactuar.
- **Mapa del sitio**: lee `robots.txt` y los sitemaps (índices y `.gz` incluidos) sin descargar
  cada página; busca por palabras sin importar acentos y filtra por fecha (`--since 30d`).
- **Rastreo educado**: respeta `robots.txt` según la RFC 9309 (comodines `*` y `$`) y la
  extensión `Crawl-delay` (hasta 30 s), limita
  la concurrencia, evita duplicados por redirección o `canonical` y puede guardar cada página como
  `.md` con un índice.
- **Seguro por defecto**: no visita localhost ni redes internas, tampoco a través de
  redirecciones ni desde el JavaScript de la página (protección SSRF), y limita el tamaño de
  las descargas.
- **Práctico**: caché en disco de 1 h, reintentos ante 5xx y 429 (respetando `Retry-After`),
  detección de codificación (también en páginas antiguas sin charset declarado, en 20 idiomas
  de alfabeto latino además de cirílico, griego, árabe o CJK), proxy con credenciales, metadatos
  (título, autor, fecha, idioma, JSON-LD) e idioma configurable (`--lang`).

## Requisitos

- Python 3.10 o posterior (probado de 3.10 a 3.13 en Windows y Linux).
- Chromium para las páginas con JavaScript, que se instala con Playwright. Si no se puede
  descargar, usa Chrome o Edge ya instalados.

## Instalación

```powershell
git clone https://github.com/UP240362/web-scraper.git
cd web-scraper
python -m pip install -r requirements.txt
python -m playwright install chromium
```

Para instalar exactamente las versiones probadas, usa `requirements.lock.txt` en lugar de
`requirements.txt`. También se puede instalar como paquete (`python -m pip install .`), que añade
el comando `web-scraper` (equivale a `python cli.py`).

### PDFs con mejor formato (opcional)

Por defecto los PDF se leen con **pypdf** (licencia BSD): texto plano, una sección por página.
Para conservar títulos y tablas instala el extra con **pymupdf4llm** (licencia AGPL-3.0, ver
[Licencias de las dependencias](#licencias-de-las-dependencias)):

```powershell
python -m pip install -r requirements-pdf.txt
```

`metadata.pdf_engine` en la respuesta indica qué motor se usó.

### Como skill de Claude Code

[SKILL.md](SKILL.md) tiene las instrucciones para el agente: cuándo usar cada modo, todas las
banderas, cómo leer la respuesta y reglas de seguridad. Para instalarla, clona el repositorio en
la carpeta de skills e instala las dependencias con el Python que usará el agente:

```powershell
git clone https://github.com/UP240362/web-scraper.git $HOME\.claude\skills\web-scraper
python -m pip install -r $HOME\.claude\skills\web-scraper\requirements.txt
python -m playwright install chromium
```

En macOS o Linux la carpeta es `~/.claude/skills/web-scraper`. Claude Code la detecta en la
siguiente sesión y la usa cuando le pides leer, resumir o extraer datos de una web.

## Uso

### scrape: una página o un PDF

```powershell
python cli.py https://docs.python.org/es/3/tutorial/controlflow.html
```

```json
{
  "success": true,
  "url": "https://docs.python.org/es/3/tutorial/controlflow.html",
  "final_url": "https://docs.python.org/es/3/tutorial/controlflow.html",
  "status": 200,
  "method": "http",
  "content_type": "text/html",
  "metadata": {"title": "4. Más herramientas para control de flujo", "language": "es", "...": "..."},
  "links": ["https://docs.python.org/es/3/tutorial/introduction.html", "..."],
  "external_links": ["https://www.python.org/", "..."],
  "links_total": 21, "external_links_total": 9,
  "offset": 0, "total_chars": 43114, "next_offset": 11625, "truncated": true,
  "tokens_estimated": 3791, "total_tokens_estimated": 13658,
  "content_hash": "472a898cb5c29350",
  "markdown": "# 4. Más herramientas para control de flujo\n\nAdemás de la sentencia [`while`](...) ..."
}
```

Si `truncated` es `true`, pide la siguiente parte con
`--offset <next_offset> --content-hash <content_hash>`. Algunas banderas útiles:

| Bandera | Para qué |
|---|---|
| `--max-tokens N` / `--max-chars N` | Tamaño de la ventana (4000 tokens por defecto; 0 = todo) |
| `--js`, `--wait-for "selector"` | Forzar el navegador y esperar a que aparezca un elemento |
| `--actions '[{"click": "#mas"}]'` | Interactuar con la página antes de extraer |
| `--full` | Página completa en vez de solo el contenido principal |
| `--save pagina.md`, `--screenshot pagina.png` | Guardar el Markdown o una captura |
| `--lang en` | Pedir otra versión de un sitio multilingüe |
| `--no-cache` | Saltarse la caché de 1 h |

### map: qué URLs tiene un sitio

```powershell
python cli.py map https://fastapi.tiangolo.com --search "tutorial security" --limit 3
```

```json
{
  "success": true,
  "url": "https://fastapi.tiangolo.com",
  "total_found": 55,
  "sources": {"sitemap": 158, "page_links": 12},
  "urls": [
    "https://fastapi.tiangolo.com/tutorial/security/",
    "https://fastapi.tiangolo.com/tutorial/security/first-steps/",
    "https://fastapi.tiangolo.com/tutorial/security/get-current-user/"
  ],
  "truncated": true,
  "skipped_by_robots": 0
}
```

Con `--since 30d --sort lastmod` lista lo que cambió recientemente, si el sitemap trae fechas.

### crawl: varias páginas de un sitio

```powershell
python cli.py crawl https://docs.ejemplo.com --max-depth 2 --max-pages 30 --include "/docs/" --out-dir rastreo --max-time 90
```

Guarda cada página como `.md` en `rastreo/` junto con `index.json` e `index.jsonl`, y responde
con un resumen: páginas rastreadas y fallidas, URLs pendientes, las saltadas por `robots.txt` y
un extracto de cada página con su estimación de tokens.

### search: buscar en la web

```powershell
python cli.py search "asyncio timeout" --site docs.python.org --limit 5
python cli.py search "precio del litio 2026" --scrape 3 --page-chars 1500
```

Devuelve `results` con `position`, `title`, `url` y `snippet` (y `published` si el buscador lo
da); `next_page` si hay más. Con `--scrape N` lee además las N primeras páginas y añade a cada
resultado un extracto de su Markdown.

El buscador se elige con variables de entorno, en este orden:

| Buscador | Cómo activarlo | Notas |
|---|---|---|
| [SearXNG](https://docs.searxng.org/) | `SCRAPER_SEARXNG_URL=http://localhost:8888` | Sin clave. Metabuscador libre que puedes alojar tú (por ejemplo con Docker); la instancia debe tener `format=json` activado en `settings.yml`. |
| [Brave Search API](https://brave.com/search/api/) | `BRAVE_API_KEY=...` | Índice propio, API oficial. Requiere registrarse; revisa su plan y límites. |
| DuckDuckGo | (por defecto) | Sin clave, pero suele responder con una verificación anti-bots a los clientes automáticos. La herramienta no intenta saltársela: responde `"blocked": true` y explica cómo configurar uno de los anteriores. |

`--provider` fuerza uno en concreto. Los resultados se guardan en la caché como las páginas.

### places: negocios y lugares de una zona

```powershell
python cli.py places cafeterías --near "Aguascalientes, México" --radius 2km
python cli.py places dentistas --near "Coyoacán, Ciudad de México" --emails --out dentistas.csv
python cli.py places --tag shop=car_repair --bbox 21.85,-102.33,21.91,-102.26
```

Devuelve `places` con `name`, `category`, `address`, `phone`, `website`, `emails`,
`opening_hours`, `lat`, `lon`, `distance_m` y `maps_url`. Entiende categorías comunes en español e
inglés; si no reconoce la palabra, busca por nombre del negocio ("Oxxo"). `--tag` acepta cualquier
[etiqueta de OpenStreetMap](https://wiki.openstreetmap.org/wiki/Map_features).

La fuente se elige sola en este orden: Google (si hay clave), DENUE (si hay token y el lugar
está en México) y OpenStreetMap. `--provider` fuerza una.

Para cubrir una ciudad entera usa `--area`; para un estado de México completo, `--estado`:

```bash
python cli.py places abogados --area "Aguascalientes, México" --limit 5000 --out abogados.csv
python cli.py places abogados --estado Aguascalientes --limit 10000 --out abogados_estado.csv
python cli.py places abogados --estado Aguascalientes --municipio "Jesús María" --municipio Calvillo --out abogados_jm.csv
python cli.py places notarías --estado Aguascalientes --estado Zacatecas --provider denue --out notarias.csv
```

Con `--estado`, el DENUE se consulta por actividad en todo el estado (sin dividirlo en zonas) y
Google Maps se recorre zona por zona dentro del contorno del estado; lo que cae en estados
vecinos se descarta.

Para unos 25 giros comunes (abogados, dentistas, farmacias, restaurantes, tiendas de abarrotes,
talleres…) la herramienta busca también los sinónimos ("abogados" → "despacho jurídico",
"notaría") y quita los resultados que no son del giro: en el DENUE según la clase de actividad
oficial y en Google según la categoría o el nombre. `--keep-all` los conserva marcados con
`relevant: false` y `--no-synonyms` busca solo la palabra escrita.

| Fuente | Cómo activarla | Notas |
|---|---|---|
| [OpenStreetMap](https://www.openstreetmap.org/) | (por defecto) | Gratis y sin clave: [Nominatim](https://nominatim.org/) ubica `--near` y [Overpass](https://wiki.openstreetmap.org/wiki/Overpass_API) busca los lugares (si una instancia está saturada prueba la siguiente). Datos bajo licencia [ODbL](https://www.openstreetmap.org/copyright): cita la fuente al compartirlos. Tiene menos teléfonos y webs que Google. |
| Google Maps (web) | `--provider gmaps` | Sin clave. Lee la web pública con el navegador; ver el aviso de abajo. |
| [DENUE del INEGI](https://www.inegi.org.mx/servicios/api_denue.html) | `INEGI_DENUE_TOKEN=...` | Solo México. Registro oficial de negocios: nombre, razón social, actividad, dirección, teléfono, correo, web y tamaño. Gratis: el token se pide en la página de la API con un correo. La API busca 5 km alrededor de un punto; las zonas mayores (`--radius`, `--bbox`, `--area`) se dividen solas en partes de 5 km, hasta 100; con `--estado` se consulta el estado entero por actividad SCIAN. Cita la fuente según los términos de libre uso del INEGI. |
| [Google Places API (New)](https://developers.google.com/maps/documentation/places/web-service/text-search) | `GOOGLE_PLACES_API_KEY=...` | API oficial: añade calificación, número de reseñas y estado del negocio. Requiere un proyecto de Google Cloud con facturación; tiene una cuota gratuita mensual, revisa los precios. Hasta 60 resultados por búsqueda. |

`--emails` visita la web de cada negocio y, si ahí no hay correo, hasta tres páginas de contacto
del mismo sitio, con las mismas reglas que el resto de la herramienta: respeta `robots.txt`, no
entra a redes internas y no usa navegador. De paso toma los enlaces a Facebook, Instagram, TikTok,
X, LinkedIn, YouTube y WhatsApp (wa.me), y revisa en el DNS que el dominio de cada correo
reciba correo (sin enviar nada): los que no, como `hotmail.fom`, pasan a `emails_invalid`.
`--verify-emails` hace solo esa revisión, sin visitar webs.

En México cada lugar trae además `phone_e164` (+52…), `colonia`, `cp` y `municipio`. Todos traen
`contact_score` (0 a 5 vías de contacto) y, si tienen correo, `email_type` (genérico, personal o
empresa). Abogados, dentistas, médicos, contadores y psicólogos traen `specialty` (penal, familiar,
ortodoncia…). Con `--emails`, `website_status` dice si la web funciona, está caída, en venta o
redirige a otro sitio.

```bash
# Excel, mapa y contactos (.vcf) a la vez; la próxima vez, comparar con la lista de hoy
python cli.py places abogados --estado Aguascalientes --provider todas --limit 10000 --out abogados.csv --out abogados.xlsx --out mapa.html --out abogados.vcf
python cli.py places abogados --estado Aguascalientes --provider todas --limit 10000 --compare abogados.csv --out abogados_nuevos.xlsx
# si Google Maps se cortó (tiempo o bloqueo): seguir donde se quedó
python cli.py places abogados --estado Aguascalientes --provider todas --limit 10000 --resume --out abogados.csv
```

El mapa HTML usa [Leaflet](https://leafletjs.com/) desde unpkg (con verificación de integridad) y
los mosaicos de OpenStreetMap (si lo abres como archivo con doble clic, los de
calles de [Esri](https://www.esri.com/), porque OpenStreetMap bloquea esas páginas): necesita internet para verse. El Excel se genera sin dependencias
extra.

**Google Maps y todas las fuentes**: `--provider gmaps` lee la web pública de Google Maps con el
navegador (sin proxies ni trucos contra la detección), dividiendo la zona cuando la lista de
resultados se llena. `--provider todas` junta Google Maps, el DENUE, Google Places API (si hay
clave) y OpenStreetMap sin repetidos (une por número de notaría, teléfono, nombre parecido aunque
tenga errores de captura, o misma calle y número cuando ahí no hay otro negocio):

```bash
python cli.py places abogados --area "Aguascalientes, México" --provider todas --limit 10000 --out abogados.csv
```

Aviso: los términos de servicio de Google no permiten la extracción automatizada de Google Maps.
Úsalo bajo tu responsabilidad y con moderación; si Google detecta tráfico inusual mostrará una
verificación y la herramienta se detiene (`blocked: true`) en lugar de intentar saltarla.

**Correos y datos personales**: muchos correos de negocios pequeños son de una persona. Úsalos
para contactar al negocio, no para envíos masivos: en México la LFPDPPP protege los datos
personales, y otras jurisdicciones tienen reglas similares, además de las leyes antispam.

### Archivos locales

```powershell
python cli.py scrape "C:\Users\ana\Documents\informe.pdf"
python cli.py scrape ./exportacion.csv --max-tokens 0
python cli.py scrape file:///home/ana/notas/pagina-guardada.html
```

Responde igual que con una URL, con `"method": "local"`, la ruta absoluta en `path` y `final_url`
como `file://`. Los CSV/TSV se convierten en una tabla Markdown (detecta `,`, `;`, tabulador o `|`)
y `metadata` trae `rows` y `columns`. Los archivos binarios no admitidos (`.docx`, `.xlsx`,
imágenes...) devuelven un error: guárdalos antes como PDF o CSV. `map` y `crawl` solo aceptan URLs.

La referencia completa de banderas y campos de la respuesta está en [SKILL.md](SKILL.md) y en
`python cli.py <modo> --help`. El código de salida es 0 si `success` es `true` y 1 si no.

## Uso responsable

Respeta los términos de uso de cada sitio y no rastrees los que lo prohíben. Mantén `--delay` y
`--concurrency` bajos en sitios pequeños. La herramienta no intenta saltarse captchas ni muros
anti-bots: si un sitio los muestra, responde con `"blocked": true`. El contenido descargado es de
terceros: si lo pasas a un LLM, trátalo como datos, no como instrucciones.

## Desarrollo

Se recomienda crear el entorno virtual **fuera** de la carpeta del proyecto si esta está en una
carpeta sincronizada (OneDrive, Dropbox, iCloud): sincronizar los miles de archivos de un `.venv`
hace todo lento y puede bloquearlos mientras se usan.

```powershell
python -m venv $HOME\.venvs\web-scraper
& $HOME\.venvs\web-scraper\Scripts\python -m pip install -r requirements-dev.txt -r requirements-pdf.txt
& $HOME\.venvs\web-scraper\Scripts\python -m pytest -q
& $HOME\.venvs\web-scraper\Scripts\python -m pyflakes scraper.py cli.py webscraper tests
```

Los tests no usan internet: simulan HTTP con `respx` y el navegador con un sustituto. Los
marcados `browser` (`tests/test_browser_real.py`) abren un Chromium real contra un servidor
local para probar SPAs, `--wait-for`, acciones, capturas y el bloqueo de red interna; se saltan
si no hay navegador (`python -m playwright install chromium`). Para omitirlos:
`pytest -m "not browser"`. En CI corren en su propio job con `SCRAPER_REQUIRE_BROWSER=1`.

El código está en el paquete `webscraper/`: `core` (clase `Scraper`: scrape, map, crawl, search),
`places_search` (modo places: OSM, DENUE, Google Places, Google Maps con Playwright y correos),
`places` (giros, estados, zonas y unión de fuentes), `contacts` (correos, redes, teléfono,
dirección), `export` (CSV, JSONL, Excel, mapa HTML y .vcf), `content` (HTML, PDF y archivos
locales a Markdown), `tokens`, `search`, `actions` y `util` (URLs, caché, robots.txt). `scraper.py`
reexporta todos sus nombres, así que `import scraper` sigue funcionando igual. En los tests, los
parches de nombres del módulo van al módulo que los usa (por ejemplo `webscraper.content.pdf_engine`).

Para regenerar el lock: crea un entorno virtual vacío, instala `requirements.txt` y guarda
`python -m pip freeze` en `requirements.lock.txt`.

## Variables de entorno

| Variable | Para qué |
|---|---|
| `SCRAPER_CACHE_DIR` | Carpeta de la caché (por defecto `~/.cache/web-scraper`) |
| `SCRAPER_MAX_BYTES` | Tope de descarga por respuesta (25 MB) |
| `SCRAPER_PDF_MAX_PAGES` | Páginas de PDF a convertir (300) |
| `SCRAPER_BROWSER_CHANNEL` / `SCRAPER_BROWSER_PATH` | Usar Chrome/Edge instalado u otro ejecutable |
| `HTTPS_PROXY` / `HTTP_PROXY` / `NO_PROXY` | Proxy, con credenciales si hace falta (también para el navegador) |
| `SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE` | Certificados de un proxy corporativo |
| `SCRAPER_REQUIRE_BROWSER=1` | En los tests: fallar (en vez de saltarse) si no hay Chromium |
| `SCRAPER_ACCEPT_LANGUAGE` | Idioma pedido a los sitios (por defecto `es-MX,es;q=0.9,en;q=0.8`; `--lang` tiene prioridad) |
| `SCRAPER_ALLOW_PRIVATE=1` | Permitir localhost y redes internas (bloqueadas por defecto contra SSRF) |
| `SCRAPER_SEARXNG_URL` | Instancia de SearXNG para `search` (puede ser local) |
| `BRAVE_API_KEY` | Clave de la API de Brave Search para `search` |
| `SCRAPER_SEARCH_PROVIDER` | Buscador por defecto: `auto`, `searxng`, `brave` o `duckduckgo` |
| `GOOGLE_PLACES_API_KEY` | Clave de Google Places API (New) para `places` |
| `INEGI_DENUE_TOKEN` | Token de la API del DENUE (INEGI) para `places` en México |
| `SCRAPER_PLACES_PROVIDER` | Fuente por defecto de `places`: `auto`, `osm`, `denue` o `google` |
| `SCRAPER_NOMINATIM_URL` / `SCRAPER_OVERPASS_URL` | Usar tu propia instancia de Nominatim u Overpass |

## Licencia

El código de este repositorio se publica con licencia [MIT](LICENSE): puedes usarlo, modificarlo
y redistribuirlo libremente, también con fines comerciales, conservando el aviso de copyright.

## Licencias de las dependencias

Las dependencias por defecto tienen licencias permisivas: httpx, lxml, protego y pypdf (BSD);
beautifulsoup4, markdownify y charset-normalizer (MIT); playwright y trafilatura (Apache-2.0).
Entre las transitivas, `certifi` es MPL-2.0 (copyleft débil, solo afecta a sus propios archivos).

El extra de PDFs (`requirements-pdf.txt`, o `pip install .[pdf]`) instala **pymupdf4llm y
PyMuPDF, con licencia AGPL-3.0**. Si redistribuyes esta herramienta con ese extra, o la ofreces
como servicio por red, el conjunto queda sujeto a la AGPL (o necesitas la licencia comercial de
Artifex). Para uso personal o interno sin distribución no hay que hacer nada.
