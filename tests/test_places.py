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
from webscraper import places_search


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
    # "relevant" y "change" solo aparecen si algún lugar los trae
    assert list(rows[0]) == [c for c in scraper.PLACES_CSV_COLUMNS if c not in ("relevant", "change")]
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
        assert not s.cache.get("places:" + json.dumps(["osm", True, ["", ""], "cafe", "Aguascalientes", 20, None, None,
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
    assert "emails" not in lejano and home.call_count == 0 and res["success"]
    assert lejano["website_status"] == "sin revisar (dirección interna)"


# ---------------------------------------------------------------- CLI

def test_cli_places_args():
    a = cli.build_parser().parse_args(["places", "cafeterías", "del", "centro", "--near", "Ags",
                                       "--radius", "1.5km", "--tag", "amenity=cafe", "--out", "x.csv",
                                       "--out", "mapa.html", "--resume"])
    assert a.out == ["x.csv", "mapa.html"] and a.resume
    assert a.query == ["cafeterías", "del", "centro"] and a.radius == 1500 and a.tag == ["amenity=cafe"]
    assert cli.build_parser().parse_args(["places", "x", "--radius", "800"]).radius == 800
    for bad in (["--radius", "99km"], ["--radius", "lejos"], ["--bbox", "1,2"], ["--tag", 'a"b'],
                ["--out", "x.txt"], ["--compare", "x.xlsx"], ["--limit", "20000"]):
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


# ---------------------------------------------------------------- DENUE (INEGI)

DENUE_ROWS = [
    {"CLEE": "1", "Id": "111", "Nombre": "RAMIREZ & RAMIREZ ABOGADOS", "Razon_social": "",
     "Clase_actividad": "Bufetes jurídicos", "Estrato": "0 a 5 personas", "Tipo_vialidad": "CALLE",
     "Calle": "CRISTOBAL COLON", "Num_Exterior": "116", "Num_Interior": "", "Colonia": "CENTRO",
     "CP": "20000", "Ubicacion": "AGUASCALIENTES, Aguascalientes, AGUASCALIENTES",
     "Telefono": "4499155427", "Correo_e": "CONTACTO@RYR.MX", "Sitio_internet": "WWW.RYR.MX",
     "Tipo": "Fijo", "Longitud": "-102.2965", "Latitud": "21.8812"},
    {"CLEE": "2", "Id": "222", "Nombre": "DESPACHO LEJANO", "Clase_actividad": "Bufetes jurídicos",
     "Calle": "MADERO", "Num_Exterior": "5", "Num_Interior": "B", "Colonia": "", "CP": "",
     "Ubicacion": "", "Telefono": "", "Correo_e": "", "Sitio_internet": "", "Estrato": "",
     "Longitud": "-102.28", "Latitud": "21.89"},
]
DENUE_URL = scraper.DENUE_ENDPOINT


def test_denue_conditions_and_parse():
    assert scraper.denue_conditions("abogados") == ["abogados", "bufetes"]
    assert scraper.denue_conditions("Bufetes jurídicos") == ["Bufetes,jurídicos"]
    assert scraper.denue_conditions("ferreterías") == ["ferreterías"]
    assert scraper.denue_conditions("") == []
    places = scraper.parse_denue(DENUE_ROWS, center=(21.88, -102.2967))
    p = places[0]
    assert p["name"] == "RAMIREZ & RAMIREZ ABOGADOS" and p["category"] == "Bufetes jurídicos"
    assert p["address"] == ("Calle Cristobal Colon 116, Col. Centro, C.P. 20000, "
                            "Aguascalientes, Aguascalientes, Aguascalientes")
    assert p["phone"] == "4499155427" and p["emails"] == ["contacto@ryr.mx"]
    assert p["website"] == "https://www.ryr.mx/" and p["id"] == "denue:111" and p["staff"] == "0 a 5 personas"
    assert places[1]["address"] == "Madero 5 int. B" and "phone" not in places[1]
    assert scraper.parse_denue({"error": "x"}) == [] and scraper.parse_denue([{"Latitud": "x"}]) == []


def test_places_provider_denue_order():
    assert scraper.places_provider(env={"INEGI_DENUE_TOKEN": "t"}) == "denue"
    assert scraper.places_provider(env={"INEGI_DENUE_TOKEN": "t", "GOOGLE_PLACES_API_KEY": "k"}) == "google"
    assert scraper.places_provider("denue", env={}) == "denue"
    assert scraper.in_mexico(21.88, -102.29) and not scraper.in_mexico(40.4, -3.7)


@respx.mock
async def test_places_denue_merges_alias_search(monkeypatch):
    monkeypatch.setenv("INEGI_DENUE_TOKEN", "mi-token")
    respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=GEO)
    church = {**DENUE_ROWS[1], "Id": "333", "Nombre": "NOTARIA PARROQUIAL",
              "Clase_actividad": "Asociaciones y organizaciones religiosas"}
    route = respx.get(url__startswith=DENUE_URL).mock(side_effect=[
        httpx.Response(200, json=DENUE_ROWS[:1]), httpx.Response(200, json=DENUE_ROWS),
        httpx.Response(200, json=[church]), httpx.Response(200, text="No hay resultados.")])
    async with Scraper(cache_ttl=0) as s:
        res = await s.places("abogados", near="Aguascalientes", radius_m=2000, emails=True)
    assert res["success"] and res["provider"] == "denue" and res["results_total"] == 2
    assert "INEGI" in res["attribution"] and "bufetes" in res["warning"] and res["topic"] == "abogados"
    assert res["filtered_out"] == 1 and "religiosas" in res["warning"]   # la notaría parroquial no es del giro
    urls = [str(c.request.url) for c in route.calls]
    assert urls[0] == f"{DENUE_URL}/abogados/21.880000,-102.290000/2000/mi-token"
    assert urls[1].startswith(f"{DENUE_URL}/bufetes/")
    assert urls[2].startswith(f"{DENUE_URL}/notarias/") and urls[3].startswith(f"{DENUE_URL}/tramites,legales/")
    assert res["places"][0]["emails"] == ["contacto@ryr.mx"]   # ya traía correo: no se visita la web


@respx.mock
async def test_places_denue_errors_and_fallbacks(monkeypatch):
    async with Scraper(cache_ttl=0) as s:
        assert "INEGI_DENUE_TOKEN" in (await s.places("abogados", near="Ags", provider="denue"))["error"]
        monkeypatch.setenv("INEGI_DENUE_TOKEN", "malo")
        respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=GEO)
        respx.get(url__startswith=DENUE_URL).respond(
            200, text="No Autorizado, utilice una clave valida. ", headers={"content-type": "text/plain"})
        assert "rechazó el token" in (await s.places("abogados", near="Ags"))["error"]
        # una zona que necesitaría demasiadas búsquedas de 5 km
        assert "demasiado grande" in (await s.places("abogados", near="Ags", radius_m=50_000))["error"]


@respx.mock
async def test_places_denue_outside_mexico_uses_osm(monkeypatch):
    monkeypatch.setenv("INEGI_DENUE_TOKEN", "t")
    respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=[{"lat": "40.41", "lon": "-3.70"}])
    denue = respx.get(url__startswith=DENUE_URL).respond(200, json=[])
    respx.post(OVERPASS).respond(200, json=ELEMENTS, headers=JSON)
    async with Scraper(cache_ttl=3600) as s:
        res = await s.places("cafe", near="Madrid")
        again = await s.places("cafe", near="Madrid")
        forced = await s.places("cafe", near="Madrid", provider="denue")
    assert res["success"] and res["provider"] == "osm" and "fuera de México" in res["warning"]
    assert "OpenStreetMap" in res["attribution"] and denue.call_count == 0
    assert again["cached"] and again["provider"] == "osm"
    assert "solo tiene negocios de México" in forced["error"]


