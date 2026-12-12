"""Modo places: OpenStreetMap (Nominatim + Overpass), Google Places API, correos y CSV/JSONL."""

import csv
import json
from urllib.parse import parse_qs

import httpx
import pytest
import respx

import cli
import scraper
from scraper import Scraper


OVERPASS = scraper.OVERPASS_ENDPOINTS[0]
GEO = [{"lat": "21.88", "lon": "-102.29", "display_name": "Aguascalientes, México"}]
JSON = {"content-type": "application/json"}
HTML = {"content-type": "text/html; charset=utf-8"}

ELEMENTS = {"elements": [
    {"type": "node", "id": 1, "lat": 21.881, "lon": -102.29,
     "tags": {"amenity": "cafe", "name": "Café Lejano", "website": "cafelejano.mx",
              "addr:street": "Madero", "addr:housenumber": "10", "addr:city": "Aguascalientes",
              "phone": "+52 449 000 0000", "opening_hours": "Mo-Su 08:00-20:00"}},
    {"type": "way", "id": 2, "center": {"lat": 21.8801, "lon": -102.29},
     "tags": {"amenity": "cafe", "name": "Café Cercano", "contact:email": "hola@cercano.mx"}},
    {"type": "node", "id": 3, "lat": 21.88011, "lon": -102.29,   # mismo negocio como punto
     "tags": {"amenity": "cafe", "name": "Café Cercano"}},
    {"type": "way", "id": 4, "center": {"lat": 21.88, "lon": -102.29},
     "tags": {"highway": "residential", "name": "Calle Café"}},    # no es un negocio
    {"type": "node", "id": 5, "lat": 21.8800, "lon": -102.29, "tags": {"amenity": "cafe"}},
]}


def _ql(route) -> str:
    return parse_qs(route.calls.last.request.content.decode())["data"][0]


# ---------------------------------------------------------------- funciones puras

def test_osm_filters_categories_plural_and_accents():
    assert scraper.osm_filters("Cafeterías") == (['["amenity"="cafe"]'], None)
    assert scraper.osm_filters("hoteles")[0] == ['["tourism"="hotel"]']
    assert scraper.osm_filters("salón de belleza")[0] == ['["shop"~"^(hairdresser|beauty)$"]']
    assert set(scraper.osm_filters("farmacias")[0]) == {'["amenity"="pharmacy"]', '["shop"="chemist"]'}
    filters, name_re = scraper.osm_filters("Starbucks")
    assert filters == [] and name_re.startswith("(^|[ '-])") and "st[aáà]rb" in name_re
    assert scraper.osm_filters("") == ([], None)


def test_parse_bbox_and_tags():
    assert scraper.parse_bbox("21.8, -102.4, 21.9,-102.2") == (21.8, -102.4, 21.9, -102.2)
    for bad in ("1,2,3", "21.9,-102.4,21.8,-102.2", "a,b,c,d", "0,0,100,1"):
        with pytest.raises(ValueError):
            scraper.parse_bbox(bad)
    assert scraper.parse_osm_tag("shop=car_repair") == '["shop"="car_repair"]'
    assert scraper.parse_osm_tag("craft") == '["craft"]'
    for bad in ('shop="x', "a b=c", "x=\\y", ""):
        with pytest.raises(ValueError):
            scraper.parse_osm_tag(bad)


def test_places_provider_order():
    assert scraper.places_provider(env={}) == "osm"
    assert scraper.places_provider(env={"GOOGLE_PLACES_API_KEY": "k"}) == "google"
    assert scraper.places_provider("osm", env={"GOOGLE_PLACES_API_KEY": "k"}) == "osm"
    assert scraper.places_provider(env={"SCRAPER_PLACES_PROVIDER": "google"}) == "google"
    with pytest.raises(ValueError):
        scraper.places_provider("maps")


def test_parse_overpass_filters_dedupes_and_sorts():
    places = scraper.parse_overpass(ELEMENTS, center=(21.88, -102.29))
    assert [p["name"] for p in places] == ["Café Cercano", "Café Lejano", ""]   # sin nombre al final
    near, far = places[0], places[1]
    assert near["emails"] == ["hola@cercano.mx"] and near["maps_url"].endswith("/way/2")
    assert far["website"] == "https://cafelejano.mx/"
    assert far["address"] == "Madero 10, Aguascalientes"
    assert far["distance_m"] > near["distance_m"]


