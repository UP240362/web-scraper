import json
from datetime import datetime, timezone

import pytest
import respx

import cli
from conftest import LONG, page
from scraper import (MAX_ACTIONS, Scraper, describe_action, format_w3c_date, parse_actions,
                     parse_since, parse_sitemap, parse_w3c_date)

HTML = {"content-type": "text/html; charset=utf-8"}
XML = {"content-type": "application/xml"}
UTC = timezone.utc


# ---------- Acciones: validación ----------
def test_parse_actions_valid_and_normalized():
    raw = json.dumps([
        {"click": " #mas "}, {"type": "#q", "text": "hola"}, {"press": "Enter"},
        {"press": "Control+a", "selector": "#q"}, {"scroll": "bottom"}, {"scroll": -400},
        {"wait": 0}, {"wait_for": ".ok"},
    ])
    assert parse_actions(raw) == [
        {"click": "#mas"}, {"type": "#q", "text": "hola"}, {"press": "Enter"},
        {"press": "Control+a", "selector": "#q"}, {"scroll": "bottom"}, {"scroll": -400},
        {"wait": 0}, {"wait_for": ".ok"},
    ]
    assert parse_actions({"click": "a"}) == [{"click": "a"}]
    assert parse_actions(None) == [] and parse_actions("") == [] and parse_actions([]) == []


@pytest.mark.parametrize("bad,msg", [
    ("{no json", "JSON válido"),
    ("42", "lista"),
    ([1], "objeto"),
    ([{}], "exactamente una"),
    ([{"click": "a", "wait": 5}], "exactamente una"),
    ([{"click": "a", "text": "x"}], "clave no admitida"),
    ([{"click": ""}], "selector"),
    ([{"type": "#q"}], "text"),
    ([{"type": "#q", "text": "x" * 2001}], "text"),
    ([{"press": "Enter; rm"}], "tecla"),
    ([{"scroll": "top"}], "scroll"),
    ([{"scroll": 0}], "scroll"),
    ([{"scroll": True}], "scroll"),
    ([{"wait": 10_001}], "wait"),
    ([{"wait": "5"}], "wait"),
    ([{"wait": 1}] * (MAX_ACTIONS + 1), "Demasiadas"),
])
def test_parse_actions_rejects(bad, msg):
    with pytest.raises(ValueError, match=msg):
        parse_actions(bad)


def test_describe_action_hides_typed_text():
    assert "secreto" not in describe_action({"type": "#q", "text": "secreto"})
    assert describe_action({"press": "Enter", "selector": "#q"}) == "press 'Enter' en '#q'"


# ---------- Acciones: integración con scrape ----------
@respx.mock
async def test_actions_force_browser_and_are_part_of_cache_key(monkeypatch):
    calls = []

    async def fake(self, url, wait_for=None, wait_ms=0, screenshot_path=None, timeout_ms=None, actions=None):
        import scraper
        calls.append(actions)
        r = scraper.FetchResult(url=url, method="browser", status=200, final_url=url,
                                content_type="text/html", text=page(LONG))
        r.actions_done = len(actions or [])
        return r

    monkeypatch.setattr(Scraper, "fetch_browser", fake)
    respx.get("https://a.test/").respond(200, text=page(LONG), headers=HTML)
    async with Scraper(cache_ttl=3600) as s:
        plain = await s.scrape("https://a.test/")
        r1 = await s.scrape("https://a.test/", actions=[{"click": "#mas"}])
        r2 = await s.scrape("https://a.test/", actions='[{"click": "#mas"}]')
        r3 = await s.scrape("https://a.test/", actions=[{"click": "#otro"}])
    assert plain["method"] == "http" and "actions_done" not in plain
    assert r1["method"] == "browser" and r1["actions_done"] == 1 and r1["actions_total"] == 1
    assert r2.get("cached") is True                     # mismas acciones -> caché
    assert calls == [[{"click": "#mas"}], [{"click": "#otro"}]]
    assert not r3.get("cached")


@respx.mock
async def test_partial_actions_are_not_cached(monkeypatch):
    async def fake(self, url, *a, actions=None, **k):
        import scraper
        r = scraper.FetchResult(url=url, method="browser", status=200, final_url=url,
                                content_type="text/html", text=page(LONG), warning="La acción 2 falló")
        r.actions_done = 1
        return r

    monkeypatch.setattr(Scraper, "fetch_browser", fake)
    respx.get("https://a.test/").respond(200, text=page(LONG), headers=HTML)
    acts = [{"click": "#a"}, {"click": "#b"}]
    async with Scraper(cache_ttl=3600) as s:
        r = await s.scrape("https://a.test/", actions=acts)
        again = await s.scrape("https://a.test/", actions=acts)
    assert r["success"] and r["actions_done"] == 1 and "acción 2" in r["warning"]
    assert not again.get("cached")


