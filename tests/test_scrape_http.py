import gzip

import httpx
import pytest
import respx

import scraper
from conftest import LONG, page
from scraper import Scraper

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
    real = scraper.html_to_markdown

    def flaky(html, url, only_main_content=True):
        if "BOOM" in html:
            raise RecursionError("DOM demasiado anidado")
        return real(html, url, only_main_content)

    monkeypatch.setattr(scraper, "html_to_markdown", flaky)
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


@respx.mock
async def test_crawl_subdomains(no_browser):
    respx.get("https://x.test/").respond(200, text=page(LONG + '<a href="https://docs.x.test/g">g</a>'), headers=HTML)
    respx.get("https://docs.x.test/g").respond(200, text=page(LONG), headers=HTML)
    respx.get("https://x.test/robots.txt").respond(404)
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
