import gzip

import httpx
import respx

import scraper
from conftest import LONG, page
from scraper import Scraper
from webscraper import content

HTML = {"content-type": "text/html; charset=utf-8"}


@respx.mock
async def test_no_js_never_opens_browser(no_browser):
    respx.get("https://spa.test/").respond(200, text='<html><body><div id="root"></div></body></html>', headers=HTML)
    respx.get("https://err.test/").respond(503, text="caído", headers=HTML)
    async with Scraper(cache_ttl=0) as s:
        r1 = await s.scrape("https://spa.test/", render_js=False)
        r2 = await s.scrape("https://err.test/", render_js=False)
    assert no_browser == []
    assert r1["method"] == "http"
    assert r2["success"] is False and r2["error"] == "HTTP 503"


@respx.mock
async def test_auto_mode_uses_browser_for_spa(no_browser):
    respx.get("https://spa.test/").respond(200, text='<html><body><div id="root"></div></body></html>', headers=HTML)
    async with Scraper(cache_ttl=0) as s:
        await s.scrape("https://spa.test/")
    assert no_browser == ["https://spa.test/"]


@respx.mock
async def test_404_and_dns_errors_skip_browser(no_browser):
    respx.get("https://x.test/nada").respond(404, text="no", headers=HTML)
    respx.get("https://nohost.test/").mock(side_effect=httpx.ConnectError("getaddrinfo failed"))
    async with Scraper(cache_ttl=0) as s:
        r1 = await s.scrape("https://x.test/nada")
        r2 = await s.scrape("https://nohost.test/")
    assert no_browser == []
    assert r1["status"] == 404 and not r1["success"]
    assert "ConnectError" in r2["error"]


@respx.mock
async def test_latin1_page_decoded(no_browser):
    body = page(LONG + "<p>Información pública del año</p>").replace(
        "<head>", '<head><meta charset="iso-8859-1">').encode("latin-1")
    respx.get("https://gob.test/").respond(200, content=body, headers={"content-type": "text/html"})
    async with Scraper(cache_ttl=0) as s:
        r = await s.scrape("https://gob.test/")
    assert "Información pública del año" in r["markdown"]


@respx.mock
async def test_json_text_and_binary(no_browser):
    respx.get("https://api.test/d").respond(200, json={"a_b": 1}, headers={"content-type": "application/json"})
    respx.get("https://api.test/t").respond(200, text="hola *mundo*", headers={"content-type": "text/plain"})
    respx.get("https://api.test/i").respond(200, content=b"\x89PNG\x00", headers={"content-type": "image/png"})
    async with Scraper(cache_ttl=0) as s:
        j = await s.scrape("https://api.test/d")
        t = await s.scrape("https://api.test/t")
        i = await s.scrape("https://api.test/i")
    assert j["success"] and '"a_b": 1' in j["markdown"]
    assert t["markdown"] == "hola *mundo*"
    assert not i["success"] and "binario" in i["error"]
    assert no_browser == []


@respx.mock
async def test_too_large_body(no_browser):
    respx.get("https://big.test/").respond(200, content=b"x" * 5000, headers=HTML)
    async with Scraper(cache_ttl=0, max_bytes=1000) as s:
        r = await s.scrape("https://big.test/")
    assert not r["success"] and "demasiado grande" in r["error"]
    assert no_browser == []


@respx.mock
async def test_retries_transient_5xx(monkeypatch, no_browser):
    monkeypatch.setattr(scraper.asyncio, "sleep", _instant)
    route = respx.get("https://flaky.test/")
    route.side_effect = [httpx.Response(503), httpx.Response(200, text=page(LONG), headers=HTML)]
    async with Scraper(cache_ttl=0) as s:
        r = await s.scrape("https://flaky.test/")
    assert r["success"] and route.call_count == 2


async def _instant(*_a, **_k):
    return None


@respx.mock
async def test_cache_distinguishes_ref_and_router(no_browser):
    respx.get("https://g.test/?ref=dev").respond(200, text=page(LONG + "<p>rama dev</p>"), headers=HTML)
    respx.get("https://g.test/?ref=main").respond(200, text=page(LONG + "<p>rama main</p>"), headers=HTML)
    async with Scraper(cache_ttl=3600) as s:
        a = await s.scrape("https://g.test/?ref=dev")
        b = await s.scrape("https://g.test/?ref=main")
        c = await s.scrape("https://g.test/?ref=dev")
    assert "rama dev" in a["markdown"] and "rama main" in b["markdown"]
    assert c.get("cached") and c["url"] == "https://g.test/?ref=dev"