def test_extract_emails_and_contact_links():
    html = """<html><body><a href="mailto:Ventas@Negocio.mx?subject=Hola">Escríbenos</a>
      <p>Informes: info@negocio.mx. Logo: logo@2x.png, prueba@example.com</p>
      <script>var x = "oculto@negocio.mx";</script>
      <a href="/contacto">Contacto</a><a href="/nosotros">Nosotros</a><a href="/blog">Blog</a>
      <a href="https://otro.com/contact">Otro</a></body></html>"""
    assert scraper.extract_emails(html) == ["ventas@negocio.mx", "info@negocio.mx"]
    assert scraper.contact_links(html, "https://negocio.mx/") == [
        "https://negocio.mx/contacto", "https://negocio.mx/nosotros"]


def test_write_places_file_csv_and_jsonl(tmp_path):
    places = [{"position": 1, "name": "Café Ñandú", "emails": ["a@b.mx", "c@d.mx"], "lat": 1.5}]
    out = scraper.write_places_file(places, str(tmp_path / "x" / "l.csv"))
    rows = list(csv.DictReader(open(out, encoding="utf-8-sig")))
    assert rows[0]["name"] == "Café Ñandú" and rows[0]["emails"] == "a@b.mx; c@d.mx"
    assert list(rows[0]) == list(scraper.PLACES_CSV_COLUMNS)
    out = scraper.write_places_file(places, str(tmp_path / "l.jsonl"))
    assert json.loads(open(out, encoding="utf-8").read())["name"] == "Café Ñandú"
    with pytest.raises(ValueError):
        scraper.write_places_file(places, str(tmp_path / "l.txt"))


# ---------------------------------------------------------------- OpenStreetMap

@respx.mock
async def test_places_osm_end_to_end_with_cache():
    geo = respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=GEO)
    over = respx.post(OVERPASS).respond(200, json=ELEMENTS, headers=JSON)
    async with Scraper(cache_ttl=3600) as s:
        res = await s.places("cafeterías", near="Aguascalientes", radius_m=800, limit=2)
        again = await s.places("cafeterías", near="Aguascalientes", radius_m=800, limit=2)
    assert res["success"] and res["provider"] == "osm" and res["results_total"] == 2
    assert res["radius_m"] == 800 and res["center"]["lat"] == 21.88
    assert "OpenStreetMap" in res["attribution"]
    assert [p["position"] for p in res["places"]] == [1, 2]
    ql = _ql(over)
    assert '["amenity"="cafe"](around:800,21.880000,-102.290000)' in ql and "[timeout:60]" in ql
    assert geo.calls.last.request.headers["user-agent"].startswith("web-scraper/")
    assert again.get("cached") and over.call_count == 1 and geo.call_count == 1


@respx.mock
async def test_places_osm_name_search_bbox_and_tags():
    over = respx.post(OVERPASS).respond(200, json={"elements": []}, headers=JSON)
    async with Scraper(cache_ttl=0) as s:
        res = await s.places("Starbucks", bbox="21.8,-102.4,21.9,-102.2", tags=["shop=coffee"])
    assert res["success"] and res["results_total"] == 0 and "Sin resultados" in res["warning"]
    ql = _ql(over)
    assert '["shop"="coffee"](21.800000,-102.400000,21.900000,-102.200000)' in ql
    assert 'nwr["name"~"(^|[ \'-])st[aáà]rb' in ql


@respx.mock
async def test_places_osm_falls_back_to_next_overpass_instance():
    respx.post(scraper.OVERPASS_ENDPOINTS[0]).mock(side_effect=httpx.ReadTimeout("lento"))
    respx.post(scraper.OVERPASS_ENDPOINTS[1]).respond(504, text="Gateway Timeout")
    respx.post(scraper.OVERPASS_ENDPOINTS[2]).respond(200, json=ELEMENTS, headers=JSON)
    respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=GEO)
    async with Scraper(cache_ttl=0) as s:
        res = await s.places("cafe", near="Aguascalientes")
    assert res["success"] and res["results_total"] == 3


