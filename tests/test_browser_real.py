"""Tests con un Chromium de verdad contra un servidor HTTP local.

Se saltan si no hay navegador (``python -m playwright install chromium``). Para que la falta de
navegador sea un error, como en CI: ``SCRAPER_REQUIRE_BROWSER=1``. Para omitirlos:
``pytest -m "not browser"``."""
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from scraper import Scraper

pytestmark = pytest.mark.browser

FILLER = "<p>" + ("Texto de relleno para que la página tenga contenido suficiente. " * 15) + "</p>"

PAGES = {
    # Todo el contenido lo pinta JavaScript: por HTTP solo hay un <div id="root"> vacío
    "/spa": """<html><head><title>SPA</title></head><body><div id="root"></div><script>
        document.getElementById('root').innerHTML = '<main><h1>Hecho con JavaScript</h1>' +
          '<p>' + 'Contenido generado en el navegador por la aplicación. '.repeat(20) + '</p></main>';
        </script></body></html>""",
    "/tarde": """<html><head><title>Tarde</title></head><body><main>%s<div id="slot"></div></main><script>
        setTimeout(() => { document.getElementById('slot').innerHTML = '<p class="listo">Llegó tarde</p>'; }, 700);
        </script></body></html>""" % FILLER,
    "/acciones": """<html><head><title>Acciones</title></head><body><main>%s
        <button id="mas" onclick="document.getElementById('extra').innerHTML += '<p>Elemento cargado con el botón</p>'">Cargar más</button>
        <div id="extra"></div>
        <input id="q"><div id="res"></div>
        <script>
          document.getElementById('q').addEventListener('keydown', e => {
            if (e.key === 'Enter') document.getElementById('res').textContent = 'Buscaste: ' + e.target.value;
          });
        </script></main></body></html>""" % FILLER,
    "/infinito": """<html><head><title>Infinito</title></head><body><main><div id="lista">
        <div style="min-height: 2000px">%s</div></div></main><script>
        let n = 0;
        window.addEventListener('scroll', () => {
          if (n < 3 && window.innerHeight + window.scrollY >= document.body.scrollHeight - 50) {
            n++;
            const p = document.createElement('p');
            p.textContent = 'Bloque infinito ' + n;
            p.style.height = '1500px';
            document.getElementById('lista').appendChild(p);
          }
        });
        </script></body></html>""" % FILLER,
    "/idioma": """<html><head><title>Idioma</title></head><body><main>%s<p id="lang"></p></main><script>
        document.getElementById('lang').textContent = 'navigator.language=' + navigator.language;
        </script></body></html>""" % FILLER,
    # Su JavaScript intenta leer una URL de la red interna; el scraper debe cortarla
    "/espia": """<html><head><title>Espía</title></head><body><main>%s<p id="out">esperando</p></main><script>
        fetch('http://localhost:PORT/secreto').then(r => r.text())
          .then(t => document.getElementById('out').textContent = 'FILTRADO ' + t)
          .catch(() => document.getElementById('out').textContent = 'bloqueado');
        </script></body></html>""" % FILLER,
    "/secreto": "credenciales-internas",
    # Su JavaScript pide una URL del propio sitio que redirige a la red interna
    "/espia-salto": """<html><head><title>Espía 2</title></head><body><main>%s<p id="out">esperando</p></main><script>
        fetch('/salto').then(r => r.text())
          .then(t => document.getElementById('out').textContent = 'FILTRADO ' + t)
          .catch(() => document.getElementById('out').textContent = 'bloqueado');
        </script></body></html>""" % FILLER,
    # Formulario cuyo resultado tarda: pulsar Enter sin selector debe esperar a la página nueva
    "/form": """<html><head><title>Form</title></head><body><main>%s
        <form action="/resultado"><input id="q" name="q" autofocus></form></main></body></html>""" % FILLER,
    "/resultado": """<html><head><title>Resultado</title></head><body><main>%s
        <h1>Página de resultados</h1></main></body></html>""" % FILLER,
    # Clic que navega con un pequeño retraso (setTimeout) a una página que no existe (404)
    "/enlaces": """<html><head><title>Enlaces</title></head><body><main>%s
        <button id="tarde" onclick="setTimeout(() => location.href = '/resultado', 80)">Ir</button>
        <a id="roto" href="/no-existe">roto</a></main></body></html>""" % FILLER,
}
SLOW = {"/resultado": 1.2}
# Redirecciones: una pública que acaba en la red interna y otra normal dentro del sitio
REDIRECTS = {"/salto": "http://localhost:PORT/secreto", "/salto-ok": "/resultado"}