@respx.mock
async def test_crawl_survives_conversion_error(monkeypatch, no_browser):
    links = '<a href="/a">a</a><a href="/b">b</a>'
    respx.get("https://s.test/").respond(200, text=page(LONG + links), headers=HTML)
    respx.get("https://s.test/a").respond(200, text=page(LONG + "<p>BOOM</p>"), headers=HTML)
    respx.get("https://s.test/b").respond(200, text=page(LONG + "<p>bien</p>"), headers=HTML)
    respx.get("https://s.test/robots.txt").respond(404)
    real = scraper._markdown

    def flaky(html, *a, **k):
        if "BOOM" in html:
            raise RecursionError("DOM demasiado anidado")
        return real(html, *a, **k)

    monkeypatch.setattr(content, "_markdown", flaky)
    async with Scraper(cache_ttl=0) as s:
        r = await s.crawl("https://s.test/", delay=0)
    by_url = {p["url"]: p for p in r["pages"]}
    assert r["success"] and r["pages_crawled"] == 3
    assert not by_url["https://s.test/a"]["success"] and "RecursionError" in by_url["https://s.test/a"]["error"]
    assert by_url["https://s.test/b"]["success"]


@respx.mock
async def test_crawl_follows_host_redirect_and_dedupes(no_browser):
    respx.get("http://viejo.test/").respond(301, headers={"location": "https://nuevo.test/"})
    respx.get("https://nuevo.test/").respond(
        200, text=page(LONG + '<a href="/x">x</a><a href="/y">y</a>'), headers=HTML)
    respx.get("https://nuevo.test/x").respond(200, text=page(LONG + "<p>x</p>"), headers=HTML)
    respx.get("https://nuevo.test/y").respond(301, headers={"location": "https://nuevo.test/x"})
    respx.get("http://viejo.test/robots.txt").respond(404)
    respx.get("https://nuevo.test/robots.txt").respond(404)
    async with Scraper(cache_ttl=0) as s:
        r = await s.crawl("http://viejo.test/", delay=0)
    assert r["redirected_to"] == "https://nuevo.test/"
    assert r["pages_crawled"] == 2 and r["duplicates_skipped"] == 1
    for p in r["pages"]:     # cada página trae su estimación de tokens y un extracto
        assert p["tokens_estimated"] > 0 and 0 < len(p["markdown"]) <= 2000


@respx.mock
async def test_crawl_subdomains(no_browser):
    respx.get("https://x.test/").respond(200, text=page(LONG + '<a href="https://docs.x.test/g">g</a>'), headers=HTML)
    respx.get("https://docs.x.test/g").respond(200, text=page(LONG), headers=HTML)
    respx.get("https://x.test/robots.txt").respond(404)
    respx.get("https://docs.x.test/robots.txt").respond(404)
    async with Scraper(cache_ttl=0) as s:
        sin = await s.crawl("https://x.test/", delay=0)
        con = await s.crawl("https://x.test/", delay=0, include_subdomains=True)
    assert sin["pages_crawled"] == 1 and con["pages_crawled"] == 2


@respx.mock
async def test_crawl_fails_when_start_fails(no_browser):
    respx.get("https://muerto.test/").respond(404, text="no", headers=HTML)
    respx.get("https://muerto.test/robots.txt").respond(404)
    async with Scraper(cache_ttl=0) as s:
        r = await s.crawl("https://muerto.test/", delay=0)
    assert r["success"] is False and "HTTP 404" in r["error"]


@respx.mock
async def test_crawl_robots_blocks_start(no_browser):
    respx.get("https://priv.test/robots.txt").respond(200, text="User-agent: *\nDisallow: /")
    async with Scraper(cache_ttl=0) as s:
        r = await s.crawl("https://priv.test/", delay=0)
    assert not r["success"] and "robots.txt" in r["error"]


@respx.mock
async def test_crawl_max_time_partial(monkeypatch, no_browser):
    respx.get("https://lento.test/robots.txt").respond(404)

    async def slow(self, url, **kw):
        await scraper.asyncio.sleep(5)
        return {"success": True, "url": url, "markdown": "x", "links": []}

    monkeypatch.setattr(Scraper, "scrape", slow)
    async with Scraper(cache_ttl=0) as s:
        r = await s.crawl("https://lento.test/", delay=0, max_time=0.2)
    assert r["partial"] is True and r["pending_urls"] == 1 and r["elapsed_s"] < 2


