"""Motor: clase Scraper (scrape, map, crawl, search) y atajos de alto nivel."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import zlib
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import httpx
from protego import Protego

from .util import (DEFAULT_HEADERS, MAX_BYTES, MAX_CONCURRENCY, MAX_RETRIES, MAX_RETRY_AFTER,
    SKIP_EXTENSIONS, TRANSIENT_STATUS, USER_AGENT, _TooLarge, DiskCache, FetchResult, PrivateAddressError,
    RobotsRules, _allow_private_default, _fold, _retry_after_seconds, _ssl_context, accept_language,
    browser_locale, browser_proxy_settings, clean_url, dedupe_key, is_non_public_ip, normalize_url,
    same_site)
from .actions import SCROLL_BOTTOM_ROUNDS, actions_budget_s, describe_action, parse_actions
from .content import (classify, convert_html, decode_body, format_w3c_date, local_path, parse_since,
    parse_sitemap, pdf_to_markdown, read_local)
from .tokens import estimate_tokens, paginate, window_end
from .search import (BRAVE_ENDPOINT, DUCKDUCKGO_ENDPOINT, MAX_SEARCH_RESULTS, MAX_SEARCH_SCRAPE,
    SEARCH_SETUP_HINT, _primary_lang, parse_brave, parse_duckduckgo, parse_searxng, search_provider)
from .places_search import PlacesMixin


# --------------------------------------------------------------------------- #
# Motor
# --------------------------------------------------------------------------- #

class Scraper(PlacesMixin):
    """Mantiene un cliente HTTP y un navegador compartidos. Úsalo con `async with`."""

    def __init__(self, timeout: float = 20.0, cache_ttl: int = 3600, headers: dict | None = None,
                 max_bytes: int = MAX_BYTES, allow_private: bool | None = None, lang: str | None = None):
        self.timeout = timeout
        self.max_bytes = max_bytes
        # Por defecto no se visitan direcciones internas (localhost, red local, 169.254.169.254...):
        # una página maliciosa podría pedirle al agente que las lea (SSRF).
        self.allow_private = _allow_private_default() if allow_private is None else allow_private
        self._host_checks: dict[str, str | None] = {}       # host -> motivo del bloqueo o None
        self.cache = DiskCache(cache_ttl)
        self.headers = {**DEFAULT_HEADERS, "Accept-Language": accept_language(lang), **(headers or {})}
        self.locale = browser_locale(self.headers["Accept-Language"])
        self._client: httpx.AsyncClient | None = None
        self._pw = None
        self._browser = None
        self._browser_error: str | None = None
        self._browser_lock = asyncio.Lock()
        self._robots_cache: dict[str, asyncio.Task] = {}   # origen -> tarea que carga su robots.txt

    async def __aenter__(self):
        self._client = httpx.AsyncClient(
            follow_redirects=True, timeout=self.timeout, headers=self.headers,
            verify=_ssl_context(), http2=False,
            event_hooks={"request": [self._guard_request]},   # se ejecuta también en cada redirección
        )
        return self

    # ---------- Protección contra SSRF ----------
    async def _resolve(self, host: str) -> list[str]:
        """IPs a las que resuelve un host (lista vacía si no resuelve: la petición fallará sola)."""
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, None)
        except (OSError, UnicodeError):
            return []
        return [info[4][0] for info in infos]

    async def blocked_reason(self, url: str) -> str | None:
        """Motivo para no visitar `url` (apunta a una dirección interna) o None si se puede."""
        if self.allow_private:
            return None
        host = (urlparse(url).hostname or "").rstrip(".").lower()
        if not host:
            return None
        if host not in self._host_checks:
            if is_non_public_ip(host):
                reason = f"{host} es una dirección interna"
            elif host == "localhost" or host.endswith(".localhost"):
                # Siempre es la propia máquina (RFC 6761), resuelva como resuelva nuestro DNS
                reason = f"{host} es la propia máquina"
            else:
                bad = [ip for ip in await self._resolve(host) if is_non_public_ip(ip)]
                reason = f"{host} resuelve a la dirección interna {bad[0]}" if bad else None
            self._host_checks[host] = reason
        return self._host_checks[host]

    async def _guard_request(self, request: httpx.Request) -> None:
        reason = await self.blocked_reason(str(request.url))
        if reason:
            raise PrivateAddressError(
                f"Bloqueado: {reason}. Por seguridad no se visitan localhost ni redes internas; "
                "usa --allow-private (o SCRAPER_ALLOW_PRIVATE=1) si es intencional.", request=request)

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
            except PrivateAddressError as e:
                r.error = str(e)
                r.no_browser = True
                r.blocked_private = True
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
            proxy = browser_proxy_settings()
            if proxy:
                launch_kwargs["proxy"] = proxy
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
        actions: list[dict] | None = None,
    ) -> FetchResult:
        timeout_ms = timeout_ms or int(self.timeout * 1000)
        actions = parse_actions(actions)
        step_ms = min(timeout_ms, 15_000)
        # goto + networkidle + wait_for + wait_ms + acciones + captura, con margen
        deadline = ((timeout_ms * (3 if wait_for else 2) + wait_ms) / 1000 + 15
                    + actions_budget_s(actions, step_ms))
        try:
            return await asyncio.wait_for(
                self._fetch_browser(url, wait_for, wait_ms, screenshot_path, timeout_ms, actions),
                timeout=deadline)
        except asyncio.TimeoutError:
            return FetchResult(url=url, method="browser", error=f"timeout del navegador (más de {deadline:.0f} s)")

    @staticmethod
    def _track_navigation(page) -> dict:
        """Cuenta las peticiones de navegación del marco principal y guarda la última respuesta
        de documento: así se sabe si una acción hizo navegar y con qué código HTTP terminó."""
        nav = {"requests": 0, "committed": 0, "response": None}

        def on_request(req):
            with contextlib.suppress(Exception):
                if req.is_navigation_request() and req.frame == page.main_frame:
                    nav["requests"] += 1

        def on_response(resp):
            with contextlib.suppress(Exception):
                if resp.request.is_navigation_request() and resp.frame == page.main_frame:
                    nav["response"] = resp

        def on_navigated(frame):
            if frame == page.main_frame:
                nav["committed"] += 1

        page.on("request", on_request)
        page.on("response", on_response)
        page.on("framenavigated", on_navigated)
        return nav

    @staticmethod
    async def _settle(page, nav: dict | None = None, before: tuple[int, int] | None = None,
                      timeout_ms: int = 5000) -> None:
        """Tras un clic o una tecla: espera (con tope) a que la página termine de cargar o navegar.

        Si la acción lanzó una navegación (aunque sea con un setTimeout breve o un formulario
        lento), espera a que el documento nuevo sustituya al anterior antes de seguir."""
        if nav is not None and before is not None:
            loop = asyncio.get_running_loop()
            start = loop.time()
            # ¿Empezó una navegación? Margen corto para clics que navegan con retraso
            while nav["requests"] == before[0] and loop.time() - start < 1.0:
                await asyncio.sleep(0.05)
            if nav["requests"] > before[0]:
                limit = start + timeout_ms / 1000
                while nav["committed"] == before[1] and loop.time() < limit:
                    await asyncio.sleep(0.05)
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("networkidle", timeout=timeout_ms)

    async def _run_actions(self, page, actions: list[dict], step_ms: int,
                           nav: dict | None = None) -> tuple[int, str | None]:
        """Ejecuta las acciones en orden. Se detiene en la primera que falla y devuelve
        (completadas, aviso). La página se extrae igualmente tal como haya quedado."""
        for i, a in enumerate(actions, 1):
            try:
                before = (nav["requests"], nav["committed"]) if nav else None
                if "click" in a:
                    await page.click(a["click"], timeout=step_ms)
                    await self._settle(page, nav, before, step_ms)
                elif "type" in a:
                    await page.fill(a["type"], a["text"], timeout=step_ms)
                elif "press" in a:
                    if a.get("selector"):
                        await page.press(a["selector"], a["press"], timeout=step_ms)
                    else:
                        await page.keyboard.press(a["press"])
                    await self._settle(page, nav, before, step_ms)
                elif a.get("scroll") == "bottom":
                    # Scroll infinito: baja hasta que la altura deja de crecer (con tope de vueltas)
                    last = None
                    for _ in range(SCROLL_BOTTOM_ROUNDS):
                        await page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
                        await page.wait_for_timeout(800)
                        height = await page.evaluate("document.documentElement.scrollHeight")
                        if height == last:
                            break
                        last = height
                elif "scroll" in a:
                    await page.evaluate("y => window.scrollBy(0, y)", a["scroll"])
                    await page.wait_for_timeout(300)
                elif "wait" in a:
                    await page.wait_for_timeout(a["wait"])
                elif "wait_for" in a:
                    await page.wait_for_selector(a["wait_for"], timeout=step_ms)
            except Exception as e:  # noqa: BLE001 - se devuelve lo que haya en la página
                detail = (str(e).splitlines()[0] if str(e) else type(e).__name__).rstrip(".")
                return i - 1, (f"La acción {i} ({describe_action(a)}) falló: {detail}. "
                               "Se devuelve la página tal como quedó.")
        return len(actions), None

    async def _fetch_browser(self, url, wait_for, wait_ms, screenshot_path, timeout_ms,
                             actions: list[dict] | None = None) -> FetchResult:
        r = FetchResult(url=url, method="browser")
        reason = await self.blocked_reason(url)
        if reason:
            r.error = (f"Bloqueado: {reason}. Por seguridad no se visitan localhost ni redes internas; "
                       "usa --allow-private (o SCRAPER_ALLOW_PRIVATE=1) si es intencional.")
            r.blocked_private = True
            return r
        context = page = None
        blocked_nav: dict = {}     # navegación principal bloqueada: {"url": ..., "reason": ...}
        try:
            browser = await self._get_browser()
            context = await browser.new_context(
                user_agent=USER_AGENT, locale=self.locale, viewport={"width": 1366, "height": 900},
                extra_http_headers={"Accept-Language": self.headers["Accept-Language"]},
                # Sus peticiones podrían esquivar el filtro de abajo y no aportan nada al extraer
                service_workers="block",
            )

            def _deny(req, target: str, reason: str) -> None:
                with contextlib.suppress(Exception):
                    if req.is_navigation_request() and req.frame.parent_frame is None:
                        blocked_nav.setdefault("url", target)
                        blocked_nav.setdefault("reason", reason)

            if not screenshot_path or not self.allow_private:
                async def _filter(route):
                    req = route.request
                    # Recursos pesados que no aportan texto (salvo si se pidió captura)
                    if not screenshot_path and req.resource_type in ("image", "media", "font"):
                        await route.abort()
                        return
                    if self.allow_private:
                        await route.continue_()
                        return
                    # Peticiones del JavaScript de la página hacia la red interna
                    reason = await self.blocked_reason(req.url)
                    if reason:
                        _deny(req, req.url, reason)
                        await route.abort("blockedbyclient")
                        return
                    # Playwright no pasa por este filtro los saltos de una redirección: la petición
                    # se hace aquí sin seguir redirecciones y se revisa el destino antes de
                    # entregar la respuesta al navegador (que pedirá el siguiente salto, y este
                    # vuelve a pasar por el filtro). Cuesta algo de velocidad (~1,4x en páginas
                    # con muchos recursos) y deja sin datos los streams que no terminan (SSE).
                    try:
                        resp = await route.fetch(max_redirects=0, timeout=timeout_ms)
                    except Exception:  # noqa: BLE001 - error de red: igual que si fallara la carga
                        await route.abort("failed")
                        return
                    if 300 <= resp.status < 400 and resp.headers.get("location"):
                        target = urljoin(req.url, resp.headers["location"])
                        reason = await self.blocked_reason(target)
                        if reason:
                            _deny(req, target, reason)
                            await route.abort("blockedbyclient")
                            return
                    await route.fulfill(response=resp)
                await context.route("**/*", _filter)
            page = await context.new_page()
            nav = self._track_navigation(page)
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
            if actions:
                r.actions_done, warn = await self._run_actions(page, actions, min(timeout_ms, 15_000), nav)
                # Si las acciones llevaron a otro documento, el código HTTP es el de ese documento
                resp = nav["response"] or resp
                if warn:
                    r.warning = f"{r.warning} {warn}" if r.warning else warn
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
            if blocked_nav:   # la página (o una redirección suya) apuntaba a la red interna
                r.error = (f"Bloqueado: {blocked_nav['url']} ({blocked_nav['reason']}). Por seguridad no se "
                           "visitan localhost ni redes internas; usa --allow-private (o "
                           "SCRAPER_ALLOW_PRIVATE=1) si es intencional.")
                r.blocked_private = True
                r.text = None
            if page:
                with contextlib.suppress(Exception):
                    await page.close()
            if context:
                with contextlib.suppress(Exception):
                    await context.close()
        return r

    # ---------- Scrape ----------
    def _cache_key(self, target, render_js, only_main_content, wait_for=None, wait_ms=0, actions=None) -> str:
        # El idioma forma parte de la clave: la versión en inglés no debe servir la española
        key = [target, render_js, only_main_content, wait_for, wait_ms, self.headers.get("Accept-Language", "")]
        if actions:   # solo si hay acciones, para no invalidar la caché existente
            key.append(actions)
        return json.dumps(key, sort_keys=True)

    def is_cached(self, url: str, render_js: bool | None = None, only_main_content: bool = True) -> bool:
        target = clean_url(url)
        return bool(target) and self.cache.has(self._cache_key(target, render_js, only_main_content))

    async def scrape(
        self,
        url: str,
        render_js: bool | None = None,   # None = automático, False = nunca navegador
        only_main_content: bool = True,
        wait_for: str | None = None,
        wait_ms: int = 0,
        screenshot_path: str | None = None,
        use_cache: bool = True,
        actions: list[dict] | str | None = None,
    ) -> dict:
        """Devuelve un dict con el documento completo (sin paginar). Nunca lanza excepciones.

        `actions` (ver parse_actions) se ejecutan en el navegador antes de extraer el contenido:
        pulsar «cargar más», cambiar de pestaña, bajar en un scroll infinito, buscar..."""
        try:
            actions = parse_actions(actions)
        except ValueError as e:
            return {"success": False, "url": url, "error": str(e)}
        try:
            return await self._scrape(url, render_js, only_main_content, wait_for, wait_ms,
                                      screenshot_path, use_cache, actions)
        except Exception as e:  # noqa: BLE001 - un fallo de conversión no debe tumbar un crawl
            return {"success": False, "url": url, "error": f"{type(e).__name__}: {e}"}

    async def _scrape(self, url, render_js, only_main_content, wait_for, wait_ms, screenshot_path, use_cache,
                      actions=None):
        local = local_path(url)
        if local is not None:
            out = {"url": url, **await asyncio.to_thread(read_local, local, only_main_content, self.max_bytes)}
            if render_js or wait_for or wait_ms or screenshot_path or actions:
                out["warning"] = ("--js, --wait-for, --wait-ms, --screenshot y --actions no se aplican a "
                                  "archivos locales; se ignoraron.")
            return out
        target = clean_url(url)
        if not target:
            return {"success": False, "url": url,
                    "error": "URL inválida (solo http/https) y no existe un archivo con esa ruta"}
        key = self._cache_key(target, render_js, only_main_content, wait_for, wait_ms, actions)
        if use_cache and not screenshot_path:
            cached = self.cache.get(key)
            if cached:
                cached["url"] = url
                cached["cached"] = True
                return cached

        warnings: list[str] = []
        res: FetchResult | None = None
        converted: dict | None = None
        converted_for: FetchResult | None = None
        if render_js is not True:
            res = await self.fetch_http(target)

        if render_js is False:
            need_browser = False
            if wait_for or screenshot_path or actions:
                warnings.append("--wait-for, --screenshot y --actions necesitan navegador; "
                                "se ignoraron por --no-js.")
        else:
            need_browser = (
                render_js is True
                or res is None
                or (res.error is not None and res.status not in (404, 410) and not res.no_browser)
                or bool(wait_for or screenshot_path or actions)
            )
            if not need_browser and res.error is None and res.kind == "html" and res.text is not None:
                # Una sola pasada: decide si hace falta navegador y, si no, ya trae la conversión
                converted = await asyncio.to_thread(
                    convert_html, res.text, res.final_url or target, only_main_content, res.status, True)
                converted_for = res
                need_browser = converted["spa"] or converted["blocked"]
        # PDF, JSON, texto o binario nunca necesitan navegador
        if need_browser and not (res and res.error is None and res.kind != "html"):
            br = await self.fetch_browser(target, wait_for, wait_ms, screenshot_path, actions=actions)
            if res is None and br.error:
                # --js con un PDF/JSON: Chromium no los muestra (p. ej. "Download is starting")
                alt = await self.fetch_http(target)
                if alt.error is None and alt.kind in ("pdf", "json", "text"):
                    res, br = alt, None
            if br is not None:
                if br.error and res is not None and res.error:
                    br.error = f"http: {res.error}; navegador: {br.error}"
                # Si el navegador llegó a ejecutar las acciones, su resultado manda aunque sea un
                # error (p. ej. un clic que lleva a un 404): la versión HTTP no refleja lo pedido
                if not br.error or res is None or res.text is None or (actions and br.actions_done is not None):
                    res = br
                else:
                    res.method = "http (navegador falló: " + br.error + ")"
                    if br.warning:
                        warnings.append(br.warning)
                    if actions:
                        warnings.append("No se ejecutaron las acciones porque el navegador falló; "
                                        "se devuelve la página sin ellas.")

        if res.warning:
            warnings.append(res.warning)
        out: dict = {"success": False, "url": url, "final_url": res.final_url or target,
                     "status": res.status, "method": res.method, "content_type": res.content_type}
        if res.screenshot:
            out["screenshot"] = res.screenshot
        if actions:
            out["actions_done"] = res.actions_done or 0
            out["actions_total"] = len(actions)

        if res.error:
            out["error"] = res.error
            if res.blocked_private:
                out["blocked_private"] = True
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
        elif res.text is not None:
            base = res.final_url or target
            if converted is not None and converted_for is res and not converted["spa"]:
                conv = converted
            else:
                conv = await asyncio.to_thread(convert_html, res.text, base, only_main_content, res.status)
            if conv["blocked"]:
                out["error"] = ("El sitio devolvió un muro anti-bots/captcha en lugar del contenido. "
                                "Prueba más tarde, con --wait-ms, o usa otra fuente.")
                out["blocked"] = True
            else:
                out.update(success=True, **{k: v for k, v in conv.items() if k not in ("spa", "blocked")})
        else:
            out["error"] = "Respuesta vacía"

        if warnings:
            out["warning"] = " ".join(warnings)
        # Si alguna acción falló, no se guarda: la próxima llamada debe volver a intentarlo
        if out["success"] and use_cache and (not actions or out["actions_done"] == len(actions)):
            self.cache.set(key, {k: v for k, v in out.items() if k not in ("screenshot", "warning")})
        return out

    # ---------- Map ----------
    async def _fetch_text(self, url: str) -> tuple[int | None, str | None]:
        """(status, texto) de robots.txt/sitemaps con tope de tamaño; descomprime gzip si hace
        falta. status=None significa que no hubo respuesta (DNS, conexión, timeout)."""
        try:
            async with self._client.stream("GET", url) as resp:
                status = resp.status_code
                if status != 200:
                    return status, None
                data = await self._read_capped(resp)
                encoding = resp.encoding
        except _TooLarge:
            return 200, None
        except httpx.HTTPError:
            return None, None
        if data[:2] == b"\x1f\x8b":   # solo por bytes mágicos: httpx ya quita Content-Encoding: gzip
            try:
                d = zlib.decompressobj(16 + zlib.MAX_WBITS)
                data = d.decompress(data, self.max_bytes)
            except zlib.error:
                return status, None
        return status, data.decode(encoding or "utf-8", errors="replace")

    async def _get_text(self, url: str) -> str | None:
        return (await self._fetch_text(url))[1]

    async def robots(self, url: str) -> RobotsRules:
        """Reglas de robots.txt del host de `url`, descargadas una sola vez por host."""
        p = urlparse(url)
        origin = f"{p.scheme}://{p.netloc}"
        task = self._robots_cache.get(origin)
        if task is None:
            task = asyncio.ensure_future(self._load_robots(origin))
            self._robots_cache[origin] = task
        return await asyncio.shield(task)

    async def _load_robots(self, origin: str) -> RobotsRules:
        status, txt = await self._fetch_text(f"{origin}/robots.txt")
        if status == 200 and txt is not None:
            parser = Protego.parse(txt)
            return RobotsRules("ok", parser, list(parser.sitemaps))
        if status is not None and 400 <= status < 500:
            return RobotsRules("missing", detail=f"HTTP {status}")
        # RFC 9309 §2.3.1.4: si robots.txt no responde (5xx, red), se asume todo prohibido
        return RobotsRules("unreachable", detail=f"HTTP {status}" if status else "sin respuesta")

    async def map(
        self,
        url: str,
        search: str | None = None,
        limit: int = 500,
        include_subdomains: bool = False,
        use_sitemap: bool = True,
        respect_robots: bool = True,
        since: str | datetime | None = None,
        sort: str = "default",
    ) -> dict:
        """URLs de un sitio (sitemap + enlaces de la portada), sin descargarlas.

        `since` deja solo las URLs cuyo <lastmod> del sitemap sea igual o posterior (las que no
        tienen fecha se descartan). `sort="lastmod"` ordena de más reciente a más antigua."""
        target = clean_url(url)
        if not target:
            return {"success": False, "url": url, "error": "URL inválida"}
        if sort not in ("default", "lastmod"):
            return {"success": False, "url": url, "error": f"sort no válido: {sort!r} (default o lastmod)"}
        try:
            cutoff = parse_since(since) if isinstance(since, str) else since
        except ValueError as e:
            return {"success": False, "url": url, "error": str(e)}
        if cutoff is not None and cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=timezone.utc)

        # Primero la portada: si redirige a otro host (http->https, a .com.mx...), ese es el sitio real
        page = await self.scrape(url, only_main_content=True)
        base = target
        final = page.get("final_url")
        if page.get("success") and final and not same_site(final, target):
            base = clean_url(final) or target
        p = urlparse(base)
        root = f"{p.scheme}://{p.netloc}"

        found: dict[str, str] = {}
        lastmods: dict[str, datetime] = {}
        sources: dict[str, int] = {}
        keys: set[str] = set()
        rules = await self.robots(base) if (use_sitemap or respect_robots) else None
        base_host = urlparse(base).netloc
        skipped_robots = 0

        def add(u: str | None, src: str, lastmod: datetime | None = None):
            nonlocal skipped_robots
            if u and same_site(u, base, include_subdomains) and dedupe_key(u) not in keys:
                keys.add(dedupe_key(u))
                # map no descarga páginas: solo filtra con las reglas del host base, y solo si
                # robots.txt existe (si no responde, se avisa en vez de vaciar la lista)
                if (respect_robots and rules is not None and rules.status == "ok"
                        and urlparse(u).netloc == base_host and not rules.can_fetch(u)):
                    skipped_robots += 1
                    return
                found[u] = src
                sources[src] = sources.get(src, 0) + 1
                if lastmod is not None:
                    lastmods[u] = lastmod

        # Con --search, --since o --sort leemos más del sitemap: el filtro/orden se aplica después
        cap = 10_000 if (search or cutoff is not None or sort == "lastmod") else limit * 3
        sitemaps_skipped_old = 0
        if use_sitemap:
            queue = deque(rules.sitemaps or [f"{root}/sitemap.xml", f"{root}/sitemap_index.xml"])
            seen_maps: set[str] = set()
            while queue and len(seen_maps) < 50 and len(found) < cap:
                sm = queue.popleft()
                if sm in seen_maps:
                    continue
                seen_maps.add(sm)
                xml = await self._get_text(sm)
                if not xml:
                    continue
                is_index, entries = parse_sitemap(xml)
                for loc, lastmod in entries:
                    if is_index:
                        # Un sitemap hijo sin cambios desde la fecha de corte no puede traer URLs nuevas
                        if cutoff is not None and lastmod is not None and lastmod < cutoff:
                            sitemaps_skipped_old += 1
                            continue
                        queue.append(loc)
                    else:
                        add(clean_url(loc), "sitemap", lastmod)
        from_sitemap = sources.get("sitemap", 0)

        # Siempre añade los enlaces de la propia página (cubre sitios sin sitemap)
        for u in page.get("links", []) + page.get("external_links", []):
            add(u, "page_links")
        add(base, "page_links")

        if not page.get("success") and from_sitemap == 0:
            return {"success": False, "url": url, "error": f"No se pudo leer la portada: {page.get('error')}",
                    "status": page.get("status"), "urls": [], "total_found": 0, "sources": sources}

        urls = list(found)
        filtered_by_date = 0
        if cutoff is not None:
            kept = [u for u in urls if u in lastmods and lastmods[u] >= cutoff]
            filtered_by_date = len(urls) - len(kept)
            urls = kept
        if search:
            terms = [_fold(t) for t in search.split()]
            scored = [(sum(t in _fold(unquote(u)) for t in terms), u) for u in urls]
            urls = [u for s, u in sorted(scored, key=lambda x: -x[0]) if s > 0]
        if sort == "lastmod":   # orden estable: sin fecha al final, en el orden que tenían
            oldest = datetime.min.replace(tzinfo=timezone.utc)
            urls.sort(key=lambda u: (u in lastmods, lastmods.get(u, oldest)), reverse=True)
        total = len(urls)
        out = {"success": True, "url": url, "total_found": total, "sources": sources,
               "urls": urls[:limit], "truncated": total > limit, "skipped_by_robots": skipped_robots}
        dated = {u: format_w3c_date(lastmods[u]) for u in out["urls"] if u in lastmods}
        if dated:
            out["lastmod"] = dated
        if cutoff is not None:
            out["since"] = format_w3c_date(cutoff)
            out["filtered_by_date"] = filtered_by_date
            if sitemaps_skipped_old:
                out["sitemaps_skipped_old"] = sitemaps_skipped_old
        if base != target:
            out["redirected_to"] = base
        warnings = []
        if not page.get("success"):
            warnings.append(f"No se pudo leer la portada ({page.get('error')}); solo se usó el sitemap.")
        if respect_robots and rules is not None and rules.status == "unreachable":
            warnings.append(f"robots.txt no respondió ({rules.detail}): las URLs no se filtraron y "
                            "crawl se negará a rastrear este sitio.")
        if (cutoff is not None or sort == "lastmod") and not lastmods:
            warnings.append("El sitemap no trae fechas <lastmod>: no se puede filtrar ni ordenar por fecha"
                            + (" (por eso no quedó ninguna URL)." if cutoff is not None else "."))
        if warnings:
            out["warning"] = " ".join(warnings)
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
        state = {"site": start}
        next_slot: dict[str, float] = {}       # host -> próximo instante permitido por Crawl-delay
        crawl_delays: dict[str, float] = {}

        async def robots_ok(u: str) -> bool:
            # Cada host (subdominios incluidos) usa su propio robots.txt, descargado una vez
            return not respect_robots or (await self.robots(u)).can_fetch(u)

        def in_scope(u: str) -> bool:
            # Los filtros se evalúan sobre la URL normalizada (query ordenada, sin barra final)
            norm = normalize_url(u) or u
            if not same_site(u, state["site"], include_subdomains):
                return False
            if SKIP_EXTENSIONS.search(urlparse(u).path):
                return False
            if inc and not any(r.search(norm) for r in inc):
                return False
            return not any(r.search(norm) for r in exc)

        if respect_robots:
            rules = await self.robots(start)
            if rules.status == "unreachable":
                return {"success": False, "url": url, "error": (
                    f"robots.txt de {urlparse(start).netloc} no respondió ({rules.detail}). Según RFC 9309 "
                    "eso equivale a prohibir el rastreo: reintenta más tarde, usa scrape para páginas "
                    "sueltas o --ignore-robots solo si tienes permiso del sitio.")}
            if not rules.can_fetch(start):
                return {"success": False, "url": url, "error": "robots.txt prohíbe rastrear la URL inicial "
                        "(usa --ignore-robots solo si tienes permiso del sitio)."}

        seen: set[str] = {dedupe_key(start)}
        frontier: deque[tuple[str, int]] = deque([(start, 0)])
        if use_sitemap and max_depth >= 1:
            m = await self.map(url, limit=max_pages * 5, include_subdomains=include_subdomains,
                               respect_robots=respect_robots)
            for u in m.get("urls", []):
                k = dedupe_key(u)
                if k not in seen and in_scope(u) and await robots_ok(u):
                    seen.add(k)
                    frontier.append((u, 1))
        pages: list[dict] = []
        processed: set[str] = set()      # claves de las URLs finales ya guardadas
        counters = {"skipped_robots": 0, "duplicates": 0, "skipped_private": 0}
        timed_out = False
        out_path = Path(out_dir) if out_dir else None
        jsonl = None
        if out_path:
            out_path.mkdir(parents=True, exist_ok=True)
            jsonl = out_path / "index.jsonl"
            with contextlib.suppress(OSError):
                jsonl.write_text("", encoding="utf-8")

        async def wait_turn(u: str) -> None:
            """Respeta Crawl-delay: reserva el siguiente hueco libre del host y espera hasta él."""
            if not respect_robots:
                return
            d = (await self.robots(u)).crawl_delay
            if not d:
                return
            host = urlparse(u).netloc
            crawl_delays[host] = d
            now = loop.time()
            slot = max(now, next_slot.get(host, 0.0))
            next_slot[host] = slot + d
            if slot > now:
                await asyncio.sleep(slot - now)

        async def visit(u: str, depth: int) -> dict:
            if not self.is_cached(u, render_js, only_main_content):
                await wait_turn(u)
            res = await self.scrape(u, render_js=render_js, only_main_content=only_main_content)
            if delay and not res.get("cached"):
                await asyncio.sleep(delay)   # cortesía: el worker descansa antes de tomar otra URL
            return {**res, "url": res.get("url", u), "depth": depth}

        async def handle(res: dict) -> None:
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
                elif not is_start and (not same_site(final, state["site"], include_subdomains)
                                       or not await robots_ok(final)):
                    entry.update(success=False, error=f"Redirigió fuera del alcance: {final}")
                    res = {**res, "success": False, "links": [], "external_links": []}

            if res.get("success"):
                fkey = dedupe_key(final)
                if fkey in processed:
                    counters["duplicates"] += 1
                    return              # otra URL ya redirigió a esta misma página
                processed.add(fkey)
                seen.add(fkey)
                canonical = (res.get("metadata") or {}).get("canonical")
                if canonical and same_site(canonical, state["site"], include_subdomains):
                    seen.add(dedupe_key(canonical))
                text = res.get("markdown", "")
                entry["chars"] = len(text)
                entry["tokens_estimated"] = await asyncio.to_thread(estimate_tokens, text)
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
                    entry["markdown"] = text[:window_end(text, 0, page_chars)]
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
                    if not in_scope(link):
                        continue
                    if await self.blocked_reason(link):     # host interno: ni su robots.txt se pide
                        counters["skipped_private"] += 1
                        continue
                    if await robots_ok(link):
                        frontier.append((link, res["depth"] + 1))
                    else:
                        counters["skipped_robots"] += 1

        def remaining() -> float | None:
            return None if not max_time else max_time - (loop.time() - t0)

        # Pool de workers: en cuanto termina una página se lanza la siguiente (sin esperar a
        # la más lenta de un lote). Como mucho `concurrency` descargas a la vez.
        conc = max(1, min(concurrency, MAX_CONCURRENCY))
        in_flight: dict[asyncio.Task, tuple[str, int]] = {}
        try:
            while True:
                left = remaining()
                if left is not None and left <= 0:
                    timed_out = True
                    break
                while frontier and len(in_flight) < conc and len(pages) + len(in_flight) < max_pages:
                    u, d = frontier.popleft()
                    in_flight[asyncio.create_task(visit(u, d))] = (u, d)
                if not in_flight:
                    break
                done, _ = await asyncio.wait(in_flight, timeout=left, return_when=asyncio.FIRST_COMPLETED)
                for t in [t for t in in_flight if t in done]:   # en orden de lanzamiento
                    u, d = in_flight.pop(t)
                    try:
                        res = t.result()
                    except Exception as e:  # noqa: BLE001
                        res = {"success": False, "url": u, "depth": d, "error": f"{type(e).__name__}: {e}"}
                    await handle(res)
        finally:
            if in_flight:
                for t in in_flight:
                    t.cancel()
                await asyncio.gather(*in_flight, return_exceptions=True)
                # Lo no terminado vuelve a la cola para contarse como pendiente
                frontier.extendleft(reversed(list(in_flight.values())))
        partial = timed_out and bool(frontier)
        skipped_robots, duplicates = counters["skipped_robots"], counters["duplicates"]

        ok = sum(1 for p in pages if p["success"])
        summary = {
            "success": ok > 0, "url": url, "pages_crawled": len(pages),
            "pages_failed": len(pages) - ok, "pending_urls": len(frontier),
            "skipped_by_robots": skipped_robots, "duplicates_skipped": duplicates,
            "skipped_private": counters["skipped_private"],
            "partial": partial, "elapsed_s": round(loop.time() - t0, 1),
        }
        if crawl_delays:
            summary["crawl_delay"] = max(crawl_delays.values())
        if concurrency > MAX_CONCURRENCY:
            summary["warning"] = (f"--concurrency {concurrency} se limitó a {MAX_CONCURRENCY} "
                                  "para no saturar el sitio.")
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

    # ---------- Búsqueda ----------
    async def search(self, query: str, limit: int = 10, page: int = 1, provider: str | None = None,
                     site: str | None = None, scrape_results: int = 0, only_main_content: bool = True,
                     render_js: bool | None = None, page_chars: int = 2000, use_cache: bool = True) -> dict:
        """Busca en la web y devuelve título, URL y resumen de cada resultado. Con scrape_results=N
        además lee las N primeras páginas (los primeros page_chars caracteres de cada una).
        Nunca lanza excepciones."""
        query = " ".join((query or "").split())
        out: dict = {"success": False, "query": query}
        if not query:
            out["error"] = "La búsqueda está vacía."
            return out
        try:
            prov = search_provider(provider)
        except ValueError as e:
            out["error"] = str(e)
            return out
        limit = max(1, min(int(limit), MAX_SEARCH_RESULTS))
        page = max(1, int(page))
        q = f"{query} site:{site.strip()}" if site and site.strip() else query
        out.update(provider=prov, page=page)
        lang, region = _primary_lang(self.headers["Accept-Language"])
        endpoint = os.environ.get("SCRAPER_SEARXNG_URL", "") if prov == "searxng" else ""
        key = "search:" + json.dumps([prov, endpoint, q, page, limit, lang, region])

        res = self.cache.get(key) if use_cache else None
        if res is not None:
            out["cached"] = True
        else:
            try:
                res = await self._search_once(prov, q, page, limit, lang, region)
            except httpx.HTTPError as e:
                res = {"error": f"No se pudo consultar {prov}: {type(e).__name__}: {e}"}
            except ValueError:   # respuesta que no es JSON (p. ej. una página de error del proxy)
                res = {"error": f"{prov} no devolvió JSON válido; revisa la dirección o la clave configuradas."}
            if not res.get("error") and use_cache:
                self.cache.set(key, res)
        if res.get("error"):
            out["error"] = res["error"]
            if res.get("blocked"):
                out["blocked"] = True
            return out

        seen: set[str] = set()
        hits = []
        for h in res.get("results", []):
            k = dedupe_key(h["url"])
            if k not in seen:
                seen.add(k)
                hits.append({"position": len(hits) + 1, **h})
            if len(hits) >= limit:
                break
        out.update(success=True, results_total=len(hits))
        if res.get("more") and hits:
            out["next_page"] = page + 1
        warnings = [res["warning"]] if res.get("warning") else []
        if not hits:
            warnings.append("Sin resultados: prueba con otras palabras, sin --site o con otro --lang.")

        n = max(0, min(int(scrape_results), MAX_SEARCH_SCRAPE, len(hits)))
        if int(scrape_results) > MAX_SEARCH_SCRAPE:
            warnings.append(f"--scrape se limitó a {MAX_SEARCH_SCRAPE} páginas.")
        if n:
            sem = asyncio.Semaphore(3)

            async def read(hit: dict) -> None:
                async with sem:
                    r = await self.scrape(hit["url"], render_js=render_js,
                                          only_main_content=only_main_content, use_cache=use_cache)
                hit["final_url"] = r.get("final_url") or hit["url"]
                hit["method"] = r.get("method")
                if not r.get("success"):
                    hit["scrape_error"] = r.get("error") or "Error desconocido"
                    return
                text = r.get("markdown") or ""
                hit["markdown_chars"] = len(text)
                hit["truncated"] = page_chars > 0 and len(text) > page_chars
                hit["markdown"] = text[:page_chars] if page_chars > 0 else ""

            await asyncio.gather(*(read(h) for h in hits[:n]))
            out["pages_scraped"] = sum(1 for h in hits[:n] if "markdown" in h)
        if warnings:
            out["warning"] = " ".join(warnings)
        out["results"] = hits
        return out

    async def _search_once(self, prov: str, q: str, page: int, limit: int, lang: str, region: str) -> dict:
        """Una consulta al buscador: {"results": [...], "more": bool} o {"error": ...}. El buscador lo
        configura el usuario (no viene de una página), así que no pasa por el filtro anti-SSRF: una
        instancia SearXNG propia suele estar en localhost."""
        headers = {"User-Agent": self.headers["User-Agent"],
                   "Accept-Language": self.headers["Accept-Language"]}
        async with httpx.AsyncClient(timeout=self.timeout, headers=headers, follow_redirects=True,
                                     verify=_ssl_context()) as client:
            if prov == "searxng":
                base = os.environ.get("SCRAPER_SEARXNG_URL", "").strip().rstrip("/")
                if not base:
                    return {"error": "Falta SCRAPER_SEARXNG_URL con la dirección de la instancia SearXNG."}
                if base.endswith("/search"):
                    base = base[: -len("/search")]
                params = {"q": q, "format": "json", "pageno": page}
                if lang:
                    params["language"] = f"{lang}-{region}" if region else lang
                r = await client.get(base + "/search", params=params, headers={"Accept": "application/json"})
                if r.status_code == 403:
                    return {"error": "La instancia SearXNG no permite format=json: actívalo en settings.yml "
                                     "(search: formats: [html, json]) o usa otra instancia."}
                if r.status_code == 429:
                    return {"error": "La instancia SearXNG limitó las peticiones (429); espera o usa otra."}
                r.raise_for_status()
                hits = parse_searxng(r.json())
                return {"results": hits, "more": bool(hits)}

            if prov == "brave":
                api_key = os.environ.get("BRAVE_API_KEY", "").strip()
                if not api_key:
                    return {"error": "Falta BRAVE_API_KEY con la clave de la API de Brave Search."}
                if page > 10:
                    return {"error": "La API de Brave Search solo da hasta 10 páginas de resultados."}
                params = {"q": q, "count": min(limit, 20), "offset": page - 1}
                if lang:
                    params["search_lang"] = lang
                if region:
                    params["country"] = region
                hdrs = {"Accept": "application/json", "X-Subscription-Token": api_key}
                r = await client.get(BRAVE_ENDPOINT, params=params, headers=hdrs)
                if r.status_code == 422 and (lang or region):   # idioma o país no admitidos
                    params.pop("search_lang", None)
                    params.pop("country", None)
                    r = await client.get(BRAVE_ENDPOINT, params=params, headers=hdrs)
                if r.status_code in (401, 403):
                    return {"error": "Brave rechazó la clave (BRAVE_API_KEY no válida o sin permisos)."}
                if r.status_code == 429:
                    return {"error": "Se alcanzó el límite de la API de Brave Search (429); espera o revisa tu plan."}
                r.raise_for_status()
                hits, more = parse_brave(r.json())
                out = {"results": hits, "more": more and page < 10}
                if limit > 20:
                    out["warning"] = "Brave devuelve como máximo 20 resultados por página; usa --page."
                return out

            # DuckDuckGo (versión HTML, sin JavaScript): sin clave, pero bloquea clientes automáticos a menudo
            if page > 1:
                return {"error": "Con DuckDuckGo solo está disponible la primera página. " + SEARCH_SETUP_HINT}
            data = {"q": q, "kl": f"{region.lower()}-{lang}" if lang and region else "wt-wt"}
            r = await client.post(DUCKDUCKGO_ENDPOINT, data=data,
                                  headers={"Referer": "https://html.duckduckgo.com/"})
            if r.status_code >= 400 and r.status_code != 403:
                r.raise_for_status()
            hits, challenged = parse_duckduckgo(r.text)
            if challenged or r.status_code == 403:
                return {"error": "DuckDuckGo respondió con una verificación anti-bots en lugar de resultados "
                                 "(suele bloquear a clientes automáticos). " + SEARCH_SETUP_HINT,
                        "blocked": True}
            return {"results": hits, "more": False}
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