@respx.mock
async def test_places_denue_accepts_double_encoded_json(monkeypatch):
    """La API real responde con el arreglo JSON dentro de una cadena JSON."""
    monkeypatch.setenv("INEGI_DENUE_TOKEN", "t")
    respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=GEO)
    respx.get(url__startswith=DENUE_URL).respond(200, text=json.dumps(json.dumps(DENUE_ROWS)),
                                                 headers={"content-type": "application/json"})
    async with Scraper(cache_ttl=0) as s:
        res = await s.places("bufetes", near="Aguascalientes")
    assert res["success"] and res["results_total"] == 2


@respx.mock
async def test_places_denue_no_results_text_is_empty_not_error(monkeypatch):
    """Sin coincidencias, la API responde el texto «No hay resultados.»: no es un error y se sigue
    con la siguiente condición."""
    monkeypatch.setenv("INEGI_DENUE_TOKEN", "t")
    respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=GEO)
    respx.get(url__startswith=DENUE_URL).mock(side_effect=[
        httpx.Response(200, text="No hay resultados.", headers={"content-type": "text/plain"}),
        httpx.Response(200, json=DENUE_ROWS)])
    async with Scraper(cache_ttl=0) as s:
        res = await s.places("abogados", near="Aguascalientes", synonyms=False)
    assert res["success"] and res["results_total"] == 2


def test_denue_tiles_cover_the_box():
    box = scraper.circle_box(21.88, -102.29, 8000)
    assert scraper.haversine_m(21.88, -102.29, box[2], -102.29) == pytest.approx(8000, rel=0.01)
    pts = scraper.denue_tiles(box)
    assert len(pts) == 9                         # 16 km de lado -> 3 x 3 zonas de <= 7 km
    s, w, n, e = box
    hs, hw = (n - s) / 3, (e - w) / 3
    for lat, lon in pts:                         # el círculo de 5 km de cada zona llega a sus esquinas
        assert scraper.haversine_m(lat, lon, lat + hs / 2, lon + hw / 2) < scraper.MAX_DENUE_RADIUS
    assert scraper.denue_tiles((21.87, -102.30, 21.89, -102.28)) == [(pytest.approx(21.88), pytest.approx(-102.29))]


@respx.mock
async def test_places_denue_splits_large_radius(monkeypatch):
    monkeypatch.setenv("INEGI_DENUE_TOKEN", "t")
    respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=GEO)
    far = dict(DENUE_ROWS[1], Id="333", Nombre="MUY LEJOS", Latitud="21.99", Longitud="-102.29")   # ~12 km
    route = respx.get(url__startswith=DENUE_URL).respond(200, json=[*DENUE_ROWS, far])
    async with Scraper(cache_ttl=0) as s:
        res = await s.places("abogados", near="Aguascalientes", radius_m=8000, limit=5000)
    assert res["success"] and res["provider"] == "denue" and res["tiles"] == 9
    assert route.call_count == 36                # 9 zonas x ("abogados", "bufetes", "notarias", "tramites,legales")
    assert [p["name"] for p in res["places"]] == ["RAMIREZ & RAMIREZ ABOGADOS", "DESPACHO LEJANO"]
    assert "9 partes" in res["warning"]
    radii = {str(c.request.url).split("/")[-2] for c in route.calls}
    assert radii == {"5000"}


@respx.mock
async def test_places_area_uses_city_box(monkeypatch):
    monkeypatch.setenv("INEGI_DENUE_TOKEN", "t")
    geo = [dict(GEO[0], boundingbox=["21.80", "21.96", "-102.36", "-102.22"])]
    respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=geo)
    route = respx.get(url__startswith=DENUE_URL).respond(200, json=DENUE_ROWS)
    async with Scraper(cache_ttl=0) as s:
        res = await s.places("bufetes", area="Aguascalientes, México", limit=5000)
        mixed = await s.places("bufetes", area="Aguascalientes", near="Ags")
    assert res["success"] and res["area"] == "Aguascalientes, México"
    assert res["bbox"] == [21.80, -102.36, 21.96, -102.22]
    assert res["tiles"] * 3 == route.call_count     # "bufetes", "notarias", "tramites,legales" por zona
    assert res["results_total"] == 2
    assert "--area" in mixed["error"]
    a = cli.build_parser().parse_args(["places", "bufetes", "--area", "Ags", "--limit", "5000"])
    assert a.area == "Ags" and a.limit == 5000


# ---------------------------------------------------------------- Google Maps y todas las fuentes

GM_HREF = ("https://www.google.com/maps/place/GLOBAL/data=!4m7!3m6!1s0x8429ef036b397657:0x248e0cd42517353a"
           "!8m2!3d21.8826194!4d-102.2808855!16s%2Fg%2F11qss62ncs!19sChIJV3Y5awPvKYQROjUXJdQMjiQ?authuser=0&hl=es")


def test_parse_gmaps_card():
    text = ("GLOBAL CONSULTORES (ABOGADOS)\nGLOBAL CONSULTORES (ABOGADOS)\n5,0(1.168)\n"
            "Abogado · Av. Alameda 231-Interior 301\nCerrado · Abre a las 9 a.m. del lun · 449 413 6546\n\n"
            "Sitio web\n\nCómo llegar\n\"Muy amables\"")
    p = scraper.parse_gmaps_card("GLOBAL CONSULTORES (ABOGADOS)", text, GM_HREF,
                                 "https://www.instagram.com/d.gabogados/", center=(21.88, -102.29))
    assert p["name"] == "GLOBAL CONSULTORES (ABOGADOS)" and p["rating"] == 5.0 and p["reviews"] == 1168
    assert p["category"] == "Abogado" and p["address"] == "Av. Alameda 231-Interior 301"
    assert p["phone"] == "449 413 6546" and p["website"] == "https://www.instagram.com/d.gabogados/"
    assert p["id"] == "gmaps:ChIJV3Y5awPvKYQROjUXJdQMjiQ" and "?" not in p["maps_url"]
    assert (p["lat"], p["lon"]) == (21.8826194, -102.2808855) and 0 < p["distance_m"] < 2000
    q = scraper.parse_gmaps_card("X", "X\nNo hay reseñas\nAbogado\nCerrado permanentemente", GM_HREF)
    assert q["category"] == "Abogado" and q["status"] == "CLOSED_PERMANENTLY" and "rating" not in q
    assert scraper.parse_gmaps_card("X", "", "https://www.google.com/maps/place/x") is None
    assert scraper.gmaps_zoom(2000, 21.88) > scraper.gmaps_zoom(30000, 21.88)