@respx.mock
async def test_map_gz_sitemap_unescape_and_search(no_browser):
    xml = ("<urlset><url><loc>https://m.test/canci%C3%B3n?a=1&amp;b=2</loc></url>"
           "<url><loc>https://m.test/precios</loc></url></urlset>").encode()
    respx.get("https://m.test/").respond(200, text=page(LONG), headers=HTML)
    respx.get("https://m.test/robots.txt").respond(200, text="Sitemap: https://m.test/s.xml.gz")
    respx.get("https://m.test/s.xml.gz").respond(200, content=gzip.compress(xml))
    async with Scraper(cache_ttl=0) as s:
        r = await s.map("https://m.test/", search="cancion")
    assert r["success"] and r["urls"] == ["https://m.test/canci%C3%B3n?a=1&b=2"]


@respx.mock
async def test_map_fails_when_nothing_found(no_browser):
    respx.get("https://muerto.test/").mock(side_effect=httpx.ConnectError("boom"))
    respx.get("https://muerto.test/robots.txt").mock(side_effect=httpx.ConnectError("boom"))
    respx.get("https://muerto.test/sitemap.xml").mock(side_effect=httpx.ConnectError("boom"))
    respx.get("https://muerto.test/sitemap_index.xml").mock(side_effect=httpx.ConnectError("boom"))
    async with Scraper(cache_ttl=0) as s:
        r = await s.map("https://muerto.test/")
    assert r["success"] is False


async def test_browser_failure_is_remembered(monkeypatch):
    s = Scraper(cache_ttl=0)
    s._browser_error = "sin navegador"
    async with s:
        r = await s.fetch_browser("https://x.test/")
    assert "sin navegador" in r.error


# ---------------------------------------------------------------- fase 3: robots y pool
from scraper import RobotsRules, browser_proxy_settings, convert_html  # noqa: E402


@respx.mock
async def test_robots_wildcards_and_longest_match(no_browser):
    respx.get("https://r.test/robots.txt").respond(
        200, text="User-agent: *\nDisallow: /\nAllow: /publico\nDisallow: /*?sort=\n")
    links = '<a href="/publico/a">a</a><a href="/publico/b?sort=1">b</a><a href="/privado">p</a>'
    respx.get("https://r.test/publico").respond(200, text=page(LONG + links), headers=HTML)
    respx.get("https://r.test/publico/a").respond(200, text=page(LONG), headers=HTML)
    async with Scraper(cache_ttl=0) as s:
        r = await s.crawl("https://r.test/publico", delay=0)
    assert [p["url"] for p in r["pages"]] == ["https://r.test/publico", "https://r.test/publico/a"]
    assert r["skipped_by_robots"] == 2


@respx.mock
async def test_robots_status_semantics():
    respx.get("https://a.test/robots.txt").respond(404)
    respx.get("https://b.test/robots.txt").respond(503)
    respx.get("https://c.test/robots.txt").mock(side_effect=httpx.ConnectError("x"))
    async with Scraper(cache_ttl=0) as s:
        a, b, c = (await s.robots("https://a.test/x"), await s.robots("https://b.test/x"),
                   await s.robots("https://c.test/x"))
        again = await s.robots("https://a.test/otra")
    assert a.status == "missing" and a.can_fetch("https://a.test/x")
    assert b.status == "unreachable" and not b.can_fetch("https://b.test/x")
    assert c.status == "unreachable"
    assert again is a          # una sola descarga por host


@respx.mock
async def test_crawl_refuses_when_robots_unreachable(no_browser):
    respx.get("https://caido.test/robots.txt").respond(500)
    async with Scraper(cache_ttl=0) as s:
        r = await s.crawl("https://caido.test/", delay=0)
        ok = await s.crawl("https://caido.test/", delay=0, respect_robots=False, max_pages=0)
    assert not r["success"] and "RFC 9309" in r["error"]
    assert "RFC 9309" not in str(ok)


@respx.mock
async def test_subdomain_uses_its_own_robots(no_browser):
    respx.get("https://x.test/robots.txt").respond(404)
    respx.get("https://docs.x.test/robots.txt").respond(200, text="User-agent: *\nDisallow: /privado")
    links = '<a href="https://docs.x.test/ok">ok</a><a href="https://docs.x.test/privado">no</a>'
    respx.get("https://x.test/").respond(200, text=page(LONG + links), headers=HTML)
    respx.get("https://docs.x.test/ok").respond(200, text=page(LONG), headers=HTML)
    async with Scraper(cache_ttl=0) as s:
        r = await s.crawl("https://x.test/", delay=0, include_subdomains=True)
    assert r["pages_crawled"] == 2 and r["skipped_by_robots"] == 1