class _Handler(BaseHTTPRequestHandler):
    hits: list = []

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        type(self).hits.append(path)
        if path in REDIRECTS:
            self.send_response(302)
            self.send_header("Location", REDIRECTS[path].replace("PORT", str(self.server.server_address[1])))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path in SLOW:
            import time
            time.sleep(SLOW[path])
        body = PAGES.get(path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        body = body.replace("PORT", str(self.server.server_address[1])).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain" if path == "/secreto" else "text/html; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def server():
    _Handler.hits = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture(scope="module")
def browser_ok():
    """Comprueba una vez si se puede abrir un navegador."""
    import asyncio

    async def probe():
        s = Scraper(cache_ttl=0)
        try:
            await s._get_browser()
            return None
        except Exception as e:  # noqa: BLE001
            return str(e)
        finally:
            await s.close()

    error = asyncio.run(probe())
    if error:
        if os.environ.get("SCRAPER_REQUIRE_BROWSER"):
            pytest.fail(f"SCRAPER_REQUIRE_BROWSER=1 pero no se pudo abrir el navegador: {error}")
        pytest.skip(f"Sin navegador: {error[:150]}")


@pytest.fixture
def scraper_local(browser_ok):
    # El servidor de prueba vive en 127.0.0.1: hay que permitir direcciones internas
    return Scraper(cache_ttl=0, allow_private=True)


async def test_spa_escalates_to_browser(server, scraper_local):
    async with scraper_local as s:
        r = await s.scrape(f"{server}/spa")
    assert r["success"] and r["method"] == "browser"
    assert "Hecho con JavaScript" in r["markdown"]


async def test_wait_for_late_content(server, scraper_local):
    async with scraper_local as s:
        r = await s.scrape(f"{server}/tarde", wait_for=".listo")
    assert r["success"] and r["method"] == "browser" and "Llegó tarde" in r["markdown"]


async def test_click_type_and_press(server, scraper_local):
    acts = [{"click": "#mas"}, {"click": "#mas"}, {"type": "#q", "text": "gatos"}, {"press": "Enter", "selector": "#q"}]
    async with scraper_local as s:
        r = await s.scrape(f"{server}/acciones", actions=acts, only_main_content=False)
    assert r["success"] and r["actions_done"] == 4 and r["actions_total"] == 4
    assert r["markdown"].count("Elemento cargado con el botón") == 2
    assert "Buscaste: gatos" in r["markdown"]
    assert "warning" not in r


async def test_press_enter_waits_for_slow_navigation(server, scraper_local):
    acts = [{"type": "#q", "text": "gatos"}, {"press": "Enter"}]
    async with scraper_local as s:
        r = await s.scrape(f"{server}/form", actions=acts, only_main_content=False)
    assert r["success"] and r["actions_done"] == 2
    assert r["final_url"].endswith("/resultado?q=gatos") and "Página de resultados" in r["markdown"]


async def test_delayed_click_navigation_is_followed(server, scraper_local):
    async with scraper_local as s:
        r = await s.scrape(f"{server}/enlaces", actions=[{"click": "#tarde"}], only_main_content=False)
    assert r["success"] and r["final_url"].endswith("/resultado") and "Página de resultados" in r["markdown"]


async def test_status_comes_from_page_reached_by_actions(server, scraper_local):
    async with scraper_local as s:
        r = await s.scrape(f"{server}/enlaces", actions=[{"click": "#roto"}], only_main_content=False)
    assert not r["success"] and r["status"] == 404 and r["final_url"].endswith("/no-existe")


async def test_scroll_bottom_infinite(server, scraper_local):
    async with scraper_local as s:
        r = await s.scrape(f"{server}/infinito", actions=[{"scroll": "bottom"}], only_main_content=False)
    assert r["success"] and r["actions_done"] == 1
    for n in (1, 2, 3):
        assert f"Bloque infinito {n}" in r["markdown"]


async def test_failed_action_returns_page_with_warning(server, browser_ok):
    async with Scraper(cache_ttl=0, allow_private=True, timeout=2) as s:
        r = await s.scrape(f"{server}/acciones", actions=[{"click": "#mas"}, {"click": "#no-existe"}],
                           only_main_content=False)
    assert r["success"] and r["actions_done"] == 1
    assert "acción 2" in r["warning"] and "#no-existe" in r["warning"]
    assert "Elemento cargado con el botón" in r["markdown"]


async def test_screenshot(server, scraper_local, tmp_path):
    shot = tmp_path / "captura.png"
    async with scraper_local as s:
        r = await s.scrape(f"{server}/spa", screenshot_path=str(shot))
    assert r["success"] and shot.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


async def test_browser_locale_follows_lang(server, browser_ok):
    async with Scraper(cache_ttl=0, allow_private=True, lang="en-GB") as s:
        r = await s.scrape(f"{server}/idioma", render_js=True, only_main_content=False)
    assert "navigator.language=en-GB" in r["markdown"]


async def test_page_javascript_cannot_reach_internal_network(server, browser_ok):
    class OnlyServer(Scraper):
        """Deja pasar 127.0.0.1 (el servidor de prueba) pero mantiene bloqueado «localhost»."""
        async def blocked_reason(self, url):
            if url.startswith(server):
                return None
            return await super().blocked_reason(url)

    _Handler.hits.clear()
    async with OnlyServer(cache_ttl=0) as s:
        r = await s.scrape(f"{server}/espia", render_js=True, wait_for="#out:not(:empty)", wait_ms=500,
                           only_main_content=False)
    assert r["success"]
    assert "FILTRADO" not in r["markdown"] and "bloqueado" in r["markdown"]
    assert "/secreto" not in _Handler.hits


class _OnlyServer(Scraper):
    """Deja pasar 127.0.0.1 (el servidor de prueba) pero mantiene bloqueado «localhost»."""
    base = ""

    async def blocked_reason(self, url):
        if url.startswith(self.base):
            return None
        return await super().blocked_reason(url)


async def test_browser_redirect_to_internal_network_is_blocked(server, browser_ok):
    _Handler.hits.clear()
    _OnlyServer.base = server
    async with _OnlyServer(cache_ttl=0) as s:
        r = await s.scrape(f"{server}/salto", render_js=True, only_main_content=False)
    assert not r["success"] and r.get("blocked_private")
    assert "credenciales-internas" not in (r.get("markdown") or "")
    assert "/secreto" not in _Handler.hits


async def test_page_javascript_redirect_to_internal_network_is_blocked(server, browser_ok):
    _Handler.hits.clear()
    _OnlyServer.base = server
    async with _OnlyServer(cache_ttl=0) as s:
        r = await s.scrape(f"{server}/espia-salto", render_js=True, wait_for="#out:not(:empty)",
                           wait_ms=500, only_main_content=False)
    assert r["success"]
    assert "FILTRADO" not in r["markdown"] and "bloqueado" in r["markdown"]
    assert "/secreto" not in _Handler.hits


async def test_browser_follows_normal_redirects(server, scraper_local):
    async with scraper_local as s:
        r = await s.scrape(f"{server}/salto-ok", render_js=True, only_main_content=False)
    assert r["success"] and r["method"] == "browser"
    assert r["final_url"].endswith("/resultado") and "Página de resultados" in r["markdown"]