def test_merge_places_dedupes_across_sources():
    gm = [{"name": "Ramírez & Ramírez Abogados", "lat": 21.8812, "lon": -102.2965, "phone": "449 915 5427",
           "rating": 4.8, "id": "gmaps:a"},
          {"name": "Despacho Jurídico", "lat": 21.8900, "lon": -102.2800, "id": "gmaps:b"}]
    de = [{"name": "RAMIREZ & RAMIREZ ABOGADOS", "lat": 21.8813, "lon": -102.2966, "legal_name": "RYR SC",
           "emails": ["a@ryr.mx"], "id": "denue:1"},
          {"name": "DESPACHO JURIDICO", "lat": 21.8700, "lon": -102.3000, "id": "denue:2"},   # genérico y lejos
          {"name": "OTRO NOMBRE", "lat": 21.8901, "lon": -102.2801, "phone": "+52 449 000 1111", "id": "denue:3"}]
    osm = [{"name": "Lic. Pérez", "lat": 21.8901, "lon": -102.2801, "phone": "4490001111", "id": "osm:9"}]
    out = scraper.merge_places([("gmaps", gm), ("denue", de), ("osm", osm)], center=(21.88, -102.29))
    rr = next(p for p in out if p["name"] == "Ramírez & Ramírez Abogados")
    assert rr["sources"] == ["gmaps", "denue"] and rr["legal_name"] == "RYR SC" and rr["emails"] == ["a@ryr.mx"]
    assert rr["phone"] == "449 915 5427" and rr["ids"] == ["gmaps:a", "denue:1"]
    other = next(p for p in out if p["ids"] == ["denue:3", "osm:9"])        # mismo teléfono y a metros
    assert other["sources"] == ["denue", "osm"]
    assert len(out) == 4 and out == sorted(out, key=lambda p: p["distance_m"])
    assert not scraper.same_place({"name": "Despacho Jurídico", "lat": 21.88, "lon": -102.29},
                                  {"name": "Despacho Jurídico", "lat": 21.881, "lon": -102.29})   # ~110 m


async def test_places_gmaps_needs_text_and_place():
    async with Scraper(cache_ttl=0) as s:
        assert "texto de búsqueda" in (await s.places("", tags=["amenity=cafe"], near="Ags", provider="gmaps"))["error"]
        assert "dónde buscar" in (await s.places("abogados", provider="todas"))["error"]
    a = cli.build_parser().parse_args(["places", "abogados", "--near", "Ags", "--provider", "todas",
                                       "--details", "--max-time", "300"])
    assert a.provider == "todas" and a.details and a.max_time == 300


# ---------------------------------------------------------------- giros, estados y relevancia

def test_place_topic_and_synonyms():
    assert scraper.place_topic("Despachos jurídicos")["name"] == "abogados"
    assert scraper.place_topic("notarías")["name"] == "notarías"
    assert scraper.place_topic("tiendas de ropa")["name"] == "tiendas de ropa"     # la frase gana a "tienda"
    assert scraper.place_topic("tiendas")["name"] == "tiendas de abarrotes"
    assert scraper.place_topic("bienes raíces")["name"] == "inmobiliarias"
    assert scraper.place_topic("oxxo") is None and scraper.place_topic("") is None
    t = scraper.place_topic("abogados")
    assert scraper.topic_queries("abogados", t) == ["abogados", "despacho jurídico", "notaría"]
    assert scraper.topic_queries("farmacias", scraper.place_topic("farmacias")) == ["farmacias"]
    assert scraper.topic_queries("oxxo", None) == ["oxxo"]
    for topic in scraper.PLACE_TOPICS:          # claves SCIAN con longitud de sector, subsector, rama o clase
        assert topic["scian"] and all(len(c) in (2, 3, 4, 6) and c.isdigit() for c in topic["scian"])


def test_mx_state():
    assert scraper.mx_state("aguascalientes, México") == ("01", "Aguascalientes")
    assert scraper.mx_state("CDMX") == ("09", "Ciudad de México")
    assert scraper.mx_state("Estado de México")[0] == "15"
    assert scraper.mx_state("Nuevo Leon") == ("19", "Nuevo León")
    assert scraper.mx_state("Veracruz")[0] == "30" and scraper.mx_state("32")[1] == "Zacatecas"
    assert scraper.mx_state("Texas") is None and scraper.mx_state("") is None


SQUARE = {"type": "Polygon", "coordinates": [[[-103, 21], [-102, 21], [-102, 22], [-103, 22], [-103, 21]],
                                              [[-102.6, 21.4], [-102.4, 21.4], [-102.4, 21.6], [-102.6, 21.6],
                                               [-102.6, 21.4]]]}


def test_polygon_helpers():
    assert scraper.in_polygon(21.8, -102.8, SQUARE)
    assert not scraper.in_polygon(21.5, -102.5, SQUARE)          # en el hueco
    assert not scraper.in_polygon(22.5, -102.5, SQUARE)
    multi = {"type": "MultiPolygon", "coordinates": [SQUARE["coordinates"]]}
    assert scraper.in_polygon(21.8, -102.8, multi)
    assert scraper.box_touches_polygon((21.9, -102.9, 23, -101), SQUARE)       # esquina dentro
    assert scraper.box_touches_polygon((20, -104, 23, -101), SQUARE)           # lo contiene entero
    assert not scraper.box_touches_polygon((23, -104, 24, -103.5), SQUARE)
    assert scraper.box_touches_polygon((23, -104, 24, -103.5), None)


def test_place_relevant():
    t = scraper.place_topic("abogados")
    assert scraper.place_relevant({"scian": "541120", "category": "Notarías públicas"}, t)
    assert not scraper.place_relevant({"scian": "813210", "name": "NOTARIA PARROQUIAL"}, t)
    # del DENUE sin clave (búsqueda por zonas): manda la clase de actividad, no el nombre
    assert not scraper.place_relevant({"name": "BUFETE EXPRESS CHINO", "category": "Restaurantes"}, t, "denue")
    assert scraper.place_relevant({"name": "X", "category": "Bufetes jurídicos"}, t, "denue")
    assert scraper.place_relevant({"name": "Lic. Pérez", "category": "Abogado"}, t, "gmaps")
    assert scraper.place_relevant({"name": "Pérez & Asociados Abogados", "category": "Oficinas de empresa"}, t, "gmaps")
    assert not scraper.place_relevant({"name": "Fiscalía General", "category": "Fiscalía pública"}, t, "gmaps")
    assert scraper.place_relevant({"name": "Sin datos", "category": None}, t, "osm")   # OSM ya buscó por categoría
    assert scraper.place_relevant({"name": "Pérez", "category": "Abogado", "sources": ["gmaps", "osm"]}, t)


STATE_GEO = [{"lat": "21.9", "lon": "-102.5", "display_name": "Aguascalientes, México",
              "boundingbox": ["21", "22", "-103", "-102"], "geojson": SQUARE}]


@respx.mock
async def test_places_denue_whole_state_pages(monkeypatch):
    monkeypatch.setenv("INEGI_DENUE_TOKEN", "t")
    monkeypatch.setattr(places_search, "DENUE_PAGE", 2)
    geo = respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=STATE_GEO)
    rows = [{**DENUE_ROWS[0], "Id": str(i), "CLASE_ACTIVIDAD_ID": "541110"} for i in range(3)]
    area = respx.get(url__startswith=scraper.DENUE_BASE + "/BuscarAreaAct/").mock(side_effect=[
        httpx.Response(200, json=rows[:2]), httpx.Response(200, json=json.dumps(rows[2:]))])
    async with Scraper(cache_ttl=0) as s:
        res = await s.places("abogados", estado="Aguascalientes", provider="denue", limit=100)
        bad = await s.places("abogados", estado="Texas", provider="denue")
        mixed = await s.places("abogados", estado="Aguascalientes", near="Ags")
    assert res["success"] and res["estado"] == "Aguascalientes" and res["results_total"] == 3
    assert "todo Aguascalientes" in res["warning"] and res["places"][0]["scian"] == "541110"
    urls = [str(c.request.url) for c in area.calls]
    assert urls == [f"{scraper.DENUE_BASE}/BuscarAreaAct/01/0/0/0/0/0/0/5411/0/0/1/2/0/t",
                    f"{scraper.DENUE_BASE}/BuscarAreaAct/01/0/0/0/0/0/0/5411/0/0/3/4/0/t"]
    q = parse_qs(geo.calls[0].request.url.query.decode())
    assert q["featureType"] == ["state"] and q["polygon_geojson"] == ["1"]
    assert "No reconozco el estado" in bad["error"] and "--estado ya define" in mixed["error"]