@respx.mock
async def test_crawl_delay_is_respected(monkeypatch, no_browser):
    respx.get("https://lento.test/robots.txt").respond(200, text="User-agent: *\nCrawl-delay: 0.3\n")
    links = "".join(f'<a href="/p{i}">p{i}</a>' for i in range(3))
    respx.get("https://lento.test/").respond(200, text=page(LONG + links), headers=HTML)
    for i in range(3):
        respx.get(f"https://lento.test/p{i}").respond(200, text=page(LONG), headers=HTML)
    async with Scraper(cache_ttl=0) as s:
        r = await s.crawl("https://lento.test/", delay=0, concurrency=5)
    assert r["pages_crawled"] == 4 and r["crawl_delay"] == 0.3
    assert r["elapsed_s"] >= 0.8       # 4 peticiones separadas 0,3 s aunque haya 5 workers


@respx.mock
async def test_pool_does_not_wait_for_slowest(monkeypatch, no_browser):
    """Con un pool, una página lenta no frena a las demás (antes el lote entero la esperaba)."""
    respx.get("https://p.test/robots.txt").respond(404)
    real = Scraper.scrape

    async def scrape(self, url, **kw):
        if url.endswith("/lenta"):
            await scraper.asyncio.sleep(1.0)
        elif url != "https://p.test/":
            await scraper.asyncio.sleep(0.1)
        return await real(self, url, **kw)

    monkeypatch.setattr(Scraper, "scrape", scrape)
    links = '<a href="/lenta">l</a>' + "".join(f'<a href="/r{i}">r</a>' for i in range(6))
    respx.get("https://p.test/").respond(200, text=page(LONG + links), headers=HTML)
    respx.get(url__regex=r"https://p\.test/(lenta|r\d)").respond(200, text=page(LONG), headers=HTML)
    async with Scraper(cache_ttl=0) as s:
        r = await s.crawl("https://p.test/", delay=0, concurrency=2, max_depth=1)
    assert r["pages_crawled"] == 8
    # 6 rápidas en 1 worker (~0,6 s) mientras el otro espera la lenta (1 s): ~1 s en total.
    # Con lotes de 2 serían 4 lotes y el de la lenta tardaría 1 s más los otros 3 (~1,3 s).
    assert r["elapsed_s"] < 1.25


@respx.mock
async def test_map_filters_robots(no_browser):
    respx.get("https://m.test/").respond(
        200, text=page(LONG + '<a href="/a">a</a><a href="/admin/x">x</a>'), headers=HTML)
    respx.get("https://m.test/robots.txt").respond(200, text="User-agent: *\nDisallow: /admin\n")
    respx.get(url__regex=r"https://m\.test/sitemap.*").respond(404)
    async with Scraper(cache_ttl=0) as s:
        r = await s.map("https://m.test/")
        todo = await s.map("https://m.test/", respect_robots=False)
    assert "https://m.test/admin/x" not in r["urls"] and r["skipped_by_robots"] == 1
    assert "https://m.test/admin/x" in todo["urls"]


def test_convert_html_single_pass_detects_spa():
    assert convert_html('<html><body><div id="root"></div></body></html>', "https://x/", check_spa=True)["spa"]
    full = convert_html(page(LONG + '<a href="/a">a</a>'), "https://x/", check_spa=True)
    assert not full["spa"] and full["links"] == ["https://x/a"] and full["metadata"]["title"] == "Página"


def test_browser_proxy_settings():
    assert browser_proxy_settings({}) is None
    p = browser_proxy_settings({"HTTPS_PROXY": "http://us%40r:p%3Ass@proxy.corp:8080", "NO_PROXY": "localhost"})
    assert p == {"server": "http://proxy.corp:8080", "username": "us@r", "password": "p:ss", "bypass": "localhost"}
    assert browser_proxy_settings({"http_proxy": "proxy.corp:3128"}) == {"server": "http://proxy.corp:3128"}


def test_robots_rules_crawl_delay_cap():
    from protego import Protego
    r = RobotsRules("ok", Protego.parse("User-agent: *\nCrawl-delay: 9999\n"))
    assert r.crawl_delay == scraper.MAX_CRAWL_DELAY
    assert RobotsRules("missing").crawl_delay == 0
