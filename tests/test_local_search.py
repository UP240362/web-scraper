"""Archivos locales en scrape y el modo search."""

import json

import httpx
import pytest
import respx

import cli
import scraper
from conftest import LONG, page
from scraper import Scraper, local_path, parse_brave, parse_duckduckgo, parse_searxng, search_provider
from test_parse import _tiny_pdf
from webscraper import content

HTML = {"content-type": "text/html; charset=utf-8"}


# ---------------------------------------------------------------- archivos locales

def test_local_path_detection(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("hola", encoding="utf-8")
    assert local_path(str(f)) == f
    assert local_path(f.as_uri()) == f
    assert local_path(str(tmp_path)) == tmp_path                     # carpeta: error claro después
    assert local_path(str(tmp_path / "no-existe.pdf")) is not None   # tiene forma de ruta
    assert local_path("./no-existe.md") is not None
    for web in ("https://x.test/a.pdf", "http://x.test", "ejemplo.com", "//cdn.test/a.js", ""):
        assert local_path(web) is None


async def _scrape(target, **kw):
    async with Scraper(cache_ttl=0) as s:
        return await s.scrape(str(target), **kw)


async def test_local_csv_becomes_markdown_table(tmp_path):
    f = tmp_path / "datos.csv"
    f.write_text('nombre;ciudad\nAna;León\nLuis;"Mérida | Yuc"\n', encoding="cp1252")
    r = await _scrape(f)
    assert r["success"] and r["method"] == "local" and r["final_url"].startswith("file:")
    assert r["markdown"].splitlines() == [
        "| nombre | ciudad |", "| --- | --- |", "| Ana | León |", "| Luis | Mérida \\| Yuc |"]
    assert r["metadata"]["rows"] == 2 and r["metadata"]["columns"] == 2


async def test_local_tsv_and_ragged_rows(tmp_path):
    f = tmp_path / "t.tsv"
    f.write_text("a\tb\tc\n1\t2\n", encoding="utf-8")
    r = await _scrape(f)
    assert r["markdown"].splitlines()[-1] == "| 1 | 2 |  |"


async def test_local_html_json_text_and_pdf(tmp_path, monkeypatch):
    monkeypatch.setattr(content, "pdf_engine", lambda: "pypdf")
    (tmp_path / "p.html").write_text(
        page('<h1>Título</h1><a href="https://web.test/x">web</a>' + LONG, "Mi página"), encoding="utf-8")
    (tmp_path / "d.json").write_text('{"a": [1, 2]}', encoding="utf-8")
    (tmp_path / "n.md").write_text("# Notas\n\ntexto", encoding="utf-8")
    (tmp_path / "doc.pdf").write_bytes(_tiny_pdf())
    html = await _scrape(tmp_path / "p.html")
    assert html["success"] and "# Título" in html["markdown"]
    assert "https://web.test/x" in html["links"] + html["external_links"]
    assert json.loads((await _scrape(tmp_path / "d.json"))["markdown"]) == {"a": [1, 2]}
    assert (await _scrape(tmp_path / "n.md"))["markdown"] == "# Notas\n\ntexto"
    pdf = await _scrape(tmp_path / "doc.pdf")
    assert pdf["success"] and "Hola PDF de prueba" in pdf["markdown"] and pdf["metadata"]["pages"] == 1


async def test_local_errors(tmp_path):
    (tmp_path / "x.bin").write_bytes(b"\x00\x01binario")
    r = await _scrape(tmp_path / "x.bin")
    assert r["success"] is False and "no soportado" in r["error"]
    r = await _scrape(tmp_path)
    assert r["success"] is False and "carpeta" in r["error"]
    r = await _scrape(tmp_path / "falta.pdf")
    assert r["success"] is False and "no existe" in r["error"]
    big = tmp_path / "big.txt"
    big.write_text("x" * 100, encoding="utf-8")
    async with Scraper(cache_ttl=0, max_bytes=10) as s:
        r = await s.scrape(str(big))
    assert r["success"] is False and "límite" in r["error"]


async def test_local_ignores_browser_options(tmp_path, no_browser):
    f = tmp_path / "a.txt"
    f.write_text("hola", encoding="utf-8")
    r = await _scrape(f, render_js=True, wait_for="#x")
    assert r["success"] and "se ignoraron" in r["warning"] and no_browser == []


async def test_crawl_and_map_do_not_read_local_files(tmp_path):
    f = tmp_path / "a.html"
    f.write_text(page(LONG), encoding="utf-8")
    async with Scraper(cache_ttl=0) as s:
        c = await s.crawl(str(f), max_pages=1)
        m = await s.map(str(f))
    assert c["success"] is False and m["success"] is False


def test_cli_shortcut_with_local_file(tmp_path, monkeypatch, capsys):
    f = tmp_path / "a.txt"
    f.write_text("hola", encoding="utf-8")
    code = cli.main(["--no-js", str(f)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["success"] and out["markdown"] == "hola" and out["method"] == "local"


# ---------------------------------------------------------------- buscadores: análisis

DDG_HTML = """<html><body>
<div class="result results_links result--ad"><a class="result__a" href="https://ads.test/x">Anuncio</a></div>
<div class="result results_links">
  <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.python.org%2F3%2Flibrary%2Fasyncio.html&amp;rut=abc">asyncio — E/S <b>asíncrona</b></a>
  <a class="result__snippet">Biblioteca para escribir código concurrente.</a>
</div>
<div class="result results_links">
  <a class="result__a" href="https://realpython.com/async-io-python/?utm_source=x">Async IO</a>
</div>
</body></html>"""

DDG_CHALLENGE = '<html><body><form action="//duckduckgo.com/anomaly.js?sv=html"></form></body></html>'


def test_parse_duckduckgo():
    hits, blocked = parse_duckduckgo(DDG_HTML)
    assert not blocked
    assert [h["url"] for h in hits] == ["https://docs.python.org/3/library/asyncio.html",
                                         "https://realpython.com/async-io-python/"]
    assert hits[0]["title"] == "asyncio — E/S asíncrona"
    assert hits[0]["snippet"] == "Biblioteca para escribir código concurrente."
    assert parse_duckduckgo(DDG_CHALLENGE) == ([], True)


def test_parse_brave_and_searxng():
    hits, more = parse_brave({
        "query": {"more_results_available": True},
        "web": {"results": [
            {"title": "A", "url": "https://a.test/", "description": "uno <strong>dos</strong> &amp; tres",
             "page_age": "2025-01-02T00:00:00"},
            {"title": "malo", "url": "javascript:alert(1)"},
        ]}})
    assert more and hits == [{"title": "A", "url": "https://a.test/", "snippet": "uno dos & tres",
                              "published": "2025-01-02T00:00:00"}]
    assert parse_searxng({"results": [
        {"title": "B", "url": "https://b.test/p", "content": "texto", "engine": "bing"}]}) == [
        {"title": "B", "url": "https://b.test/p", "snippet": "texto", "engine": "bing"}]


def test_search_provider_choice():
    assert search_provider(env={}) == "duckduckgo"
    assert search_provider(env={"BRAVE_API_KEY": "k"}) == "brave"
    assert search_provider(env={"BRAVE_API_KEY": "k", "SCRAPER_SEARXNG_URL": "http://localhost:8888"}) == "searxng"
    assert search_provider("brave", env={}) == "brave"
    assert search_provider(env={"SCRAPER_SEARCH_PROVIDER": "searxng"}) == "searxng"
    with pytest.raises(ValueError):
        search_provider("google", env={})


# ---------------------------------------------------------------- buscadores: llamadas

@respx.mock
async def test_search_duckduckgo_results_and_language():
    route = respx.post(scraper.DUCKDUCKGO_ENDPOINT).respond(200, text=DDG_HTML, headers=HTML)
    async with Scraper(cache_ttl=0, lang="es-MX") as s:
        r = await s.search("python asyncio", limit=1)
    assert r["success"] and r["provider"] == "duckduckgo" and r["results_total"] == 1
    assert r["results"][0]["position"] == 1 and "next_page" not in r
    assert b"kl=mx-es" in route.calls[0].request.content


@respx.mock
async def test_search_duckduckgo_challenge_is_reported_not_bypassed(no_browser):
    respx.post(scraper.DUCKDUCKGO_ENDPOINT).respond(202, text=DDG_CHALLENGE, headers=HTML)
    async with Scraper(cache_ttl=3600) as s:
        r = await s.search("python")
        r2 = await s.search("python")   # el error no se guarda en caché
    assert r["success"] is False and r["blocked"] is True and "BRAVE_API_KEY" in r["error"]
    assert "cached" not in r2 and no_browser == []


@respx.mock
async def test_search_brave(monkeypatch):
    monkeypatch.setenv("BRAVE_API_KEY", "clave-de-prueba")
    route = respx.get(scraper.BRAVE_ENDPOINT).respond(200, json={
        "query": {"more_results_available": True},
        "web": {"results": [{"title": "A", "url": "https://a.test/", "description": "x"}]}})
    async with Scraper(cache_ttl=0, lang="pt-BR") as s:
        r = await s.search("busca", site="a.test", page=2)
    req = route.calls[0].request
    assert req.headers["X-Subscription-Token"] == "clave-de-prueba"
    assert req.url.params["q"] == "busca site:a.test" and req.url.params["offset"] == "1"
    assert req.url.params["search_lang"] == "pt" and req.url.params["country"] == "BR"
    assert r["success"] and r["provider"] == "brave" and r["next_page"] == 3


@respx.mock
async def test_search_brave_errors(monkeypatch):
    async with Scraper(cache_ttl=0) as s:
        r = await s.search("x", provider="brave")
        assert "Falta BRAVE_API_KEY" in r["error"]
        monkeypatch.setenv("BRAVE_API_KEY", "mala")
        respx.get(scraper.BRAVE_ENDPOINT).respond(401, json={})
        r = await s.search("x")
    assert r["success"] is False and "rechazó la clave" in r["error"]


@respx.mock
async def test_search_searxng_local_instance_and_cache(monkeypatch):
    monkeypatch.setenv("SCRAPER_SEARXNG_URL", "http://localhost:8888/")
    route = respx.get("http://localhost:8888/search").respond(200, json={"results": [
        {"title": "A", "url": "https://a.test/", "content": "uno"},
        {"title": "A otra vez", "url": "https://a.test/#arriba", "content": "dup"},
        {"title": "B", "url": "https://b.test/", "content": "dos"}]})
    async with Scraper(cache_ttl=3600) as s:   # localhost se permite: lo configuró el usuario
        r = await s.search("hola mundo")
        r2 = await s.search("hola mundo")
    assert route.call_count == 1 and r2["cached"] is True
    assert route.calls[0].request.url.params["format"] == "json"
    assert [h["url"] for h in r["results"]] == ["https://a.test/", "https://b.test/"]
    assert r["next_page"] == 2


@respx.mock
async def test_search_searxng_without_json(monkeypatch):
    monkeypatch.setenv("SCRAPER_SEARXNG_URL", "https://searx.test")
    respx.get("https://searx.test/search").respond(403, text="Forbidden")
    async with Scraper(cache_ttl=0) as s:
        r = await s.search("x")
    assert r["success"] is False and "format=json" in r["error"]


@respx.mock
async def test_search_and_scrape_top_results(monkeypatch, no_browser):
    monkeypatch.setenv("SCRAPER_SEARXNG_URL", "https://searx.test")
    respx.get("https://searx.test/search").respond(200, json={"results": [
        {"title": "A", "url": "https://a.test/", "content": "uno"},
        {"title": "B", "url": "https://b.test/", "content": "dos"},
        {"title": "C", "url": "https://c.test/", "content": "tres"}]})
    respx.get("https://a.test/").respond(200, text=page("<h1>Página A</h1>" + LONG), headers=HTML)
    respx.get("https://b.test/").respond(404, text="no", headers=HTML)
    async with Scraper(cache_ttl=0) as s:
        r = await s.search("x", scrape_results=2, page_chars=50)
    a, b, c = r["results"]
    assert a["markdown"].startswith("# Página A") and len(a["markdown"]) == 50 and a["truncated"]
    assert b["scrape_error"] == "HTTP 404" and "markdown" not in c
    assert r["pages_scraped"] == 1


@respx.mock
async def test_search_results_are_still_ssrf_checked(monkeypatch):
    monkeypatch.setenv("SCRAPER_SEARXNG_URL", "https://searx.test")
    respx.get("https://searx.test/search").respond(200, json={"results": [
        {"title": "interno", "url": "http://127.0.0.1/admin", "content": ""}]})
    async with Scraper(cache_ttl=0) as s:
        r = await s.search("x", scrape_results=1)
    assert "Bloqueado" in r["results"][0]["scrape_error"]


def test_cli_search_args(monkeypatch, capsys):
    seen = {}

    async def fake_run(args):
        seen.update(cmd=args.command, query=args.query, limit=args.limit, scrape=args.scrape)
        return {"success": True}

    monkeypatch.setattr(cli, "run", fake_run)
    assert cli.main(["search", "ley", "federal", "--limit", "5", "--scrape", "2"]) == 0
    assert seen == {"cmd": "search", "query": ["ley", "federal"], "limit": 5, "scrape": 2}
    capsys.readouterr()
    assert cli.main(["search", "x", "--limit", "500"]) == 1
    assert "entre 1 y 50" in json.loads(capsys.readouterr().out)["error"]


@respx.mock
async def test_search_empty_query_and_network_error():
    respx.post(scraper.DUCKDUCKGO_ENDPOINT).mock(side_effect=httpx.ConnectError("sin red"))
    async with Scraper(cache_ttl=0) as s:
        assert "vacía" in (await s.search("   "))["error"]
        r = await s.search("hola")
    assert r["success"] is False and "ConnectError" in r["error"]


@respx.mock
async def test_search_invalid_json_and_brave_page_limit(monkeypatch):
    monkeypatch.setenv("SCRAPER_SEARXNG_URL", "https://searx.test")
    respx.get("https://searx.test/search").respond(200, text="<html>proxy</html>")
    async with Scraper(cache_ttl=0) as s:
        r = await s.search("x")
        assert r["success"] is False and "JSON" in r["error"]
        monkeypatch.setenv("BRAVE_API_KEY", "k")
        r = await s.search("x", provider="brave", page=11)
    assert r["success"] is False and "10 páginas" in r["error"]