@respx.mock
async def test_places_denue_state_by_word_when_topic_unknown(monkeypatch):
    monkeypatch.setenv("INEGI_DENUE_TOKEN", "t")
    respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=STATE_GEO)
    ent = respx.get(url__startswith=scraper.DENUE_BASE + "/BuscarEntidad/").respond(200, json=DENUE_ROWS)
    async with Scraper(cache_ttl=0) as s:
        res = await s.places("oxxo", estado="ags", provider="denue")
    assert res["success"] and res["results_total"] == 2 and "topic" not in res
    assert str(ent.calls[0].request.url).startswith(f"{scraper.DENUE_BASE}/BuscarEntidad/oxxo/01/1/5000/")


@respx.mock
async def test_places_relevance_filter_keep_all_and_state_polygon(monkeypatch):
    """OSM no se filtra por relevancia, pero sí por el contorno del estado."""
    respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=STATE_GEO)
    elements = {"elements": [
        {"type": "node", "id": 1, "lat": 21.8, "lon": -102.8, "tags": {"office": "lawyer", "name": "Dentro"}},
        {"type": "node", "id": 2, "lat": 21.5, "lon": -102.5, "tags": {"office": "lawyer", "name": "En el hueco"}}]}
    respx.post(OVERPASS).respond(200, json=elements, headers=JSON)
    async with Scraper(cache_ttl=0) as s:
        res = await s.places("abogados", estado="Aguascalientes", provider="osm")
    assert res["success"] and [p["name"] for p in res["places"]] == ["Dentro"]
    assert "relevant" not in res["places"][0]


def test_cli_places_state_flags():
    args = cli.build_parser().parse_args(
        ["places", "abogados", "--estado", "Aguascalientes", "--keep-all", "--no-synonyms"])
    assert args.estado == ["Aguascalientes"] and args.keep_all and args.no_synonyms


async def test_places_gmaps_synonyms_relevance_and_keep_all(monkeypatch):
    seen = {}

    async def fake_gmaps(self, query, near, radius_m, box, limit, details, use_cache, max_time=None,
                         queries=None, polygon=None, resume=False):
        seen.update(queries=queries, polygon=polygon, max_time=max_time)
        return {"places": [
            {"name": "Pérez Abogados", "category": "Abogado", "lat": 21.8, "lon": -102.8, "id": "gmaps:1"},
            {"name": "Fiscalía General", "category": "Fiscalía pública", "lat": 21.8, "lon": -102.7, "id": "gmaps:2"},
            {"name": "Fuera", "category": "Abogado", "lat": 22.5, "lon": -102.5, "id": "gmaps:3"}]}
    monkeypatch.setattr(Scraper, "_places_gmaps", fake_gmaps)
    respx_mock = respx.mock()
    respx_mock.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=STATE_GEO)
    with respx_mock:
        async with Scraper(cache_ttl=0) as s:
            res = await s.places("abogados", estado="Aguascalientes", provider="gmaps")
            kept = await s.places("abogados", estado="Aguascalientes", provider="gmaps", keep_all=True)
            exact = await s.places("abogados", estado="Aguascalientes", provider="gmaps", synonyms=False)
    assert [p["name"] for p in res["places"]] == ["Pérez Abogados"]          # "Fuera" quedó fuera del estado
    assert res["filtered_out"] == 1 and "Fiscalía pública" in res["warning"] and "--keep-all" in res["warning"]
    assert [(p["name"], p["relevant"]) for p in kept["places"]] == [("Pérez Abogados", True),
                                                                    ("Fiscalía General", False)]
    assert exact["success"] and seen["queries"] == ["abogados"]
    assert seen["polygon"] == SQUARE and seen["max_time"] == scraper.GMAPS_MAX_SECONDS_STATE


# ---------------------------------------------------------------- redes, datos ordenados y archivos

def test_social_and_whatsapp_links():
    html = ('<a href="https://www.facebook.com/DespachoX/">f</a>'
            '<a href="https://facebook.com/sharer/sharer.php?u=x">compartir</a>'
            '<a href="https://wa.me/524491234567?text=hola">w</a>'
            '<a href="https://api.whatsapp.com/send?phone=4497654321">w2</a>'
            '<a href="/instagram">interno</a><a href="https://instagram.com/desp.x">i</a>'
            '<a href="https://twitter.com/intent/tweet?text=x">tw</a><a href="https://x.com/despx">x</a>'
            '<a href="https://www.tiktok.com/@despx">t</a>')
    found = scraper.extract_social(html, "https://despx.mx/")
    assert found == {"facebook": "https://facebook.com/DespachoX", "whatsapp": "+524491234567",
                     "instagram": "https://instagram.com/desp.x", "x": "https://x.com/despx",
                     "tiktok": "https://tiktok.com/@despx"}
    assert scraper.whatsapp_number("https://api.whatsapp.com/send?phone=4497654321") == "+524497654321"
    assert scraper.whatsapp_number("https://wa.me/5214491234567") == "+524491234567"
    assert scraper.whatsapp_number("https://ejemplo.mx/wa.me/1") is None
    assert scraper.social_network("https://m.facebook.com/x") == "facebook" and scraper.social_network("https://a.mx") is None
    p = {}
    scraper.set_social(p, found)
    assert p["facebook"] and p["whatsapp"] == "+524491234567" and p["social"] == ["https://x.com/despx",
                                                                                   "https://tiktok.com/@despx"]
    # perfil por número de Facebook
    assert scraper.extract_social('<a href="https://m.facebook.com/profile.php?id=123&ref=x">p</a>', "https://a.mx")[
        "facebook"] == "https://facebook.com/profile.php?id=123"


def test_phone_address_and_tidy():
    assert scraper.mx_phone("449 123 4567") == "+524491234567"
    assert scraper.mx_phone("+52 1 449 123 4567") == "+524491234567"
    assert scraper.mx_phone("(449) 123-45-67, 449 000 0000") == "+524491234567"
    assert scraper.mx_phone("044 449 123 4567") == "+524491234567"
    assert scraper.mx_phone("123") is None and scraper.mx_phone(None) is None
    assert scraper.address_parts("Calle Colón 116, Col. Centro, C.P. 20000, Aguascalientes") == {
        "colonia": "Centro", "cp": "20000"}
    assert scraper.address_parts("Av. Madero 123, Fracc. Las Américas, 20230 Aguascalientes, Ags.") == {
        "colonia": "Las Américas", "cp": "20230", "municipio": "Aguascalientes"}
    p = scraper.tidy_place({"name": "a", "website": "https://www.facebook.com/abc", "lat": 21.8, "lon": -102.3,
                            "phone": "4491234567", "address": "Madero 5, 20000 Aguascalientes, Ags."})
    assert "website" not in p and p["facebook"] == "https://www.facebook.com/abc"
    assert p["phone_e164"] == "+524491234567" and p["cp"] == "20000" and p["municipio"] == "Aguascalientes"
    far = scraper.tidy_place({"name": "b", "phone": "4491234567", "lat": 40.4, "lon": -3.7})   # fuera de México
    assert "phone_e164" not in far
    p = scraper.parse_denue([{**DENUE_ROWS[0], "Ubicacion": "JESUS MARIA, Jesús María, AGUASCALIENTES"}])[0]
    assert p["colonia"] == "Centro" and p["cp"] == "20000" and p["municipio"] == "Jesús María"