@respx.mock
async def test_actions_not_run_when_browser_fails_says_so(no_browser):
    respx.get("https://a.test/").respond(200, text=page(LONG), headers=HTML)
    async with Scraper(cache_ttl=3600) as s:
        r = await s.scrape("https://a.test/", actions=[{"click": "#mas"}])
        again = await s.scrape("https://a.test/", actions=[{"click": "#mas"}])
    assert r["success"] and r["method"].startswith("http (navegador falló")
    assert r["actions_done"] == 0 and "No se ejecutaron las acciones" in r["warning"]
    assert not again.get("cached")


@respx.mock
async def test_actions_ignored_with_no_js(no_browser):
    respx.get("https://a.test/").respond(200, text=page(LONG), headers=HTML)
    async with Scraper(cache_ttl=0) as s:
        r = await s.scrape("https://a.test/", render_js=False, actions=[{"click": "#mas"}])
    assert r["success"] and no_browser == [] and "--actions" in r["warning"]
    assert r["actions_done"] == 0


async def test_invalid_actions_return_error_without_fetching():
    async with Scraper(cache_ttl=0) as s:
        r = await s.scrape("https://a.test/", actions=[{"explode": 1}])
    assert not r["success"] and "exactamente una" in r["error"]


def test_cli_actions_inline_and_file(monkeypatch, capsys, tmp_path):
    seen = []

    class Spy(Scraper):
        async def scrape(self, url, **kw):
            seen.append(kw["actions"])
            return {"success": True, "markdown": "", "url": url}

    monkeypatch.setattr(cli, "Scraper", Spy)
    cli.main(["https://x.test/", "--actions", '[{"scroll": "bottom"}]'])
    f = tmp_path / "acciones.json"
    f.write_text('\ufeff[{"click": "#mas"}]', encoding="utf-8")
    cli.main(["https://x.test/", "--actions", f"@{f}"])
    assert seen == [[{"scroll": "bottom"}], [{"click": "#mas"}]]
    capsys.readouterr()
    assert cli.main(["https://x.test/", "--actions", '[{"wait": -1}]']) == 1
    assert "wait" in json.loads(capsys.readouterr().out)["error"]
    assert cli.main(["https://x.test/", "--actions", "@no-existe.json"]) == 1
    assert "no se pudo leer" in json.loads(capsys.readouterr().out)["error"]


# ---------- Fechas ----------
@pytest.mark.parametrize("raw,expected", [
    ("2024-05-01", datetime(2024, 5, 1, tzinfo=UTC)),
    ("2024-05", datetime(2024, 5, 1, tzinfo=UTC)),
    ("2024", datetime(2024, 1, 1, tzinfo=UTC)),
    (" 2024-05-01T10:30:00Z ", datetime(2024, 5, 1, 10, 30, tzinfo=UTC)),
    ("2024-05-01T10:30+02:00", datetime(2024, 5, 1, 8, 30, tzinfo=UTC)),
    ("2024-05-01T10:30:15.123-0500", datetime(2024, 5, 1, 15, 30, 15, tzinfo=UTC)),
    ("2024-05-01 10:30:00", datetime(2024, 5, 1, 10, 30, tzinfo=UTC)),
])
def test_parse_w3c_date(raw, expected):
    assert parse_w3c_date(raw) == expected


@pytest.mark.parametrize("raw", ["", None, "ayer", "2024-13-01", "2024-02-30", "01/05/2024",
                                 "0001-01-01T00:00:00+01:00", "9999-12-31T23:59:00-05:00"])
def test_parse_w3c_date_invalid(raw):
    assert parse_w3c_date(raw) is None


def test_format_w3c_date():
    assert format_w3c_date(datetime(2024, 5, 1, tzinfo=UTC)) == "2024-05-01"
    assert format_w3c_date(datetime(2024, 5, 1, 8, 30, tzinfo=UTC)) == "2024-05-01T08:30:00Z"


def test_parse_since():
    now = datetime(2024, 6, 15, 17, 3, tzinfo=UTC)
    assert parse_since("7d", now) == datetime(2024, 6, 8, tzinfo=UTC)     # redondeado a 00:00 UTC
    assert parse_w3c_date("2024-06-08") >= parse_since("7d", now)        # el día de corte entra
    assert parse_since("2W", now) == datetime(2024, 6, 1, tzinfo=UTC)
    assert parse_since("1y", now) == datetime(2023, 6, 16, tzinfo=UTC)
    assert parse_since("2024-01-01") == datetime(2024, 1, 1, tzinfo=UTC)
    for bad in ("", "pronto", "7x", "-3d", "9999y"):
        with pytest.raises(ValueError):
            parse_since(bad)


def test_parse_sitemap_survives_extreme_dates():
    xml = "<urlset><url><loc>https://s.test/a</loc><lastmod>0001-01-01T00:00:00+01:00</lastmod></url></urlset>"
    assert parse_sitemap(xml) == (False, [("https://s.test/a", None)])


def test_cli_since_out_of_range_is_json(capsys):
    assert cli.main(["map", "https://x.test/", "--since", "9999y"]) == 1
    assert "fuera de rango" in json.loads(capsys.readouterr().out)["error"]


