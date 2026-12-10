# web-scraper

Convierte páginas web y PDFs en Markdown limpio para un LLM, lista las URLs de un sitio y lo
rastrea. Siempre imprime un único objeto JSON por stdout. Las instrucciones para el agente
(modos, banderas, cómo leer la respuesta) están en [SKILL.md](SKILL.md).

## Instalación

```powershell
python -m pip install -r requirements.txt
python -m playwright install chromium
```

Para instalar exactamente las versiones probadas, usa `requirements.lock.txt` en lugar de
`requirements.txt`. También se puede instalar como paquete (`python -m pip install .`), que añade
el comando `web-scraper` (equivale a `python cli.py`).

### PDFs con mejor formato (opcional)

Por defecto los PDF se leen con **pypdf** (licencia BSD): texto plano, una sección por página.
Para conservar títulos y tablas instala el extra con **pymupdf4llm**:

```powershell
python -m pip install -r requirements-pdf.txt
```

`metadata.pdf_engine` en la respuesta indica qué motor se usó.

## Desarrollo

Se recomienda crear el entorno virtual **fuera** de la carpeta del proyecto si esta está en una
carpeta sincronizada (OneDrive, Dropbox, iCloud): sincronizar los miles de archivos de un `.venv`
hace todo lento y puede bloquearlos mientras se usan.

```powershell
python -m venv $HOME\.venvs\web-scraper
& $HOME\.venvs\web-scraper\Scripts\python -m pip install -r requirements-dev.txt -r requirements-pdf.txt
& $HOME\.venvs\web-scraper\Scripts\python -m pytest -q
& $HOME\.venvs\web-scraper\Scripts\python -m pyflakes scraper.py cli.py tests
```

Los tests no usan internet: simulan HTTP con `respx` y el navegador con un sustituto. Los
marcados `browser` (`tests/test_browser_real.py`) abren un Chromium real contra un servidor
local para probar SPAs, `--wait-for`, acciones, capturas y el bloqueo de red interna; se saltan
si no hay navegador (`python -m playwright install chromium`). Para omitirlos:
`pytest -m "not browser"`. En CI corren en su propio job con `SCRAPER_REQUIRE_BROWSER=1`.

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
