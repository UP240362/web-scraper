import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import scraper  # noqa: E402
from webscraper import places_search, util  # noqa: E402  (los parches van al módulo que usa cada nombre)


@pytest.fixture(autouse=True)
def _isolated_cache(tmp_path, monkeypatch):
    """Cada test con su propia caché vacía."""
    monkeypatch.setattr(util, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(scraper.DiskCache.__init__, "__defaults__", (tmp_path / "cache",))
    # Variables del entorno del usuario que cambiarían el comportamiento esperado por los tests
    for var in ("SCRAPER_ACCEPT_LANGUAGE", "SCRAPER_ALLOW_PRIVATE", "SCRAPER_SEARXNG_URL", "BRAVE_API_KEY",
                "SCRAPER_SEARCH_PROVIDER", "GOOGLE_PLACES_API_KEY", "SCRAPER_PLACES_PROVIDER",
                "SCRAPER_NOMINATIM_URL", "SCRAPER_OVERPASS_URL", "INEGI_DENUE_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    scraper.DiskCache._pruned_dirs.clear()


@pytest.fixture
def no_browser(monkeypatch):
    """Sustituye el navegador por un espía que registra las llamadas."""
    calls = []

    async def fake(self, url, *a, **k):
        calls.append(url)
        return scraper.FetchResult(url=url, method="browser", error="navegador simulado")

    monkeypatch.setattr(scraper.Scraper, "fetch_browser", fake)
    return calls


def page(body: str, title: str = "Página") -> str:
    return f"<html><head><title>{title}</title></head><body><main>{body}</main></body></html>"


LONG = "<p>" + ("Contenido real de la página con suficiente texto visible. " * 20) + "</p>"


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    """DNS simulado: los tests no consultan la red. Hosts sin entrada = no resuelven
    (se permiten y respx contesta). Añade entradas para simular hosts internos."""
    table: dict[str, list[str]] = {}

    async def resolve(self, host):
        return table.get(host, [])

    monkeypatch.setattr(scraper.Scraper, "_resolve", resolve)
    return table


@pytest.fixture(autouse=True)
def fake_mail_dns(monkeypatch):
    """Ningún test consulta registros MX reales: los dominios de esta tabla dicen si reciben correo
    (True/False) o si el DNS no respondió (None); el resto reciben correo."""
    table: dict[str, bool | None] = {}

    async def fake(resolver, domain, dns):
        return table.get(domain, True)

    monkeypatch.setattr(places_search, "_mail_domain_ok", fake)
    return table


scraper.REAL_MAIL_DOMAIN_OK = scraper._mail_domain_ok     # para probar la función real con un resolver falso