def test_gmaps_card_address_in_category_slot():
    href = "https://www.google.com/maps/place/X/data=!3d21.8!4d-102.3!19sChIJabcdefghij?authuser=0"
    p = scraper.parse_gmaps_card("X", "X\nAv. Las Américas 401", href)
    assert p["address"] == "Av. Las Américas 401" and "category" not in p
    p = scraper.parse_gmaps_card("X", "X\nAbogado · Calle Madero 5", href)
    assert p["category"] == "Abogado" and p["address"] == "Calle Madero 5"


def test_checkpoints(monkeypatch):
    scraper.save_checkpoint("k1", {"found": [{"id": "a"}], "level": [], "searches": 3})
    assert scraper.load_checkpoint("k1")["searches"] == 3 and scraper.load_checkpoint("otra") is None
    path = scraper._checkpoint_path("k1")
    old = path.stat().st_mtime - scraper.CHECKPOINT_MAX_AGE - 10
    import os
    os.utime(path, (old, old))
    assert scraper.load_checkpoint("k1") is None             # caducado
    scraper.save_checkpoint("k1", {"x": 1})
    scraper.drop_checkpoint("k1")
    assert scraper.load_checkpoint("k1") is None
    scraper.drop_checkpoint("nunca-existió")


def test_compare_places_and_load_previous(tmp_path):
    prev = [{"name": "Pérez Abogados", "id": "gmaps:1", "lat": 21.8, "lon": -102.3},
            {"name": "Bufete Gómez Ruiz", "id": "denue:9", "lat": 21.81, "lon": -102.31, "phone": "4491112233"},
            {"name": "Cerrado SC", "id": "denue:5", "lat": 21.7, "lon": -102.2}]
    path = scraper.write_places_file(prev, str(tmp_path / "antes.csv"))
    loaded = scraper.load_places_file(path)
    assert loaded[0]["lat"] == 21.8 and loaded[1]["phone"] == "4491112233"
    now = [{"name": "Pérez Abogados", "id": "gmaps:1", "lat": 21.8, "lon": -102.3},
           {"name": "Gómez Ruiz Bufete", "ids": ["gmaps:7"], "lat": 21.8101, "lon": -102.3101, "phone": "449 111 2233"},
           {"name": "Nuevo Despacho Ortiz", "id": "gmaps:8", "lat": 21.9, "lon": -102.4}]
    gone = scraper.compare_places(now, loaded)
    assert [p["change"] for p in now] == ["sin cambio", "sin cambio", "nuevo"]
    assert [g["name"] for g in gone] == ["Cerrado SC"] and gone[0]["change"] == "ya no aparece"
    with pytest.raises(ValueError):
        scraper.load_places_file(str(tmp_path / "x.xlsx"))


def test_write_xlsx_and_map(tmp_path):
    import zipfile
    import xml.etree.ElementTree as ET
    evil = '</script><img src=x onerror=alert(1)>'
    places = [{"position": 1, "name": "=HYPERLINK(\"x\")", "emails": ["a@b.mx"], "lat": 21.8, "lon": -102.3,
               "phone": "+52 449 123 4567", "sources": ["gmaps", "denue"]},
              {"position": 2, "name": evil, "lat": 21.9, "lon": -102.2, "website": "javascript:alert(1)"}]
    out = scraper.write_places_file(places, str(tmp_path / "l.xlsx"))
    with zipfile.ZipFile(out) as z:
        sheet = ET.fromstring(z.read("xl/worksheets/sheet1.xml"))
        assert "xl/styles.xml" in z.namelist()
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    texts = [t.text for t in sheet.iter("{%s}t" % ns["m"])]
    assert texts[:3] == ["position", "name", "contact_score"] and '=HYPERLINK("x")' in texts and evil in texts
    assert sheet.find("m:autoFilter", ns) is not None
    nums = [v.text for v in sheet.iter("{%s}v" % ns["m"])]
    assert "21.8" in nums                                   # números como números
    out = scraper.write_places_file(places, str(tmp_path / "mapa.html"), title="abogados <b>", provider="todas")
    html = open(out, encoding="utf-8").read()
    assert "leaflet@1.9.4" in html and "integrity=" in html and "<title>abogados &lt;b&gt;</title>" in html
    assert evil not in html and "\\u003c/script\\u003e" in html     # los datos no pueden cerrar el <script>
    data = html.split('type="application/json">', 1)[1].split("</script>", 1)[0]
    assert json.loads(data)["places"][1]["name"] == evil
    # CSV: una fórmula en el nombre no se ejecuta en Excel, un teléfono sí se queda igual
    out = scraper.write_places_file(places, str(tmp_path / "l.csv"))
    rows = list(csv.DictReader(open(out, encoding="utf-8-sig")))
    assert rows[0]["name"].startswith("'=") and rows[0]["phone"] == "+52 449 123 4567"


@respx.mock
async def test_places_emails_also_collect_social_and_whatsapp():
    respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=GEO)
    respx.post(OVERPASS).respond(200, json=ELEMENTS, headers=JSON)
    respx.get("https://cafelejano.mx/robots.txt").respond(404)
    respx.get("https://cafelejano.mx/").respond(200, headers=HTML, text=(
        '<html><body><a href="mailto:hola@cafelejano.mx">correo</a>'
        '<a href="https://www.instagram.com/cafelejano/">ig</a>'
        '<a href="https://wa.me/524490000000">WhatsApp</a></body></html>'))
    async with Scraper(cache_ttl=0) as s:
        res = await s.places("cafe", near="Aguascalientes", emails=True)
    lejano = next(p for p in res["places"] if p["name"] == "Café Lejano")
    assert lejano["emails"] == ["hola@cafelejano.mx"] and lejano["instagram"] == "https://instagram.com/cafelejano"
    assert lejano["whatsapp"] == "+524490000000" and lejano["phone_e164"] == "+524490000000"
    assert res["social_found"] == 1 and res["whatsapp_found"] == 1


class _FakeContext:
    async def route(self, *a, **k):
        pass

    async def new_page(self):
        return object()

    async def close(self):
        pass


class _FakeBrowser:
    async def new_context(self, **k):
        return _FakeContext()


