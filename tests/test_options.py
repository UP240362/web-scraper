import json

import pytest
import respx

import cli
import scraper
from conftest import LONG, page
from scraper import (DEFAULT_ACCEPT_LANGUAGE, MAX_CONCURRENCY, Scraper, accept_language,
                     browser_locale, content_hash, paginate)

HTML = {"content-type": "text/html; charset=utf-8"}


# ---------- Idioma ----------
@pytest.mark.parametrize("value,expected", [
    (None, DEFAULT_ACCEPT_LANGUAGE),
    ("", DEFAULT_ACCEPT_LANGUAGE),
    ("en", "en"),
    ("en-US", "en-US,en;q=0.9"),
    ("pt-BR", "pt-BR,pt;q=0.9"),
    ("fr-FR,fr;q=0.9,en;q=0.5", "fr-FR,fr;q=0.9,en;q=0.5"),
    ("*", "*"),
    ("es-419", "es-419,es;q=0.9"),
    ("en-US, en;q=0.8\t,*;q=0.1", "en-US, en;q=0.8\t,*;q=0.1"),
])
def test_accept_language(value, expected):
    assert accept_language(value) == expected


@pytest.mark.parametrize("bad", ["en US", "en\r\nX-Evil: 1", "es;drop", "<script>", "english", "spanish",
                                 "-", "419", "*-x", "en\r\n,de", "en;\nq=1", "e"])
def test_accept_language_rejects_garbage(bad):
    with pytest.raises(ValueError):
        accept_language(bad)


def test_accept_language_env(monkeypatch):
    monkeypatch.setenv("SCRAPER_ACCEPT_LANGUAGE", "de")
    assert accept_language() == "de"
    assert accept_language("en") == "en"          # el argumento gana a la variable


@pytest.mark.parametrize("header,locale", [
    ("en-US,en;q=0.9", "en-US"), ("pt-BR", "pt-BR"), ("fr;q=0.8", "fr"), ("*", "en-US"),
    ("es-419", "es-419"), ("zh-Hant-TW", "zh-Hant-TW"), ("*-x", "en-US"),
])
def test_browser_locale(header, locale):
    assert browser_locale(header) == locale


@respx.mock
async def test_lang_sent_and_part_of_cache_key(no_browser):
    seen = []

    def handler(request):
        seen.append(request.headers["accept-language"])
        lang = request.headers["accept-language"].split(",")[0]
        return respx.MockResponse(200, text=page(f"<p>idioma {lang}</p>" + LONG), headers=HTML)

    respx.get("https://multi.test/").mock(side_effect=handler)
    async with Scraper(cache_ttl=3600, lang="en") as s:
        en = await s.scrape("https://multi.test/")
        assert s.locale == "en"
    async with Scraper(cache_ttl=3600) as s:
        es = await s.scrape("https://multi.test/")
    assert seen == ["en", DEFAULT_ACCEPT_LANGUAGE]    # el segundo no salió de la caché del primero
    assert "idioma en" in en["markdown"] and "idioma es-MX" in es["markdown"]


def test_cli_lang_flag(monkeypatch, capsys):
    seen = {}

    class Spy(Scraper):
        def __init__(self, **kw):
            seen.update(kw)
            super().__init__(**kw)

        async def scrape(self, url, **kw):
            return {"success": True, "markdown": "", "url": url}

    monkeypatch.setattr(cli, "Scraper", Spy)
    cli.main(["https://x.test/", "--lang", "en-GB"])
    assert seen["lang"] == "en-GB"
    capsys.readouterr()
    assert cli.main(["https://x.test/", "--lang", "en GB"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert not out["success"] and "Idioma no válido" in out["error"]


# ---------- content_hash ----------
def test_paginate_content_hash():
    text = "a" * 50 + "\n\n" + "b" * 50
    p1 = paginate(text, 0, 60)
    assert p1["content_hash"] == content_hash(text) and len(p1["content_hash"]) == 16
    assert "content_changed" not in paginate(text, p1["next_offset"], 60, expected_hash=p1["content_hash"])
    assert "content_changed" not in paginate(text, 0, 60, expected_hash=p1["content_hash"].upper())
    assert paginate(text + "x", 52, 60, expected_hash=p1["content_hash"])["content_changed"] is True


def test_content_hash_handles_lone_surrogates():
    assert len(content_hash("roto \ud800 aquí")) == 16


def test_cli_warns_when_page_changed(monkeypatch, capsys):
    bodies = iter(["uno " * 20, "dos " * 20])

    class Fake(Scraper):
        async def scrape(self, url, **kw):
            return {"success": True, "markdown": next(bodies), "url": url, "warning": "previo"}

    monkeypatch.setattr(cli, "Scraper", Fake)
    cli.main(["https://x.test/", "--max-chars", "30", "--no-links"])
    first = json.loads(capsys.readouterr().out)
    cli.main(["https://x.test/", "--max-chars", "30", "--offset", str(first["next_offset"]),
              "--content-hash", first["content_hash"], "--no-links"])
    second = json.loads(capsys.readouterr().out)
    assert second["content_changed"] is True
    assert second["warning"].startswith("previo ") and "offset 0" in second["warning"]


# ---------- Concurrencia ----------
@respx.mock
async def test_concurrency_is_capped(no_browser, monkeypatch):
    active = peak = 0
    real = Scraper.scrape

    async def counting(self, *a, **kw):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            import asyncio
            await asyncio.sleep(0.01)
            return await real(self, *a, **kw)
        finally:
            active -= 1

    monkeypatch.setattr(Scraper, "scrape", counting)
    links = "".join(f'<a href="/p{i}">p{i}</a>' for i in range(30))
    respx.get("https://c.test/robots.txt").respond(404)
    respx.get("https://c.test/").respond(200, text=page(LONG + links), headers=HTML)
    for i in range(30):
        respx.get(f"https://c.test/p{i}").respond(200, text=page(LONG), headers=HTML)
    async with Scraper(cache_ttl=0) as s:
        r = await s.crawl("https://c.test/", max_pages=31, concurrency=100, delay=0)
    assert r["success"] and r["pages_crawled"] == 31
    assert peak <= MAX_CONCURRENCY
    assert f"se limitó a {MAX_CONCURRENCY}" in r["warning"]


def test_cli_concurrency_validation(capsys):
    assert cli.main(["crawl", "https://x.test/", "--concurrency", "0"]) == 1
    assert "al menos 1" in json.loads(capsys.readouterr().out)["error"]


def test_scraper_module_exports():
    assert scraper.MAX_CONCURRENCY == 10