@respx.mock
async def test_places_osm_all_instances_fail_reports_each():
    respx.post(scraper.OVERPASS_ENDPOINTS[0]).respond(429)
    respx.post(scraper.OVERPASS_ENDPOINTS[1]).respond(
        200, text="<p><strong>Error</strong>: runtime error: base de datos caída</p>", headers=HTML)
    respx.post(scraper.OVERPASS_ENDPOINTS[2]).respond(200, json={"elements": [], "remark": "runtime error: timed out"},
                                                      headers=JSON)
    respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=GEO)
    async with Scraper(cache_ttl=3600) as s:
        res = await s.places("cafe", near="Aguascalientes")
        assert not s.cache.get("places:" + json.dumps(["osm", ["", ""], "cafe", "Aguascalientes", 20, None, None,
                                                        [], "es", "MX"]))
    assert not res["success"]
    assert "HTTP 429" in res["error"] and "base de datos caída" in res["error"] and "timed out" in res["error"]


@respx.mock
async def test_places_input_errors():
    respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=[])
    async with Scraper(cache_ttl=0) as s:
        assert "--near" in (await s.places("cafe"))["error"]
        assert "Indica qué buscar" in (await s.places("", near="X"))["error"]
        assert "no ambos" in (await s.places("cafe", bbox="1,1,2,2", radius_m=100))["error"]
        assert "radio" in (await s.places("cafe", near="X", radius_m=999_999))["error"]
        assert "No encontré" in (await s.places("cafe", near="Ningúnlugar"))["error"]
        assert "Fuente desconocida" in (await s.places("cafe", near="X", provider="maps"))["error"]


# ---------------------------------------------------------------- Google Places API

GOOGLE_PAGE = {"places": [{
    "id": "abc", "displayName": {"text": "Café Google"}, "formattedAddress": "Madero 1, Ags.",
    "location": {"latitude": 21.881, "longitude": -102.29}, "types": ["cafe"],
    "primaryTypeDisplayName": {"text": "Cafetería"}, "nationalPhoneNumber": "449 000 0000",
    "websiteUri": "https://cafegoogle.mx/", "rating": 4.6, "userRatingCount": 120,
    "regularOpeningHours": {"weekdayDescriptions": ["lunes: 8-20", "martes: 8-20"]},
    "googleMapsUri": "https://maps.google.com/?cid=1", "businessStatus": "OPERATIONAL"}]}


@respx.mock
async def test_places_google_paginates_and_maps_fields(monkeypatch):
    monkeypatch.setenv("GOOGLE_PLACES_API_KEY", "clave")
    route = respx.post(scraper.GOOGLE_PLACES_ENDPOINT).mock(side_effect=[
        httpx.Response(200, json={**GOOGLE_PAGE, "nextPageToken": "t2"}),
        httpx.Response(200, json=GOOGLE_PAGE),
    ])
    async with Scraper(cache_ttl=0, lang="es-MX") as s:
        res = await s.places("cafeterías", near="Aguascalientes", limit=2, tags=["amenity=cafe"])
    assert res["success"] and res["provider"] == "google" and res["results_total"] == 2
    p = res["places"][0]
    assert (p["name"], p["category"], p["rating"], p["reviews"], p["status"]) == (
        "Café Google", "Cafetería", 4.6, 120, "OPERATIONAL")
    assert p["opening_hours"] == "lunes: 8-20; martes: 8-20" and p["id"] == "google:abc"
    assert "--tag solo aplica" in res["warning"] and "attribution" not in res
    first = json.loads(route.calls[0].request.content)
    second = json.loads(route.calls[1].request.content)
    assert first["textQuery"] == "cafeterías, Aguascalientes" and first["languageCode"] == "es"
    assert first["regionCode"] == "mx" and second["pageToken"] == "t2"
    hdrs = route.calls[0].request.headers
    assert hdrs["x-goog-api-key"] == "clave" and "places.websiteUri" in hdrs["x-goog-fieldmask"]


@respx.mock
async def test_places_google_radius_uses_location_bias(monkeypatch):
    monkeypatch.setenv("GOOGLE_PLACES_API_KEY", "clave")
    respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=GEO)
    route = respx.post(scraper.GOOGLE_PLACES_ENDPOINT).respond(200, json=GOOGLE_PAGE)
    async with Scraper(cache_ttl=0) as s:
        res = await s.places("café", near="Aguascalientes", radius_m=1500)
    body = json.loads(route.calls.last.request.content)
    assert body["locationBias"]["circle"]["radius"] == 1500.0
    assert res["places"][0]["distance_m"] > 0