async def test_gmaps_resume_after_block(monkeypatch):
    """Si Google bloquea a media búsqueda, --resume sigue con las zonas pendientes sin repetir las hechas."""
    calls, block = [], {"on": True}

    async def fake_browser(self):
        return _FakeBrowser()

    async def fake_search(self, page, q, box, hl, center, deadline):
        s, w, n, e = box
        calls.append(box)
        big = n - s > 0.2                       # la zona inicial; sus cuartos miden 0.125°
        if not big and block["on"]:
            return {"blocked": "Google mostró su verificación anti-bots"}
        lat, lon = (s + n) / 2, (w + e) / 2
        pts = [{"name": f"P{s}{w}-{i}", "lat": lat + i * 1e-5, "lon": lon, "id": f"gmaps:{s},{w},{n}-{i}"}
               for i in range(100 if big else 3)]
        return {"places": pts, "full": big}

    monkeypatch.setattr(Scraper, "_get_browser", fake_browser)
    monkeypatch.setattr(Scraper, "_gmaps_search", fake_search)
    box = "21.70,-102.40,21.95,-102.15"            # ~26 km: se divide en 4
    async with Scraper(cache_ttl=0) as s:
        first = await s.places("oxxo", bbox=box, provider="gmaps", limit=5000)
        assert first["blocked"] and first["partial"] and "--resume" in first["warning"]
        assert first["results_total"] == 100 and len(calls) == 5      # 1 + 4 (las 4 bloqueadas)
        block["on"] = False
        calls.clear()
        again = await s.places("oxxo", bbox=box, provider="gmaps", limit=5000, resume=True)
    assert again["resumed"] and not again.get("partial") and len(calls) == 4   # solo las 4 pendientes
    assert again["searches"] == 9, again
    assert again["results_total"] == 112, again.get("warning")
    async with Scraper(cache_ttl=0) as s:                         # terminado: ya no hay punto de control
        calls.clear()
        block["on"] = False
        await s.places("oxxo", bbox=box, provider="gmaps", limit=5000, resume=True)
    assert len(calls) == 1 + 4


@respx.mock
def test_cli_places_compare_and_multiple_outputs(tmp_path, capsys):
    respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=GEO)
    respx.post(OVERPASS).respond(200, json=ELEMENTS, headers=JSON)
    prev = tmp_path / "antes.csv"
    scraper.write_places_file([{"name": "Café Lejano", "id": "osm:node/1", "lat": 21.881, "lon": -102.29},
                               {"name": "Café Desaparecido", "id": "osm:node/99", "lat": 21.7, "lon": -102.1}], str(prev))
    xlsx, mapa = tmp_path / "hoy.xlsx", tmp_path / "hoy.html"
    code = cli.main(["places", "cafe", "--near", "Ags", "--no-cache", "--compare", str(prev),
                     "--out", str(xlsx), "--out", str(mapa)])
    res = json.loads(capsys.readouterr().out)
    assert code == 0 and res["saved_to"] == [str(xlsx.resolve()), str(mapa.resolve())]
    assert res["compare"]["gone"] == 1 and res["compare"]["new"] == res["results_total"] - 1
    assert [g["name"] for g in res["gone"]] == ["Café Desaparecido"] and list(res)[-1] == "gone"
    assert "Café Desaparecido" in mapa.read_text(encoding="utf-8")       # los que ya no aparecen van al final
    bad = cli.main(["places", "cafe", "--near", "Ags", "--compare", str(tmp_path / "no-existe.csv")])
    assert bad == 1 and "No se pudo leer" in json.loads(capsys.readouterr().out)["error"]


def test_csv_keeps_all_ids_for_compare(tmp_path):
    merged = [{"name": "Pérez Abogados", "id": "gmaps:1", "ids": ["gmaps:1", "denue:7"], "lat": 21.8, "lon": -102.3,
               "sources": ["gmaps", "denue"]}]
    loaded = scraper.load_places_file(scraper.write_places_file(merged, str(tmp_path / "a.csv")))
    assert loaded[0]["id"] == "gmaps:1" and loaded[0]["ids"] == ["gmaps:1", "denue:7"]
    now = [{"name": "PEREZ Y ASOCIADOS", "id": "denue:7", "lat": 21.9, "lon": -102.5}]    # solo el id coincide
    assert scraper.compare_places(now, loaded) == [] and now[0]["change"] == "sin cambio"


def test_social_ignores_template_and_post_links():
    h = "".join(f'<a href="{u}">x</a>' for u in (
        "https://instagram.com/explore/tags/wordcamp", "https://twitter.com/wordpress",
        "https://youtube.com/watch?v=1", "https://www.facebook.com/photo.php?fbid=1",
        "https://www.linkedin.com/feed/", "https://instagram.com/p/Cx1/"))
    assert scraper.extract_social(h, "https://a.mx") == {}
    h = ('<a href="https://youtube.com/@Canal/shorts">y</a><a href="https://instagram.com/desp.x/">i</a>'
         '<a href="https://www.linkedin.com/company/acme/about">l</a>'
         '<a href="https://www.facebook.com/pages/Facto-et-Jure/145">f</a>')
    assert scraper.extract_social(h, "https://a.mx") == {
        "youtube": "https://youtube.com/@Canal", "instagram": "https://instagram.com/desp.x",
        "linkedin": "https://linkedin.com/company/acme", "facebook": "https://facebook.com/pages/Facto-et-Jure/145"}


# ---------------------------------------------------------------- unión más fina, correos y completitud

def test_notary_number_and_address_key():
    assert scraper.notary_number("Notaría Pública No. 2 Lic. Jorge") == "notaria 2"
    assert scraper.notary_number("NOTARIA PUBLICA NUMERO 58") == "notaria 58"
    assert scraper.notary_number("NOTARIO PUBLICO NO 53") == "notaria 53"
    assert scraper.notary_number("Correduría Pública #12") == "correduria 12"
    assert scraper.notary_number("Despacho 3 hermanos") is None
    assert scraper.address_key("Av. Francisco I. Madero 522, Col. Centro") == (frozenset({"francisco", "madero"}), "522")
    assert scraper.address_key("Calle 67 105, Col. Del Trabajo")[1] == "105"
    assert scraper.address_key("Nieto 225-interior 29")[1] == "225"
    assert scraper.address_key("Avenida Alameda 231 int. 3, Col. La Estación")[1] == "231"
    assert scraper.address_key("Calle Morelos, Col. Centro") is None
    assert scraper.in_building("Nieto 225-interior 29") and not scraper.in_building("Sierra Fría 427")
    assert scraper._tok_like("enlace", "enlaces") and scraper._tok_like("conteras", "contreras")
    assert not scraper._tok_like("perez", "lopez") and not scraper._tok_like("ab", "abc")


