import pytest
import respx

import cli
from conftest import LONG, page
from scraper import Scraper, is_non_public_ip

HTML = {"content-type": "text/html; charset=utf-8"}


@pytest.mark.parametrize("ip", [
    "127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.10", "169.254.169.254", "100.64.0.1",
    "0.0.0.0", "::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1", "224.0.0.1",
])
def test_non_public_ips(ip):
    assert is_non_public_ip(ip)


@pytest.mark.parametrize("ip", ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111", "example.com"])
def test_public_ips_and_names(ip):
    assert not is_non_public_ip(ip)


@respx.mock
async def test_loopback_and_metadata_blocked(no_browser):
    async with Scraper(cache_ttl=0) as s:
        a = await s.scrape("http://127.0.0.1:8000/admin")
        b = await s.scrape("http://169.254.169.254/latest/meta-data/")
        c = await s.scrape("http://[::1]/")
    for r in (a, b, c):
        assert not r["success"] and r["blocked_private"] and "--allow-private" in r["error"]
    assert no_browser == []          # tampoco se intenta con el navegador
    assert not respx.calls           # ni siquiera sale la petición


@respx.mock
async def test_localhost_names_blocked_even_if_dns_says_nothing(no_browser):
    async with Scraper(cache_ttl=0) as s:     # el DNS simulado no resuelve nada
        for u in ("http://localhost:3000/", "http://api.localhost/", "http://LOCALHOST./x"):
            r = await s.scrape(u)
            assert r["blocked_private"] and "propia máquina" in r["error"], u


@respx.mock
async def test_hostname_resolving_to_private_blocked(fake_dns, no_browser):
    fake_dns["intranet.test"] = ["10.0.0.5"]
    fake_dns["mixto.test"] = ["93.184.216.34", "192.168.0.2"]
    async with Scraper(cache_ttl=0) as s:
        a = await s.scrape("https://intranet.test/")
        b = await s.scrape("https://mixto.test/")
    assert "10.0.0.5" in a["error"] and a["blocked_private"]
    assert "192.168.0.2" in b["error"]


@respx.mock
async def test_redirect_to_internal_blocked(no_browser):
    respx.get("https://publico.test/x").respond(302, headers={"location": "http://169.254.169.254/latest"})
    async with Scraper(cache_ttl=0) as s:
        r = await s.scrape("https://publico.test/x")
    assert not r["success"] and r["blocked_private"] and "169.254.169.254" in r["error"]
    assert len(respx.calls) == 1     # la redirección no llega a pedirse


@respx.mock
async def test_allow_private_flag_and_env(monkeypatch, no_browser):
    respx.get("http://127.0.0.1:8000/").respond(200, text=page(LONG), headers=HTML)
    async with Scraper(cache_ttl=0, allow_private=True) as s:
        assert (await s.scrape("http://127.0.0.1:8000/"))["success"]
    monkeypatch.setenv("SCRAPER_ALLOW_PRIVATE", "1")
    async with Scraper(cache_ttl=0) as s:
        assert (await s.scrape("http://127.0.0.1:8000/"))["success"]


async def test_browser_blocks_before_launching():
    s = Scraper(cache_ttl=0)
    s._browser_error = "no debería intentar abrir el navegador"
    async with s:
        r = await s.fetch_browser("http://192.168.1.1/")
    assert r.blocked_private and "192.168.1.1" in r.error


@respx.mock
async def test_crawl_does_not_follow_links_to_internal_hosts(fake_dns, no_browser):
    fake_dns["s.test"] = ["93.184.216.34"]
    fake_dns["admin.s.test"] = ["10.0.0.9"]
    respx.get("https://s.test/robots.txt").respond(404)
    respx.get("https://admin.s.test/robots.txt").mock(side_effect=AssertionError("no debe pedirse"))
    respx.get("https://s.test/").respond(
        200, text=page(LONG + '<a href="https://admin.s.test/panel">panel</a>'), headers=HTML)
    async with Scraper(cache_ttl=0) as s:
        r = await s.crawl("https://s.test/", delay=0, include_subdomains=True)
    assert r["success"] and r["pages_crawled"] == 1
    assert r["skipped_private"] == 1 and r["skipped_by_robots"] == 0


def test_cli_allow_private_flag(monkeypatch, capsys):
    seen = {}

    class Spy(Scraper):
        def __init__(self, **kw):
            seen.update(kw)
            super().__init__(**kw)

        async def scrape(self, url, **kw):
            return {"success": True, "markdown": "", "url": url}

    monkeypatch.setattr(cli, "Scraper", Spy)
    cli.main(["http://127.0.0.1/", "--allow-private"])
    assert seen["allow_private"] is True
    cli.main(["http://127.0.0.1/"])
    assert seen["allow_private"] is None     # None = usa SCRAPER_ALLOW_PRIVATE
    capsys.readouterr()