@respx.mock
async def test_places_google_errors(monkeypatch):
    async with Scraper(cache_ttl=0) as s:
        assert "GOOGLE_PLACES_API_KEY" in (await s.places("cafe", provider="google"))["error"]
        monkeypatch.setenv("GOOGLE_PLACES_API_KEY", "mala")
        respx.post(scraper.GOOGLE_PLACES_ENDPOINT).respond(403, json={})
        assert "rechazó la clave" in (await s.places("cafe"))["error"]
        assert "hace falta texto" in (await s.places("", tags=["amenity=cafe"]))["error"]


# ---------------------------------------------------------------- correos

@respx.mock
async def test_places_emails_from_contact_page_respecting_robots():
    respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=GEO)
    respx.post(OVERPASS).respond(200, json=ELEMENTS, headers=JSON)
    respx.get("https://cafelejano.mx/robots.txt").respond(200, text="User-agent: *\nDisallow: /privado\n")
    respx.get("https://cafelejano.mx/").respond(200, headers=HTML, text=(
        '<html><body><a href="/privado/contacto">Contacto privado</a>'
        '<a href="/contacto">Contacto</a></body></html>'))
    respx.get("https://cafelejano.mx/contacto").respond(
        200, headers=HTML, text="<html><body><p>Escríbenos a reservas@cafelejano.mx</p></body></html>")
    priv = respx.get("https://cafelejano.mx/privado/contacto").respond(200, headers=HTML, text="x@y.mx")
    async with Scraper(cache_ttl=0) as s:
        res = await s.places("cafe", near="Aguascalientes", emails=True)
    by = {p["name"]: p for p in res["places"]}
    assert by["Café Lejano"]["emails"] == ["reservas@cafelejano.mx"]
    assert by["Café Lejano"]["email_pages_checked"] == 2
    assert by["Café Cercano"]["emails"] == ["hola@cercano.mx"]   # ya venía de OSM: no se visita
    assert res["emails_found"] == 2 and priv.call_count == 0


@respx.mock
async def test_places_emails_never_visit_private_addresses(fake_dns):
    fake_dns["cafelejano.mx"] = ["192.168.1.10"]
    respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=GEO)
    respx.post(OVERPASS).respond(200, json=ELEMENTS, headers=JSON)
    home = respx.get("https://cafelejano.mx/").respond(200, headers=HTML, text="a@b.mx")
    async with Scraper(cache_ttl=0) as s:
        res = await s.places("cafe", near="Aguascalientes", emails=True)
    lejano = next(p for p in res["places"] if p["name"] == "Café Lejano")
    assert lejano["emails"] == [] and home.call_count == 0 and res["success"]


# ---------------------------------------------------------------- CLI

def test_cli_places_args():
    a = cli.build_parser().parse_args(["places", "cafeterías", "del", "centro", "--near", "Ags",
                                       "--radius", "1.5km", "--tag", "amenity=cafe", "--out", "x.csv"])
    assert a.query == ["cafeterías", "del", "centro"] and a.radius == 1500 and a.tag == ["amenity=cafe"]
    assert cli.build_parser().parse_args(["places", "x", "--radius", "800"]).radius == 800
    for bad in (["--radius", "99km"], ["--radius", "lejos"], ["--bbox", "1,2"], ["--tag", 'a"b'],
                ["--out", "x.xlsx"], ["--limit", "500"]):
        with pytest.raises(cli.ArgumentError):
            cli.build_parser().parse_args(["places", "x", *bad])


@respx.mock
def test_cli_places_writes_csv(tmp_path, capsys):
    respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=GEO)
    respx.post(OVERPASS).respond(200, json=ELEMENTS, headers=JSON)
    out = tmp_path / "cafes.csv"
    code = cli.main(["places", "cafe", "--near", "Ags", "--no-cache", "--out", str(out)])
    res = json.loads(capsys.readouterr().out)
    assert code == 0 and res["saved_to"] == str(out.resolve())
    assert list(res)[-1] == "places"
    assert len(list(csv.DictReader(open(out, encoding="utf-8-sig")))) == 3