def test_merge_by_notary_address_and_typos():
    g = [{"name": "Notaría Pública 58", "lat": 21.880, "lon": -102.290, "id": "gmaps:1",
          "address": "Prol. Gral. Ignacio Zaragoza 319"},
         {"name": "Notaría No. 3", "lat": 21.885, "lon": -102.295, "id": "gmaps:2", "address": "Héroes 102"},
         {"name": "Delgado Gutierrez Abogados", "lat": 21.870, "lon": -102.280, "id": "gmaps:3",
          "address": "Sierra Fría 427"},
         {"name": "Enlace legal servicios jurídicos", "lat": 21.860, "lon": -102.270, "id": "gmaps:4"},
         {"name": "Global Consultores", "lat": 21.850, "lon": -102.260, "id": "gmaps:5",
          "address": "Av. Alameda 231-Interior 3"},
         {"name": "Rangel Abogados", "lat": 21.840, "lon": -102.250, "id": "gmaps:6",
          "address": "Poder Legislativo 108-interior 2"}]
    d = [{"name": "NOTARIA NUMERO 58", "lat": 21.8803, "lon": -102.2903, "id": "denue:1",
          "address": "Prolongacion General Ignacio Zaragoza 319, Col. Centro"},
         {"name": "CORREDURIA PUBLICA NUMERO 3", "lat": 21.8850, "lon": -102.2951, "id": "denue:2"},
         {"name": "NOTARIA PUBLICA NUMERO 3", "lat": 21.8851, "lon": -102.2950, "id": "denue:3"},
         {"name": "ABOGADOS", "lat": 21.8701, "lon": -102.2801, "id": "denue:4", "address": "Calle Sierra Fria 427"},
         {"name": "ENLACES LEGA SERVICIOS JURIDICOS", "lat": 21.8601, "lon": -102.2701, "id": "denue:5"},
         # edificio de oficinas: dos despachos en Alameda 231, ninguno se une por la dirección
         {"name": "DESPACHO JURIDICO", "lat": 21.8500, "lon": -102.2600, "id": "denue:6",
          "address": "Avenida Alameda 231 int. 1"},
         {"name": "MUÑOZ ASESORES", "lat": 21.8500, "lon": -102.2600, "id": "denue:7", "address": "Avenida Alameda 231"},
         # un solo despacho en esa dirección, pero es un interior: con nombre genérico no basta
         {"name": "DESPACHO JURIDICO", "lat": 21.8400, "lon": -102.2500, "id": "denue:8",
          "address": "Calle Poder Legislativo 108 int. 2"}]
    m = scraper.merge_places([("gmaps", g), ("denue", d)])
    by = {q["name"]: q for q in m}
    assert by["Notaría Pública 58"]["ids"] == ["gmaps:1", "denue:1"]
    assert by["Notaría No. 3"]["ids"] == ["gmaps:2", "denue:3"]                 # no la correduría
    assert by["Delgado Gutierrez Abogados"]["ids"] == ["gmaps:3", "denue:4"]
    assert by["Enlace legal servicios jurídicos"]["ids"] == ["gmaps:4", "denue:5"]
    assert by["Global Consultores"]["ids"] == ["gmaps:5"] and by["Rangel Abogados"]["ids"] == ["gmaps:6"]
    assert len(m) == 10
    # dos notarías distintas muy juntas nunca se unen, aunque compartan teléfono
    a = {"name": "Notaría 4", "lat": 21.88, "lon": -102.29, "phone": "4491112233"}
    assert not scraper.same_place(a, {**a, "name": "Notaría 5"})


def test_email_type_and_contact_score():
    assert scraper.email_type("contacto@despacho.mx") == "genérico"
    assert scraper.email_type("Informacion.Ags@despacho.mx") == "genérico"
    assert scraper.email_type("juan.perez@gmail.com") == "personal"
    assert scraper.email_type("jperez@despacho.mx") == "empresa"
    assert scraper.contact_score({}) == 0
    assert scraper.contact_score({"phone": "1", "whatsapp": "+52", "emails": ["a@b.mx"], "website": "https://x.mx",
                                  "instagram": "https://instagram.com/x"}) == 5


@respx.mock
async def test_places_checks_email_domains(fake_mail_dns):
    fake_mail_dns.update({"cercano.mx": False})            # dominio que no existe / no recibe correo
    respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=GEO)
    respx.post(OVERPASS).respond(200, json=ELEMENTS, headers=JSON)
    async with Scraper(cache_ttl=0) as s:
        plain = await s.places("cafe", near="Aguascalientes")
        res = await s.places("cafe", near="Aguascalientes", verify_emails=True)
    assert next(p for p in plain["places"] if p["name"] == "Café Cercano")["emails"] == ["hola@cercano.mx"]
    cercano = next(p for p in res["places"] if p["name"] == "Café Cercano")
    assert "emails" not in cercano and cercano["emails_invalid"] == ["hola@cercano.mx"]
    assert res["emails_invalid"] == 1 and cercano["contact_score"] >= 0
    fake_mail_dns["cercano.mx"] = None                     # el DNS no respondió: el correo se queda
    async with Scraper(cache_ttl=0) as s:
        res = await s.places("cafe", near="Aguascalientes", verify_emails=True)
    cercano = next(p for p in res["places"] if p["name"] == "Café Cercano")
    assert cercano["emails"] == ["hola@cercano.mx"] and cercano["email_type"] == "genérico"
    assert "no respondió" in res["warning"]


async def test_mail_domain_ok_with_dnspython():
    import dns.exception
    import dns.resolver

    class R:
        def __init__(self, answers):
            self.answers = answers

        async def resolve(self, domain, rtype):
            a = self.answers.get((domain, rtype))
            if isinstance(a, type) and issubclass(a, Exception):
                raise a
            return a

    mx = [type("MX", (), {"exchange": "mx.ejemplo.mx."})()]
    null_mx = [type("MX", (), {"exchange": "."})()]
    real = scraper.REAL_MAIL_DOMAIN_OK                    # sin el parche de conftest
    assert await real(R({("a.mx", "MX"): mx}), "a.mx", dns) is True
    assert await real(R({("b.mx", "MX"): null_mx}), "b.mx", dns) is False
    assert await real(R({("c.mx", "MX"): dns.resolver.NXDOMAIN}), "c.mx", dns) is False
    assert await real(R({("d.mx", "MX"): dns.resolver.NoAnswer, ("d.mx", "A"): ["1.2.3.4"]}), "d.mx", dns) is True
    assert await real(R({("e.mx", "MX"): dns.exception.Timeout}), "e.mx", dns) is None


# ---------------------------------------------------------------- web, especialidad, municipios, vCard

def test_website_status_and_specialties():
    ws = scraper.website_status
    assert ws("https://a.mx/", "https://www.a.mx/inicio", 200, "<p>Hola</p>", None) == "ok"
    assert ws("https://a.mx/", "https://a.com.mx/", 200, "x", None) == "ok"          # mismo nombre
    assert ws("https://a.mx/", "https://otro.com/x", 200, "x", None) == "redirige a otro sitio: otro.com"
    assert ws("https://a.mx/", None, 200, "<h1>This domain is for sale!</h1>", None) == "a la venta"
    assert ws("https://a.mx/", None, 404, "", "HTTP 404") == "error 404"
    assert ws("https://a.mx/", None, None, None, "ConnectError") == "no responde"
    assert scraper._site_domain("www.despacho.com.mx") == "despacho.com.mx"
    fs = scraper.find_specialties
    assert fs("Bufete Penalista y Familiar · divorcios, amparos", "abogados") == ["penal", "familiar", "amparo"]
    assert fs("ORTODONCIA E IMPLANTES DENTALES", "dentistas") == ["ortodoncia", "implantes"]
    assert fs("Notaría 4", "abogados") == [] and fs("penal", "cafeterías") == [] and fs("", "abogados") == []
    assert fs("Despacho de procriminales", "abogados") == []        # la raíz tiene que empezar la palabra
    assert fs("Ex agente de la Fiscalía · Corporativo Jurídico", "abogados") == []
    assert fs("Asesoría fiscal y derecho corporativo", "abogados") == ["fiscal", "corporativo"]


def test_write_vcf(tmp_path):
    places = [{"name": "Pérez, Abogados; S.C.", "phone_e164": "+524491234567", "whatsapp": "+524497654321",
               "emails": ["a@b.mx"], "website": "https://perez.mx/", "address": "Madero 5, Col. Centro",
               "cp": "20000", "municipio": "Aguascalientes", "lat": 21.8, "lon": -102.3,
               "specialty": ["penal"], "category": "Abogado " * 15, "sources": ["gmaps"]},
              {"name": "Cerrado", "change": "ya no aparece"}]
    out = scraper.write_places_file(places, str(tmp_path / "c.vcf"))
    raw = open(out, "rb").read().decode("utf-8")
    assert raw.count("BEGIN:VCARD") == 1 and "Cerrado" not in raw and "\r\n" in raw
    assert "FN:Pérez\\, Abogados\\; S.C." in raw and "TEL;TYPE=WORK,VOICE:+524491234567" in raw
    assert "TEL;TYPE=CELL:+524497654321" in raw and "EMAIL;TYPE=INTERNET,WORK:a@b.mx" in raw
    assert "ADR;TYPE=WORK:;;Madero 5\\, Col. Centro;Aguascalientes;;20000;" in raw and "GEO:21.8;-102.3" in raw
    assert all(len(line.encode()) <= 75 for line in raw.split("\r\n"))      # líneas plegadas
    assert "\r\n " in raw