def test_parse_sitemap_entries_and_index():
    xml = """<urlset><url><loc>https://s.test/a?x=1&amp;y=2</loc><lastmod>2024-05-01</lastmod></url>
             <url><loc><![CDATA[https://s.test/b]]></loc></url>
             <url><loc>https://s.test/c</loc><lastmod>basura</lastmod></url></urlset>"""
    assert parse_sitemap(xml) == (False, [("https://s.test/a?x=1&y=2", datetime(2024, 5, 1, tzinfo=UTC)),
                                          ("https://s.test/b", None), ("https://s.test/c", None)])
    idx = "<sitemapindex><sitemap><loc>https://s.test/s1.xml</loc><lastmod>2023-01-01</lastmod></sitemap></sitemapindex>"
    assert parse_sitemap(idx) == (True, [("https://s.test/s1.xml", datetime(2023, 1, 1, tzinfo=UTC))])
    assert parse_sitemap("<raro><loc>https://s.test/z</loc></raro>") == (False, [("https://s.test/z", None)])


# ---------- map --since / --sort ----------
def _site():
    respx.get("https://s.test/").respond(200, text=page(LONG + '<a href="/sin-fecha">x</a>'), headers=HTML)
    respx.get("https://s.test/robots.txt").respond(200, text="Sitemap: https://s.test/index.xml\n")
    respx.get("https://s.test/index.xml").respond(200, headers=XML, text="""<sitemapindex>
        <sitemap><loc>https://s.test/nuevo.xml</loc><lastmod>2024-06-01</lastmod></sitemap>
        <sitemap><loc>https://s.test/viejo.xml</loc><lastmod>2020-01-01</lastmod></sitemap>
        </sitemapindex>""")
    respx.get("https://s.test/nuevo.xml").respond(200, headers=XML, text="""<urlset>
        <url><loc>https://s.test/blog/a</loc><lastmod>2024-05-01</lastmod></url>
        <url><loc>https://s.test/blog/c</loc><lastmod>2024-05-20T10:00:00+00:00</lastmod></url>
        <url><loc>https://s.test/blog/b</loc><lastmod>2023-12-31</lastmod></url>
        <url><loc>https://s.test/docs/d</loc></url>
        </urlset>""")
    return respx.get("https://s.test/viejo.xml").respond(200, headers=XML, text="""<urlset>
        <url><loc>https://s.test/blog/antiguo</loc><lastmod>2019-06-01</lastmod></url></urlset>""")


@respx.mock
async def test_map_since_filters_and_skips_old_sitemaps(no_browser):
    viejo = _site()
    async with Scraper(cache_ttl=0) as s:
        r = await s.map("https://s.test/", since="2024-01-01")
    assert r["success"] and r["urls"] == ["https://s.test/blog/a", "https://s.test/blog/c"]
    assert r["lastmod"] == {"https://s.test/blog/a": "2024-05-01", "https://s.test/blog/c": "2024-05-20T10:00:00Z"}
    assert r["since"] == "2024-01-01" and r["sitemaps_skipped_old"] == 1
    assert r["filtered_by_date"] == 4          # blog/b (vieja), docs/d, /sin-fecha y la portada (sin fecha)
    assert not viejo.called                    # el sitemap viejo ni se descargó


@respx.mock
async def test_map_sort_lastmod_with_search(no_browser):
    _site()
    async with Scraper(cache_ttl=0) as s:
        r = await s.map("https://s.test/", sort="lastmod", search="blog")
        plain = await s.map("https://s.test/")
    assert r["urls"] == ["https://s.test/blog/c", "https://s.test/blog/a", "https://s.test/blog/b",
                         "https://s.test/blog/antiguo"]
    assert "lastmod" in plain and "since" not in plain   # las fechas salen siempre que existan


@respx.mock
async def test_map_since_without_dates_warns(no_browser):
    respx.get("https://n.test/").respond(200, text=page(LONG), headers=HTML)
    respx.get("https://n.test/robots.txt").respond(404)
    respx.get("https://n.test/sitemap.xml").respond(200, headers=XML,
                                                     text="<urlset><url><loc>https://n.test/x</loc></url></urlset>")
    respx.get("https://n.test/sitemap_index.xml").respond(404)
    async with Scraper(cache_ttl=0) as s:
        r = await s.map("https://n.test/", since="30d")
        bad = await s.map("https://n.test/", since="mañana")
        badsort = await s.map("https://n.test/", sort="alfabético")
    assert r["success"] and r["urls"] == [] and "no trae fechas" in r["warning"]
    assert not bad["success"] and "Fecha no válida" in bad["error"]
    assert not badsort["success"]


def test_cli_map_since_and_sort(monkeypatch, capsys):
    seen = {}

    class Spy(Scraper):
        async def map(self, url, **kw):
            seen.update(kw)
            return {"success": True, "url": url, "urls": []}

    monkeypatch.setattr(cli, "Scraper", Spy)
    cli.main(["map", "https://x.test/", "--since", "2w", "--sort", "lastmod"])
    assert seen["since"] == "2w" and seen["sort"] == "lastmod"
    capsys.readouterr()
    assert cli.main(["map", "https://x.test/", "--since", "ayer"]) == 1
    assert "Fecha no válida" in json.loads(capsys.readouterr().out)["error"]