@respx.mock
async def test_find_emails_web_status_and_specialty():
    for host in ("ryr.mx", "venta.mx", "viejo.mx"):
        respx.get(f"https://{host}/robots.txt").respond(404)
    respx.get("https://ryr.mx/").respond(200, headers=HTML, text=(
        "<html><body><h1>Ramírez</h1><p>Especialistas en divorcio y juicios de amparo.</p>"
        '<a href="mailto:hola@ryr.mx">x</a></body></html>'))
    respx.get("https://venta.mx/").respond(200, headers=HTML, text="<html><body>This domain is for sale</body></html>")
    respx.get("https://viejo.mx/").respond(301, headers={"Location": "https://otro.com/"})
    respx.get("https://otro.com/robots.txt").respond(404)
    respx.get("https://otro.com/").respond(200, headers=HTML, text="<html><body>Otra cosa</body></html>")
    respx.get("https://caido.mx/robots.txt").mock(side_effect=httpx.ConnectError("no"))
    places = [{"name": "Ramírez", "website": "https://ryr.mx/"}, {"name": "V", "website": "https://venta.mx/"},
              {"name": "W", "website": "https://viejo.mx/"}, {"name": "C", "website": "https://caido.mx/"}]
    async with Scraper(cache_ttl=0) as s:
        await s._find_emails(places, False, "abogados")
    r, v, w, c = places
    assert r["website_status"] == "ok" and r["emails"] == ["hola@ryr.mx"] and r["specialty"] == ["familiar", "amparo"]
    assert v["website_status"] == "a la venta" and "emails" not in v
    assert w["website_status"] == "redirige a otro sitio: otro.com"
    assert c["website_status"] == "no responde"


MUN_SQUARE = {"type": "Polygon", "coordinates": [[[-102.5, 21.8], [-102.3, 21.8], [-102.3, 22.0], [-102.5, 22.0],
                                                  [-102.5, 21.8]]]}


def _nominatim(request):
    q = parse_qs(request.url.query.decode())
    if q.get("featureType") == ["state"]:
        return httpx.Response(200, json=STATE_GEO)
    if q["q"][0].startswith("Municipio de Jesús María"):
        return httpx.Response(200, json=[
            {"lat": "21.96", "lon": "-102.34", "display_name": "Jesús María, Aguascalientes, México",
             "name": "Jesús María", "category": "place", "addresstype": "town", "boundingbox": ["21", "22", "-103", "-102"]},
            {"lat": "21.9", "lon": "-102.4", "display_name": "Jesús María, Aguascalientes, México", "name": "Jesús María",
             "category": "boundary", "addresstype": "county", "boundingbox": ["21.8", "22.0", "-102.5", "-102.3"],
             "geojson": MUN_SQUARE}])
    return httpx.Response(200, json=[])


@respx.mock
async def test_places_municipio_filters_state(monkeypatch):
    monkeypatch.setenv("INEGI_DENUE_TOKEN", "t")
    respx.get(scraper.NOMINATIM_ENDPOINT).mock(side_effect=_nominatim)
    rows = [{**DENUE_ROWS[0], "Id": "1", "Nombre": "DENTRO", "CLASE_ACTIVIDAD_ID": "541110",
             "Latitud": "21.9", "Longitud": "-102.4", "Ubicacion": "JESUS MARIA, Jesús María, AGUASCALIENTES"},
            {**DENUE_ROWS[0], "Id": "2", "Nombre": "FUERA PERO DEL MUNICIPIO", "CLASE_ACTIVIDAD_ID": "541110",
             "Latitud": "21.7", "Longitud": "-102.6", "Ubicacion": "X, Jesús María, AGUASCALIENTES"},
            {**DENUE_ROWS[0], "Id": "3", "Nombre": "OTRO MUNICIPIO", "CLASE_ACTIVIDAD_ID": "541110",
             "Latitud": "21.7", "Longitud": "-102.6", "Ubicacion": "CALVILLO, Calvillo, AGUASCALIENTES"}]
    respx.get(url__startswith=scraper.DENUE_BASE + "/BuscarAreaAct/").respond(200, json=rows)
    async with Scraper(cache_ttl=0) as s:
        res = await s.places("abogados", estado="Aguascalientes", municipio=["Jesús María"], provider="denue")
        nostate = await s.places("abogados", municipio="Jesús María", provider="denue")
        nomun = await s.places("abogados", estado="Aguascalientes", municipio="Narnia", provider="denue")
    assert res["success"] and res["municipios"] == ["Jesús María"] and res["estado"] == "Aguascalientes"
    assert sorted(p["name"] for p in res["places"]) == ["DENTRO", "FUERA PERO DEL MUNICIPIO"]
    assert "necesita --estado" in nostate["error"] and "No encontré el municipio «Narnia»" in nomun["error"]


@respx.mock
async def test_places_several_states(monkeypatch):
    monkeypatch.setenv("INEGI_DENUE_TOKEN", "t")
    respx.get(scraper.NOMINATIM_ENDPOINT).respond(200, json=STATE_GEO)
    area = respx.get(url__startswith=scraper.DENUE_BASE + "/BuscarAreaAct/").mock(side_effect=[
        httpx.Response(200, json=[{**DENUE_ROWS[0], "Id": "1", "CLASE_ACTIVIDAD_ID": "541110"}]),
        httpx.Response(200, json=[{**DENUE_ROWS[0], "Id": "2", "Nombre": "ZACATECANO", "CLASE_ACTIVIDAD_ID": "541110"},
                                  {**DENUE_ROWS[0], "Id": "3", "Nombre": "OTRO", "CLASE_ACTIVIDAD_ID": "541110"}]),
        httpx.Response(200, json=[])])
    async with Scraper(cache_ttl=0) as s:
        res = await s.places("abogados", estado=["Aguascalientes", "Zacatecas"], provider="denue")
        bad = await s.places("abogados", estado=["Aguascalientes", "Zacatecas"], municipio="Calvillo", provider="denue")
        unknown = await s.places("abogados", estado=["Aguascalientes", "Texas"], provider="denue")
    assert res["success"] and res["estados"] == ["Aguascalientes", "Zacatecas"]
    assert res["by_state"] == {"Aguascalientes": 1, "Zacatecas": 2} and res["results_total"] == 3
    assert [p["position"] for p in res["places"]] == [1, 2, 3] and all("contact_score" in p for p in res["places"])
    assert [str(c.request.url).split("/BuscarAreaAct/")[1][:2] for c in area.calls] == ["01", "32", "01"]
    assert "un solo --estado" in bad["error"] and unknown["error"].startswith("Texas: No reconozco")


def test_cli_places_municipio_states_and_vcf():
    a = cli.build_parser().parse_args(["places", "abogados", "--estado", "Ags", "--estado", "Zacatecas",
                                       "--municipio", "Calvillo", "--municipio", "Jesús María", "--out", "c.vcf",
                                       "--verify-emails"])
    assert a.estado == ["Ags", "Zacatecas"] and a.municipio == ["Calvillo", "Jesús María"]
    assert a.out == ["c.vcf"] and a.verify_emails
