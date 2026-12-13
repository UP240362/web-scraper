"""Lugares y negocios: fuentes (OSM, DENUE, Google Places, Google Maps), giros, estados, zonas y unión
de fuentes.
"""

from __future__ import annotations

from collections import Counter
import hashlib
import math
import os
import re
import unicodedata
from urllib.parse import urlparse

from .util import _fold, clean_url
from .contacts import _valid_email


# --------------------------------------------------------------------------- #
# Lugares y negocios (OpenStreetMap, DENUE del INEGI o Google Places API)
# --------------------------------------------------------------------------- #
# No se raspa Google Maps: sus términos lo prohíben y robots.txt de google.com veta /search.
# Las fuentes son OpenStreetMap (Nominatim + Overpass, abiertas), la API oficial del DENUE (INEGI,
# negocios de México) y la API oficial de Google Places.

PLACES_PROVIDERS = ("auto", "osm", "denue", "google", "gmaps", "todas")
DENUE_BASE = "https://www.inegi.org.mx/app/api/denue/v1/consulta"
DENUE_ENDPOINT = DENUE_BASE + "/Buscar"
DENUE_PAGE = 5000                # filas por petición en las consultas por estado
MAX_DENUE_RADIUS = 5000         # la API del DENUE no busca más lejos
DENUE_ATTRIBUTION = ("Fuente: INEGI, Directorio Estadístico Nacional de Unidades Económicas (DENUE), "
                     "términos de libre uso de la información del INEGI")
# Palabra (sin acentos, singular) -> palabra de la clase de actividad SCIAN con que el DENUE la nombra
_DENUE_ALIASES = {
    "abogado": "bufetes", "despacho juridico": "bufetes", "lawyer": "bufetes", "juridico": "bufetes",
    "dentista": "dentales", "odontologo": "dentales", "dentist": "dentales",
    "doctor": "medicina", "medico": "medicina", "consultorio": "medicina",
    "taller": "automoviles", "mecanico": "automoviles",
    "gimnasio": "acondicionamiento", "gym": "acondicionamiento",
    "estetica": "belleza", "barberia": "peluquerias", "salon de belleza": "belleza",
    "contador": "contabilidad", "contadore": "contabilidad", "despacho contable": "contabilidad",
    "veterinaria": "veterinarios", "veterinario": "veterinarios",
    "gasolinera": "gasolina", "tienda": "abarrotes", "miscelanea": "abarrotes",
    "cafe": "cafeterias", "cafeteria": "cafeterias", "taqueria": "tacos", "pizzeria": "pizzas",
}
MAX_PLACES_OSM = 200
MAX_PLACES_GOOGLE = 60          # la API de Google da como mucho 3 páginas de 20
MAX_PLACES_DENUE = 10_000       # por zonas no pagina; por estado se pide en páginas de 5000
MAX_PLACES_GMAPS = 5000
MAX_PLACES_ALL = 10_000
GMAPS_SEARCH_URL = "https://www.google.com/maps/search/{q}/@{lat:.6f},{lon:.6f},{z}z?hl={hl}"
GMAPS_LIST_CAP = 100            # Google Maps lista como mucho ~120 por búsqueda: con 100+ se divide la zona
GMAPS_MIN_TILE_M = 1500         # no se divide por debajo de esto
GMAPS_SPLIT_MIN = 12            # se divide si la lista se llenó y al menos tantos caen dentro de la zona
GMAPS_FORCE_SPLIT_M = 15_000    # con zoom lejano Google da listas cortas: zonas mayores se dividen siempre
MAX_GMAPS_SEARCHES = 400
GMAPS_CONCURRENCY = 3           # pestañas a la vez
GMAPS_MAX_SECONDS = 1200        # tope total; al pasarlo se devuelve lo reunido
GMAPS_MAX_SECONDS_STATE = 2400  # con --estado
GMAPS_ATTRIBUTION = "Datos de Google Maps (leídos de la web pública de Google Maps)."
DENUE_TILE_M = 7000             # lado de cada zona; un círculo de 5 km cubre un cuadrado de 7 km
MAX_DENUE_TILES = 100           # ~4,900 km²: una ciudad grande con su zona conurbada
DENUE_CONCURRENCY = 4
DEFAULT_PLACES_RADIUS = 5000    # metros alrededor de --near
MAX_PLACES_RADIUS = 50_000
NOMINATIM_ENDPOINT = "https://nominatim.openstreetmap.org/search"
# Instancias públicas de Overpass (wiki de OSM); si la primera está saturada se prueba la siguiente
OVERPASS_ENDPOINTS = ("https://overpass-api.de/api/interpreter",
                      "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
                      "https://overpass.private.coffee/api/interpreter")
OVERPASS_TIMEOUT = 60           # segundos que se le dan al servidor para la consulta
GOOGLE_PLACES_ENDPOINT = "https://places.googleapis.com/v1/places:searchText"
OSM_ATTRIBUTION = "© Colaboradores de OpenStreetMap, datos bajo licencia ODbL (openstreetmap.org/copyright)"
# Las políticas de uso de Nominatim y Overpass piden un User-Agent que identifique a la aplicación
TOOL_USER_AGENT = "web-scraper/0.13 (+https://github.com/UP240362/web-scraper)"
GOOGLE_FIELDS = ("id", "displayName", "formattedAddress", "location", "types", "primaryTypeDisplayName",
                 "nationalPhoneNumber", "internationalPhoneNumber", "websiteUri", "rating",
                 "userRatingCount", "regularOpeningHours.weekdayDescriptions", "googleMapsUri",
                 "businessStatus")
PLACES_CSV_COLUMNS = ("position", "name", "contact_score", "category", "address", "colonia", "cp", "municipio",
                      "specialty", "phone", "phone_e164", "whatsapp", "website", "website_status", "emails",
                      "email_type", "emails_invalid",
                      "facebook", "instagram", "social",
                      "opening_hours", "rating", "reviews", "lat", "lon", "distance_m", "maps_url",
                      "status", "legal_name", "scian", "sources", "relevant", "change", "id")
_POI_KEYS = ("amenity", "shop", "tourism", "office", "leisure", "healthcare", "craft", "club")


def _cat(*filters: str) -> tuple[str, ...]:
    return filters


# Palabra (minúsculas, sin acentos, en singular) -> filtros de Overpass. Lo que no esté aquí se busca
# por nombre del negocio; --tag clave=valor permite cualquier etiqueta de OSM.
_OSM_CATEGORY_GROUPS: list[tuple[tuple[str, ...], tuple[str, ...]]] = [
    (("cafe", "cafeteria", "coffee", "coffee shop"), _cat('["amenity"="cafe"]')),
    (("restaurante", "restaurant", "comida", "fonda"), _cat('["amenity"="restaurant"]')),
    (("comida rapida", "fast food", "hamburguesa", "hamburgueseria"), _cat('["amenity"="fast_food"]')),
    (("taqueria", "taco"), _cat('["amenity"~"^(restaurant|fast_food)$"]["cuisine"~"taco|mexican",i]')),
    (("pizzeria", "pizza"), _cat('["amenity"~"^(restaurant|fast_food)$"]["cuisine"~"pizza",i]')),
    (("bar", "cantina", "pub"), _cat('["amenity"~"^(bar|pub)$"]')),
    (("heladeria", "nieve", "ice cream"), _cat('["amenity"="ice_cream"]')),
    (("panaderia", "pasteleria", "bakery"), _cat('["shop"~"^(bakery|pastry)$"]')),
    (("farmacia", "pharmacy", "drugstore"), _cat('["amenity"="pharmacy"]', '["shop"="chemist"]')),
    (("hospital",), _cat('["amenity"="hospital"]')),
    (("clinica", "clinic"), _cat('["amenity"="clinic"]', '["healthcare"="clinic"]')),
    (("dentista", "dentist", "odontologo"), _cat('["amenity"="dentist"]', '["healthcare"="dentist"]')),
    (("doctor", "medico", "consultorio"), _cat('["amenity"="doctors"]', '["healthcare"="doctor"]')),
    (("veterinaria", "veterinario", "veterinary", "vet"), _cat('["amenity"="veterinary"]')),
    (("banco", "bank"), _cat('["amenity"="bank"]')),
    (("cajero", "atm"), _cat('["amenity"="atm"]')),
    (("escuela", "colegio", "primaria", "secundaria", "school"), _cat('["amenity"="school"]')),
    (("universidad", "university"), _cat('["amenity"="university"]')),
    (("kinder", "guarderia", "kindergarten"), _cat('["amenity"~"^(kindergarten|childcare)$"]')),
    (("gasolinera", "gas station", "fuel"), _cat('["amenity"="fuel"]')),
    (("supermercado", "supermarket"), _cat('["shop"="supermarket"]')),
    (("tienda", "abarrote", "miscelanea", "convenience"), _cat('["shop"="convenience"]')),
    (("hotel",), _cat('["tourism"="hotel"]')),
    (("hostal", "hostel"), _cat('["tourism"="hostel"]')),
    (("motel",), _cat('["tourism"="motel"]')),
    (("gimnasio", "gym"), _cat('["leisure"="fitness_centre"]')),
    (("estacionamiento", "parking"), _cat('["amenity"="parking"]')),
    (("taller", "mecanico", "car repair"), _cat('["shop"="car_repair"]')),
    (("estetica", "peluqueria", "barberia", "salon de belleza", "hairdresser"),
     _cat('["shop"~"^(hairdresser|beauty)$"]')),
    (("ferreteria", "hardware"), _cat('["shop"~"^(hardware|doityourself)$"]')),
    (("libreria", "bookstore"), _cat('["shop"="books"]')),
    (("papeleria", "stationery"), _cat('["shop"="stationery"]')),
    (("lavanderia", "laundry"), _cat('["shop"~"^(laundry|dry_cleaning)$"]')),
    (("museo", "museum"), _cat('["tourism"="museum"]')),
    (("parque", "park"), _cat('["leisure"="park"]')),
    (("iglesia", "templo", "church"), _cat('["amenity"="place_of_worship"]')),
    (("cine", "cinema"), _cat('["amenity"="cinema"]')),
    (("biblioteca", "library"), _cat('["amenity"="library"]')),
    (("abogado", "despacho juridico", "lawyer"), _cat('["office"="lawyer"]')),
    (("notaria", "notario", "notary"), _cat('["office"="notary"]')),
    (("contador", "contadore", "despacho contable", "accountant"), _cat('["office"="accountant"]')),
    (("inmobiliaria", "real estate"), _cat('["office"="estate_agent"]')),
    (("policia", "police"), _cat('["amenity"="police"]')),
    (("correo", "post office"), _cat('["amenity"="post_office"]')),
    (("mercado", "marketplace"), _cat('["amenity"="marketplace"]')),
    (("florera", "floreria", "florist"), _cat('["shop"="florist"]')),
    (("optica", "optician"), _cat('["shop"="optician"]')),
    (("zapateria", "shoes"), _cat('["shop"="shoes"]')),
    (("ropa", "boutique", "clothes"), _cat('["shop"~"^(clothes|boutique)$"]')),
]
OSM_CATEGORIES: dict[str, tuple[str, ...]] = {
    word: filters for words, filters in _OSM_CATEGORY_GROUPS for word in words}
_OSM_TAG = re.compile(r'^([A-Za-z0-9_:.-]{1,64})(?:=([^"\\\n]{1,128}))?$')
_ACCENTS = {"a": "aáà", "e": "eéè", "i": "iíì", "o": "oóò", "u": "uúü", "n": "nñ"}


def places_provider(requested: str | None = None, env: dict | None = None) -> str:
    """Fuente de lugares: la pedida, SCRAPER_PLACES_PROVIDER o, en modo auto, Google si hay
    GOOGLE_PLACES_API_KEY, el DENUE si hay INEGI_DENUE_TOKEN y si no OpenStreetMap."""
    env = os.environ if env is None else env
    choice = (requested or env.get("SCRAPER_PLACES_PROVIDER") or "auto").strip().lower()
    if choice not in PLACES_PROVIDERS:
        raise ValueError(f"Fuente desconocida: {choice!r}. Usa una de: {', '.join(PLACES_PROVIDERS)}.")
    if choice != "auto":
        return choice
    if env.get("GOOGLE_PLACES_API_KEY", "").strip():
        return "google"
    return "denue" if env.get("INEGI_DENUE_TOKEN", "").strip() else "osm"


def denue_conditions(query: str) -> list[str]:
    """Condiciones para la búsqueda del DENUE: las palabras tal cual y, si el DENUE nombra esa
    actividad de otra forma ("abogados" -> clase "Bufetes jurídicos"), también esa palabra."""
    words = re.findall(r"[\w]+", query or "")
    if not words:
        return []
    conds = [",".join(words)]
    folded = [_singular(w) for w in re.findall(r"[a-z0-9]+", _fold(query))]
    phrase = " ".join(folded)
    alias = _DENUE_ALIASES.get(phrase) or next((_DENUE_ALIASES[w] for w in folded if w in _DENUE_ALIASES), None)
    if alias and alias not in _fold(conds[0]).split(","):
        conds.append(alias)
    return conds


def _denue_text(v) -> str:
    return " ".join(str(v or "").split())


def parse_denue(items, center: tuple[float, float] | None = None) -> list[dict]:
    """Registros del DENUE -> lugares, del más cercano al más lejano."""
    places = []
    for d in items if isinstance(items, list) else []:
        if not isinstance(d, dict):
            continue
        try:
            lat, lon = float(d.get("Latitud")), float(d.get("Longitud"))
        except (TypeError, ValueError):
            continue
        street = " ".join(x for x in (_denue_text(d.get("Tipo_vialidad")).title(),
                                      _denue_text(d.get("Calle")).title(), _denue_text(d.get("Num_Exterior"))) if x)
        if _denue_text(d.get("Num_Interior")):
            street += f" int. {_denue_text(d.get('Num_Interior'))}"
        colonia = _denue_text(d.get("Colonia")).title()
        cp = _denue_text(d.get("CP"))
        address = ", ".join(x for x in (street, f"Col. {colonia}" if colonia else "", f"C.P. {cp}" if cp else "",
                                        _denue_text(d.get("Ubicacion")).title()) if x)
        email = _valid_email(_denue_text(d.get("Correo_e")))
        site = _denue_text(d.get("Sitio_internet")).lower()
        ubic = [x.strip() for x in _denue_text(d.get("Ubicacion")).split(",") if x.strip()]
        p = {
            "name": _denue_text(d.get("Nombre")),
            "legal_name": _denue_text(d.get("Razon_social")),
            "category": _denue_text(d.get("Clase_actividad")),
            "address": address or None,
            "phone": _denue_text(d.get("Telefono")),
            "website": _web(site) if site and "." in site else None,
            "emails": [email] if email else [],
            "colonia": colonia,
            "cp": cp,
            "municipio": ubic[-2].title() if len(ubic) >= 2 else "",
            "staff": _denue_text(d.get("Estrato")),
            "scian": _denue_text(d.get("CLASE_ACTIVIDAD_ID")),
            "lat": lat, "lon": lon,
            "maps_url": f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=19/{lat}/{lon}",
            "id": f"denue:{_denue_text(d.get('Id'))}" if d.get("Id") else None,
        }
        if center:
            p["distance_m"] = haversine_m(center[0], center[1], lat, lon)
        places.append({k: v for k, v in p.items() if k == "name" or v not in (None, "")})
    places.sort(key=lambda p: p.get("distance_m", 0))
    return places


def parse_bbox(value: str) -> tuple[float, float, float, float]:
    """"minLat,minLon,maxLat,maxLon" -> (sur, oeste, norte, este)."""
    try:
        s, w, n, e = (float(x) for x in value.replace(" ", "").split(","))
    except ValueError:
        raise ValueError("--bbox debe ser minLat,minLon,maxLat,maxLon (cuatro números)") from None
    if not (-90 <= s < n <= 90 and -180 <= w < e <= 180):
        raise ValueError("--bbox fuera de rango: minLat < maxLat (entre -90 y 90) y "
                         "minLon < maxLon (entre -180 y 180)")
    return s, w, n, e


def circle_box(lat: float, lon: float, radius_m: float) -> tuple[float, float, float, float]:
    """Rectángulo (sur, oeste, norte, este) que contiene el círculo."""
    dlat = radius_m / 111_320
    dlon = radius_m / (111_320 * max(0.05, math.cos(math.radians(lat))))
    return lat - dlat, lon - dlon, lat + dlat, lon + dlon


def denue_tiles(box: tuple[float, float, float, float], side_m: float = DENUE_TILE_M) -> list[tuple[float, float]]:
    """Centros de una cuadrícula de zonas de como mucho side_m de lado que cubre el rectángulo.
    Con side_m=7000, un círculo de 5 km en cada centro cubre su zona entera."""
    s, w, n, e = box
    mid = (s + n) / 2
    rows = max(1, math.ceil(haversine_m(s, w, n, w) / side_m))
    cols = max(1, math.ceil(haversine_m(mid, w, mid, e) / side_m))
    hs, hw = (n - s) / rows, (e - w) / cols
    return [(s + hs * (i + 0.5), w + hw * (j + 0.5)) for i in range(rows) for j in range(cols)]


_GM_COORDS = re.compile(r"!3d(-?\d+(?:\.\d+)?)!4d(-?\d+(?:\.\d+)?)")
_GM_PLACE_ID = re.compile(r"!19s([A-Za-z0-9_-]{10,})")
_GM_FEATURE_ID = re.compile(r"!1s(0x[0-9a-f]+:0x[0-9a-f]+)")
_GM_RATING = re.compile(r"^(\d[.,]\d)\s*\(([\d.,\s]+)\)$")
_GM_PHONE = re.compile(r"^\+?\d[\d\s().-]{6,}\d$")
_GM_STATUS = re.compile(r"^(abierto|cerrado|abre |cierra|open|closed|opens|closes|temporarily|permanently)", re.I)
_GM_STREET = re.compile(
    r"^(av|avenida|calle|c|blvd|boulevard|bulevar|carr|carretera|calz|calzada|priv|privada|prol|"
    r"prolongaci[oó]n|paseo|andador|circuito|retorno|cda|cerrada|camino|km|perif[eé]rico|libramiento|eje)"
    r"(\.|\s)", re.I)
_GM_SKIP = {"no hay reseñas", "no reviews", "sin reseñas", "sitio web", "cómo llegar", "website", "directions", "patrocinado", "sponsored", "pedir en línea",
            "reservar", "order online", "reserve a table", "llamar", "call"}


def gmaps_zoom(width_m: float, lat: float, map_px: int = 800) -> int:
    """Zoom de Google Maps con el que ~width_m metros caben en el mapa (sin el panel lateral)."""
    mpp = max(width_m, 50) / map_px
    z = math.log2(156543.03 * math.cos(math.radians(lat)) / mpp)
    return max(3, min(18, int(z)))


def parse_gmaps_card(name: str, text: str, href: str, website: str | None = None,
                     center: tuple[float, float] | None = None) -> dict | None:
    """Una ficha de la lista de resultados de Google Maps -> lugar con las claves de siempre."""
    m = _GM_COORDS.search(href or "")
    name = " ".join((name or "").split())
    if not name or not m:
        return None
    lat, lon = float(m.group(1)), float(m.group(2))
    p: dict = {"name": name}
    cat_line = None
    for line in (x.strip() for x in (text or "").splitlines()):
        if not line or line == name or line.lower() in _GM_SKIP or line[0] in "\"“":
            continue
        r = _GM_RATING.match(line)
        if r:
            p.setdefault("rating", float(r.group(1).replace(",", ".")))
            p.setdefault("reviews", int(re.sub(r"\D", "", r.group(2)) or 0))
            continue
        segs = [s.strip() for s in line.split("·") if s.strip()]
        phones = [s for s in segs if _GM_PHONE.match(s)]
        if phones:
            p.setdefault("phone", phones[0])
        if segs and _GM_STATUS.match(segs[0]):
            low = line.lower()
            if "permanent" in low:
                p["status"] = "CLOSED_PERMANENTLY"
            elif "temporal" in low or "temporarily" in low:
                p["status"] = "CLOSED_TEMPORARILY"
            continue
        rest = [s for s in segs if s not in phones]
        if rest and cat_line is None:
            cat_line = rest
    if cat_line:
        first = cat_line[0]
        # sin categoría, Google pone la dirección en su lugar ("Av. Las Américas 401")
        if _GM_STREET.match(first) or (len(cat_line) == 1 and re.search(r"\b\d+[A-Za-z]?$|#\s*\d", first)):
            p["address"] = cat_line[-1]
        else:
            p["category"] = first
            if len(cat_line) > 1:
                p["address"] = cat_line[-1]
    web = _web(website) if website and "google." not in urlparse(website).netloc else None
    if web:
        p["website"] = web
    p.update(lat=lat, lon=lon, maps_url=href.split("?")[0])
    pid = _GM_PLACE_ID.search(href) or _GM_FEATURE_ID.search(href)
    p["id"] = "gmaps:" + (pid.group(1) if pid else hashlib.sha1(href.encode()).hexdigest()[:16])
    if center:
        p["distance_m"] = round(haversine_m(center[0], center[1], lat, lon))
    return p


_MERGE_STOP = {"de", "del", "la", "las", "los", "el", "y", "e", "en", "sa", "cv", "sc", "rl", "s", "c", "v",
               "and", "the", "of"}


_GENERIC_WORDS = {
    "abogado", "abogados", "despacho", "despachos", "juridico", "juridica", "juridicos", "bufete", "legal",
    "legales", "asesoria", "asesores", "consultores", "consultoria", "asociados", "servicios", "lic", "licenciado",
    "notaria", "tienda", "abarrotes", "miscelanea", "restaurante", "cafe", "cafeteria", "farmacia", "consultorio",
    "dental", "clinica", "taller", "estetica", "store", "shop", "law", "firm", "group", "grupo", "mx", "mexico",
    "centro", "oficina", "corporativo", "internacional", "estudio", "especializado", "especializados",
    "especialistas", "firma", "integral", "integrales", "profesionales", "soluciones", "gestoria", "defensa",
    "derecho", "familiar", "penal", "civil", "laboral", "fiscal", "mercantil", "agrario", "notarial", "sc",
    "bufetes", "abogadas", "litigio", "litigantes", "asesor", "consultor"}


def _name_tokens(name: str) -> set[str]:
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    return {w for w in re.findall(r"[a-z0-9]+", s) if len(w) > 1 and w not in _MERGE_STOP}


def _phone_key(phone: str | None) -> str:
    d = re.sub(r"\D", "", phone or "")
    return d[-10:] if len(d) >= 8 else ""


def _tok_like(x: str, y: str) -> bool:
    """Misma palabra con errores de captura o abreviada: «enlace»/«enlaces», «juridic»/«juridicos»."""
    if x == y:
        return True
    if min(len(x), len(y)) >= 4 and (x.startswith(y) or y.startswith(x)):
        return True
    if min(len(x), len(y)) < 5 or abs(len(x) - len(y)) > 1:
        return False
    if len(x) == len(y):          # una letra cambiada
        return sum(c != d for c, d in zip(x, y)) == 1
    a, b = (x, y) if len(x) < len(y) else (y, x)      # una letra de más o de menos
    return any(b[:i] + b[i + 1:] == a for i in range(len(b)))


def _common_like(ma: set[str], mb: set[str]) -> int:
    return sum(1 for x in ma if any(_tok_like(x, y) for y in mb))


_NOTARY = re.compile(r"\b(notari[ao]s?|natari[ao]|correduria)\b(?:\s+public[ao])?(?:\s+(?:no|num|numero|n))?"
                     r"\s+(\d{1,3})\b")


def notary_number(name: str | None) -> str | None:
    """«Notaría Pública No. 2», «NOTARIA NUMERO 58», «Correduría Pública #12» ->
    "notaria 2", "notaria 58", "correduria 12" (una notaría y una correduría con el mismo número son otra cosa)."""
    m = _NOTARY.search(" ".join(re.findall(r"[a-z0-9]+", _fold(name or ""))))
    if not m:
        return None
    return ("correduria" if m.group(1) == "correduria" else "notaria") + " " + str(int(m.group(2)))


_STREET_WORDS = {"calle", "c", "av", "avenida", "ave", "blvd", "boulevard", "bulevar", "prol", "prolongacion",
                 "priv", "privada", "paseo", "p", "o", "calz", "calzada", "carr", "carretera", "cerrada", "cda",
                 "andador", "circuito", "cto", "pte", "poniente", "ote", "oriente", "nte", "norte", "sur", "de",
                 "del", "la", "las", "los", "el", "y", "gral", "general", "lic", "prof", "profesor", "dr", "ing",
                 "sn", "km", "no", "num"}


def address_key(address: str | None) -> tuple[frozenset, str] | None:
    """(palabras de la calle, número exterior) de una dirección, o None si no trae número.
    «Av. Francisco I. Madero 522, Col. Centro» -> ({"francisco", "madero"}, "522")."""
    first = _fold((address or "").split(",")[0])
    first = re.split(r"\b(?:int|interior|local|depto|departamento|piso|despacho|oficina)\b|-|#\s*\D", first)[0]
    toks = re.findall(r"[a-z]+|\d+", first)
    nums = [i for i, t in enumerate(toks) if t.isdigit()]
    if not nums:
        return None
    i = nums[-1]
    street = frozenset(t for t in toks[:i] if not t.isdigit() and len(t) >= 3 and t not in _STREET_WORDS)
    street = street or frozenset(t for t in toks[:i] if t.isdigit())      # «Calle 67 105»
    if not street or not 0 < int(toks[i]) < 100_000:
        return None
    return street, str(int(toks[i]))


_BUILDING = re.compile(r"\b(?:int|interior|local|depto|departamento|piso|planta|despacho|oficina|of|torre|"
                       r"edificio|plaza|suite)\b")


def in_building(address: str | None) -> bool:
    """¿La dirección es de un edificio o plaza con varias oficinas («Nieto 225-interior 29»)?"""
    return bool(_BUILDING.search(_fold(address or "")))


def same_address(a: dict, b: dict) -> bool:
    ka, kb = address_key(a.get("address")), address_key(b.get("address"))
    return bool(ka and kb and ka[1] == kb[1] and _common_like(ka[0], kb[0]) >= 1)


def same_place(a: dict, b: dict, unique_address: bool = False) -> bool:
    """¿Son el mismo negocio? Mismo número de notaría, teléfono igual y cerca, nombres parecidos muy
    cerca o (si unique_address) misma calle y número cuando en esa dirección no hay otro negocio."""
    d = haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])
    ta, tb = notary_number(a.get("name")), notary_number(b.get("name"))
    if ta and tb:
        return ta == tb and d < 800
    pa, pb = _phone_key(a.get("phone")), _phone_key(b.get("phone"))
    if pa and pa == pb and d < 600:
        return True
    na, nb = _name_tokens(a.get("name")), _name_tokens(b.get("name"))
    if not na or not nb:
        return False
    ma, mb = na - _GENERIC_WORDS, nb - _GENERIC_WORDS
    common = _common_like(ma, mb) if ma and mb else 0
    if unique_address and d < 250 and same_address(a, b):
        # mismo número de calle: basta un nombre genérico («ABOGADOS») si no es un edificio de oficinas
        building = in_building(a.get("address")) or in_building(b.get("address"))
        if common or (not building and (not ma or not mb)):
            return True
    if not ma or not mb:
        # nombres genéricos ("Despacho Jurídico"): solo si son iguales y están en el mismo punto
        return na == nb and d < 25
    sim = common / min(len(ma), len(mb))
    return common > 0 and ((d < 150 and sim >= 0.6) or (d < 400 and sim >= 0.99 and common >= 2))


def merge_places(by_source: list[tuple[str, list[dict]]], center: tuple[float, float] | None = None) -> list[dict]:
    """Une las listas de varias fuentes sin repetidos. La primera fuente manda en el nombre; los
    datos que falten se completan con las otras. Cada lugar dice de qué fuentes salió."""
    merged: list[dict] = []
    grid: dict[tuple[int, int], list[dict]] = {}
    # cuántos lugares de cada fuente hay en cada dirección: en un edificio de oficinas no se une por dirección
    at_address = Counter()
    for source, places in by_source:
        for p in places:
            k = address_key(p.get("address"))
            if k:
                at_address[(source, k[1], min(k[0]))] += 1

    def alone(source, p):
        k = address_key(p.get("address"))
        return bool(k) and at_address[(source, k[1], min(k[0]))] == 1

    def cell(p):
        return int(math.floor(p["lat"] / 0.005)), int(math.floor(p["lon"] / 0.005))

    for source, places in by_source:
        for p in places:
            if p.get("lat") is None or p.get("lon") is None:
                continue
            ci, cj = cell(p)
            match = None
            for di in (-1, 0, 1):
                for dj in (-1, 0, 1):
                    for q in grid.get((ci + di, cj + dj), ()):
                        if source not in q["sources"] and same_place(
                                q, p, unique_address=alone(source, p) and alone(q["sources"][0], q)):
                            match = q
                            break
                    if match:
                        break
                if match:
                    break
            if match is None:
                q = {k: v for k, v in p.items() if k not in ("position",)}
                q["sources"] = [source]
                q["ids"] = [p["id"]] if p.get("id") else []
                merged.append(q)
                grid.setdefault((ci, cj), []).append(q)
                continue
            match["sources"].append(source)
            if p.get("id"):
                match["ids"].append(p["id"])
            for k, v in p.items():
                if k in ("position", "id", "distance_m", "lat", "lon", "name"):
                    continue
                if k == "emails":
                    match["emails"] = list(dict.fromkeys([*(match.get("emails") or []), *v]))
                elif v not in (None, "", []) and match.get(k) in (None, "", []):
                    match[k] = v
            if p.get("name") and _name_tokens(p["name"]) != _name_tokens(match["name"]):
                match.setdefault("other_names", [])
                if p["name"] not in match["other_names"]:
                    match["other_names"].append(p["name"])
    for q in merged:
        if center:
            q["distance_m"] = round(haversine_m(center[0], center[1], q["lat"], q["lon"]))
        q["sources"] = list(dict.fromkeys(q["sources"]))
    merged.sort(key=lambda q: q.get("distance_m", 0))
    return merged


MX_STATES = (
    ("01", "Aguascalientes"), ("02", "Baja California"), ("03", "Baja California Sur"), ("04", "Campeche"),
    ("05", "Coahuila de Zaragoza"), ("06", "Colima"), ("07", "Chiapas"), ("08", "Chihuahua"),
    ("09", "Ciudad de México"), ("10", "Durango"), ("11", "Guanajuato"), ("12", "Guerrero"), ("13", "Hidalgo"),
    ("14", "Jalisco"), ("15", "Estado de México"), ("16", "Michoacán de Ocampo"), ("17", "Morelos"),
    ("18", "Nayarit"), ("19", "Nuevo León"), ("20", "Oaxaca"), ("21", "Puebla"), ("22", "Querétaro"),
    ("23", "Quintana Roo"), ("24", "San Luis Potosí"), ("25", "Sinaloa"), ("26", "Sonora"), ("27", "Tabasco"),
    ("28", "Tamaulipas"), ("29", "Tlaxcala"), ("30", "Veracruz de Ignacio de la Llave"), ("31", "Yucatán"),
    ("32", "Zacatecas"))
_STATE_ALIASES = {
    "cdmx": "09", "df": "09", "distrito federal": "09", "ciudad de mexico": "09", "edomex": "15",
    "edo mex": "15", "estado de mexico": "15", "mexico": "15", "ags": "01", "bc": "02", "bcs": "03",
    "coahuila": "05", "michoacan": "16", "veracruz": "30", "nl": "19", "qroo": "23", "qro": "22",
    "slp": "24", "gto": "11", "jal": "14", "queretaro arteaga": "22"}


def mx_state(name: str) -> tuple[str, str] | None:
    """Nombre de un estado de México (con o sin acentos, abreviado o con ", México") ->
    (clave INEGI de dos dígitos, nombre oficial), o None si no se reconoce."""
    f = " ".join(re.findall(r"[a-z0-9]+", _fold(name or "")))
    cands = [f]
    if f.endswith(" mexico") and f != "estado de mexico":
        cands.append(f[: -len(" mexico")].strip())
    for c in cands:
        if c.isdigit() and 1 <= int(c) <= 32:
            return MX_STATES[int(c) - 1]
        if c in _STATE_ALIASES:
            return MX_STATES[int(_STATE_ALIASES[c]) - 1]
        for code, official in MX_STATES:
            o = " ".join(re.findall(r"[a-z0-9]+", _fold(official)))
            if c and (c == o or c == re.sub(r"^estado de ", "", o)):
                return code, official
    return None


# Giros conocidos: palabras con que se piden, búsquedas de Google Maps (sinónimos), claves SCIAN del
# DENUE (sector de 2 dígitos, subsector 3, rama 4 o clase 6), palabras extra para la búsqueda por zonas
# del DENUE y raíces que deben aparecer en la categoría o el nombre para considerar un lugar «del giro».
PLACE_TOPICS: tuple[dict, ...] = (
    {"name": "notarías", "words": ("notaria", "notario", "notaria publica", "notario publico", "notary"),
     "gmaps": ("notaría", "notario público"), "scian": ("541120",), "denue": ("notarias",),
     "keys": ("notari", "notary")},
    {"name": "abogados", "words": ("abogado", "despacho juridico", "bufete", "bufete juridico", "lawyer",
                                   "juridico", "asesoria legal", "asesor legal", "despacho de abogado",
                                   "servicio legal", "attorney"),
     "gmaps": ("abogados", "despacho jurídico", "notaría"), "scian": ("5411",),
     "denue": ("bufetes", "notarias", "tramites,legales"),
     "keys": ("abogad", "juridic", "legal", "bufete", "notari", "derecho", "litig", "lawyer", "attorney",
              "law firm", "jurista", "penalista", "laboralista", "defensor", "mediador")},
    {"name": "dentistas", "words": ("dentista", "odontologo", "dentist", "consultorio dental", "clinica dental",
                                    "ortodoncista"),
     "gmaps": ("dentista", "clínica dental"), "scian": ("6212",), "denue": ("dentales",),
     "keys": ("dent", "odont", "ortodon", "periodon", "implant")},
    {"name": "médicos", "words": ("doctor", "medico", "consultorio", "consultorio medico", "medico general"),
     "gmaps": ("médico", "consultorio médico"), "scian": ("6211",), "denue": ("medicina",),
     "keys": ("medic", "doctor", "consultorio", "clinica", "pediatr", "ginec", "cardio", "dermat", "oftalm",
              "otorrino", "traumat", "urolog", "neurol", "gastro", "internista", "cirujan", "psiquiat",
              "endocrin", "oncolog", "ortoped", "salud")},
    {"name": "contadores", "words": ("contador", "contadore", "despacho contable", "contabilidad", "accountant",
                                     "contador publico"),
     "gmaps": ("contador", "despacho contable"), "scian": ("5412",), "denue": ("contabilidad",),
     "keys": ("contab", "contador", "contable", "fiscal", "auditor", "accountant", "impuesto")},
    {"name": "farmacias", "words": ("farmacia", "pharmacy", "botica", "drugstore"),
     "gmaps": ("farmacia",), "scian": ("464111", "464112"), "denue": ("farmacias",),
     "keys": ("farmac", "botica", "pharmac", "drug")},
    {"name": "cafeterías", "words": ("cafe", "cafeteria", "coffee", "coffee shop"),
     "gmaps": ("cafetería",), "scian": ("722515",), "denue": ("cafeterias",),
     "keys": ("cafe", "coffee", "barista", "te ")},
    {"name": "taquerías", "words": ("taqueria", "taco"),
     "gmaps": ("taquería",), "scian": ("722514",), "denue": ("tacos",),
     "keys": ("taco", "taquer", "torta")},
    {"name": "restaurantes", "words": ("restaurante", "restaurant", "fonda", "comida"),
     "gmaps": ("restaurante", "fonda"), "scian": ("7225",), "denue": ("restaurantes",),
     "keys": ("restaur", "fonda", "comida", "cocina", "taco", "taquer", "pizz", "marisc", "antojit", "birria",
              "pozol", "hamburgues", "cafe", "bar", "grill", "asador", "buffet", "sushi", "cenadur", "loncher",
              "torta", "pollo", "carnitas", "food", "diner", "bistro", "parrilla", "cantina", "gorditas")},
    {"name": "tiendas de abarrotes", "words": ("tienda", "abarrote", "tienda de abarrote", "miscelanea", "minisuper",
                                               "tiendita", "convenience", "tienda de conveniencia"),
     "gmaps": ("tienda de abarrotes", "minisúper"), "scian": ("461110", "462112"), "denue": ("abarrotes",),
     "keys": ("abarrot", "miscel", "tienda", "minisuper", "mini super", "oxxo", "eleven", "kiosko", "extra",
              "convenien", "ultramarin", "super", "tiendita", "comercial")},
    {"name": "talleres mecánicos", "words": ("taller", "mecanico", "taller mecanico", "car repair", "automotriz"),
     "gmaps": ("taller mecánico",), "scian": ("8111",), "denue": ("automoviles",),
     "keys": ("taller", "mecanic", "automotri", "auto", "frenos", "suspension", "afinacion", "transmision",
              "llant", "hojalat", "pintura", "car repair", "lubric", "clutch", "radiador", "mofle", "motor")},
    {"name": "estéticas y barberías", "words": ("estetica", "peluqueria", "barberia", "salon de belleza",
                                                "hairdresser", "barber", "barbero"),
     "gmaps": ("estética", "barbería"), "scian": ("812110",), "denue": ("belleza", "peluquerias"),
     "keys": ("estetic", "peluquer", "barber", "belleza", "salon", "hair", "beauty", "nail", "unas", "spa",
              "corte", "stylist", "estilist")},
    {"name": "gimnasios", "words": ("gimnasio", "gym", "crossfit"),
     "gmaps": ("gimnasio",), "scian": ("713943",), "denue": ("acondicionamiento",),
     "keys": ("gim", "gym", "fitness", "crossfit", "box", "entrenamiento", "pilates", "yoga", "fit")},
    {"name": "veterinarias", "words": ("veterinaria", "veterinario", "vet", "veterinary"),
     "gmaps": ("veterinaria",), "scian": ("541941",), "denue": ("veterinarios",),
     "keys": ("veterin", "vet", "mascota", "pet", "animal")},
    {"name": "hoteles", "words": ("hotel", "motel", "hostal", "hostel", "hospedaje"),
     "gmaps": ("hotel", "motel"), "scian": ("7211",), "denue": ("hoteles", "moteles"),
     "keys": ("hotel", "motel", "hostal", "hostel", "posada", "hospedaje", "suites", "inn", "resort", "lodge")},
    {"name": "inmobiliarias", "words": ("inmobiliaria", "bien raice", "real estate", "corredor inmobiliario"),
     "gmaps": ("inmobiliaria",), "scian": ("531210",), "denue": ("inmobiliarias",),
     "keys": ("inmobili", "bienes raic", "real estate", "realty", "propiedad", "remax", "century", "coldwell")},
    {"name": "gasolineras", "words": ("gasolinera", "gas station", "fuel"),
     "gmaps": ("gasolinera",), "scian": ("468411",), "denue": ("gasolina",),
     "keys": ("gasolin", "gas", "pemex", "shell", "mobil", "g500", "combustible", "estacion de servicio")},
    {"name": "ferreterías", "words": ("ferreteria", "tlapaleria", "hardware"),
     "gmaps": ("ferretería",), "scian": ("467111",), "denue": ("ferreterias",),
     "keys": ("ferreter", "tlapaler", "hardware", "material", "herramient")},
    {"name": "papelerías", "words": ("papeleria", "stationery"),
     "gmaps": ("papelería",), "scian": ("465311",), "denue": ("papeleria",),
     "keys": ("papeler", "stationery", "copias", "office depot", "lumen")},
    {"name": "tiendas de ropa", "words": ("ropa", "tienda de ropa", "boutique", "clothes"),
     "gmaps": ("tienda de ropa", "boutique"), "scian": ("463211",), "denue": ("ropa",),
     "keys": ("ropa", "boutique", "moda", "clothing", "fashion", "vestir", "jeans", "apparel")},
    {"name": "panaderías", "words": ("panaderia", "pasteleria", "bakery"),
     "gmaps": ("panadería", "pastelería"), "scian": ("311812",), "denue": ("panificacion",),
     "keys": ("panader", "pasteler", "pan ", "bakery", "reposter", "pastel", "bollo")},
    {"name": "carnicerías", "words": ("carniceria", "butcher"),
     "gmaps": ("carnicería",), "scian": ("461121",), "denue": ("carnes",),
     "keys": ("carnicer", "carne", "butcher")},
    {"name": "psicólogos", "words": ("psicologo", "psicologia", "terapeuta", "psychologist"),
     "gmaps": ("psicólogo",), "scian": ("621331",), "denue": ("psicologia",),
     "keys": ("psicolog", "terap", "psych", "mental")},
    {"name": "arquitectos", "words": ("arquitecto", "despacho de arquitectura", "arquitectura", "architect"),
     "gmaps": ("arquitecto",), "scian": ("541310",), "denue": ("arquitectura",),
     "keys": ("arquitect", "architect", "diseno", "construc")},
)


def place_topic(query: str) -> dict | None:
    """El giro conocido que corresponde a la búsqueda ("abogados", "despachos jurídicos"...), o None.
    Primero se compara la frase completa y luego cada palabra."""
    words = [_singular(w) for w in re.findall(r"[a-z0-9]+", _fold(query or ""))]
    if not words:
        return None
    phrase = " ".join(words)
    for t in PLACE_TOPICS:
        if phrase in t["words"]:
            return t
    for t in PLACE_TOPICS:
        if any(w in t["words"] for w in words):
            return t
    return None


def topic_queries(query: str, topic: dict | None) -> list[str]:
    """Búsquedas de Google Maps: la del usuario y los sinónimos del giro, sin repetir."""
    out, seen = [], set()
    for q in [query, *((topic or {}).get("gmaps") or ())]:
        k = " ".join(_singular(w) for w in re.findall(r"[a-z0-9]+", _fold(q)))
        if k and k not in seen:
            seen.add(k)
            out.append(q)
    return out


def place_relevant(p: dict, topic: dict, provider: str | None = None) -> bool:
    """¿Es del giro? Con clave SCIAN (DENUE) se decide por ella; si solo viene de OpenStreetMap ya se
    buscó por categoría; si no, por las raíces del giro en la categoría o el nombre."""
    sc = str(p.get("scian") or "")
    if sc:
        return any(sc.startswith(c) for c in topic["scian"])
    srcs = p.get("sources") or [provider]
    if srcs == ["osm"]:
        return True
    # La clase de actividad del DENUE es la clasificación oficial: el nombre engaña
    # ("Notaría parroquial", "Bufete Express Chino")
    name = "" if srcs == ["denue"] else p.get("name") or ""
    text = " " + _fold(f"{p.get('category') or ''} {name}") + " "
    return any(k in text for k in topic["keys"])


def _in_ring(x: float, y: float, ring) -> bool:
    inside, j = False, len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = i
    return inside


def _polygons(geom: dict | None) -> list:
    if not isinstance(geom, dict):
        return []
    t, c = geom.get("type"), geom.get("coordinates") or []
    return [c] if t == "Polygon" else list(c) if t == "MultiPolygon" else []


def in_polygon(lat: float, lon: float, geom: dict | None) -> bool:
    """¿Está el punto dentro del polígono GeoJSON (Polygon o MultiPolygon, en lon/lat)?"""
    for poly in _polygons(geom):
        if poly and _in_ring(lon, lat, poly[0]) and not any(_in_ring(lon, lat, h) for h in poly[1:]):
            return True
    return False


def box_touches_polygon(box: tuple[float, float, float, float], geom: dict | None) -> bool:
    """Aproximación: alguna esquina o el centro del rectángulo cae dentro, o algún vértice del
    polígono cae dentro del rectángulo. Sin polígono, siempre True."""
    polys = _polygons(geom)
    if not polys:
        return True
    s, w, n, e = box
    pts = [(s, w), (s, e), (n, w), (n, e), ((s + n) / 2, (w + e) / 2)]
    if any(in_polygon(la, lo, geom) for la, lo in pts):
        return True
    return any(s <= v[1] <= n and w <= v[0] <= e for poly in polys for ring in poly for v in ring)


def parse_osm_tag(value: str) -> str:
    """"amenity=cafe" -> '["amenity"="cafe"]'; "craft" -> '["craft"]' (cualquier valor)."""
    m = _OSM_TAG.match(value.strip())
    if not m:
        raise ValueError(f"Etiqueta de OSM no válida: {value!r}. Usa clave=valor, p. ej. amenity=cafe.")
    key, val = m.group(1), m.group(2)
    return f'["{key}"="{val.strip()}"]' if val is not None else f'["{key}"]'


def _singular(word: str) -> str:
    if len(word) > 4 and word.endswith("es") and word[-3] in "lrndzj":
        return word[:-2]                      # hoteles -> hotel, bares -> bar
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]                      # farmacias -> farmacia
    return word


def _category_for(phrase: str) -> tuple[str, ...]:
    for cand in (phrase, _singular(phrase), " ".join(_singular(w) for w in phrase.split())):
        if cand in OSM_CATEGORIES:
            return OSM_CATEGORIES[cand]
    return ()


def _accent_regex(word: str) -> str:
    """Regex que acepta la palabra con o sin acentos (Overpass no ignora acentos)."""
    return "".join(f"[{_ACCENTS[c]}]" if c in _ACCENTS else c for c in word)


def osm_filters(query: str) -> tuple[list[str], str | None]:
    """(filtros de categoría, regex para el nombre del negocio) a partir de la búsqueda."""
    words = re.findall(r"[a-z0-9]+", _fold(query or ""))
    if not words:
        return [], None
    filters: dict[str, None] = {}
    phrase = " ".join(words)
    found = _category_for(phrase)
    if not found:
        for w in words:
            for f in _category_for(w):
                filters[f] = None
    for f in found:
        filters[f] = None
    if filters:          # con categoría, buscar también por nombre metería ruido ("bar" -> "Barbería")
        return list(filters), None
    # Sin categoría conocida: por nombre, desde el inicio de una palabra ("oxxo", "starbucks")
    name_re = "(^|[ '-])" + " ".join(_accent_regex(_singular(w)) for w in words)
    return [], name_re


def build_overpass_query(filters: list[str], name_re: str | None, area: str, max_out: int) -> str:
    stmts = [f"  nwr{f}{area};" for f in filters]
    if name_re:
        stmts.append(f'  nwr["name"~"{name_re}",i]{area};')
    body = "\n".join(stmts)
    return f"[out:json][timeout:{OVERPASS_TIMEOUT}];\n(\n{body}\n);\nout tags center {max_out};"


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> int:
    r = 6_371_000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(2 * r * math.asin(math.sqrt(a)))


def _web(url: str | None) -> str | None:
    url = (url or "").strip().split(";")[0].strip()
    if not url:
        return None
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url.lstrip("/")
    return clean_url(url)


def _osm_address(t: dict) -> str | None:
    if t.get("addr:full"):
        return t["addr:full"]
    street = " ".join(x for x in (t.get("addr:street"), t.get("addr:housenumber")) if x)
    parts = [street, t.get("addr:suburb") or t.get("addr:neighbourhood"),
             " ".join(x for x in (t.get("addr:postcode"), t.get("addr:city")) if x), t.get("addr:state")]
    return ", ".join(p for p in parts if p) or None


def parse_overpass(data: dict, center: tuple[float, float] | None = None) -> list[dict]:
    """Elementos de Overpass -> lugares (con nombre primero y luego por distancia)."""
    places, seen = [], set()
    for el in (data or {}).get("elements") or []:
        t = el.get("tags") or {}
        key = next((k for k in _POI_KEYS if t.get(k)), None)
        if not key:          # una calle o un barrio que se llama como la búsqueda, no un negocio
            continue
        lat = el.get("lat", (el.get("center") or {}).get("lat"))
        lon = el.get("lon", (el.get("center") or {}).get("lon"))
        if lat is None or lon is None:
            continue
        name = t.get("name") or t.get("brand") or ""
        dk = (_fold(name), round(lat, 3), round(lon, 3))
        if name and dk in seen:              # el mismo negocio como punto y como edificio
            continue
        seen.add(dk)
        emails = [e.strip() for e in (t.get("email") or t.get("contact:email") or "").split(";") if e.strip()]
        p = {
            "name": name,
            "category": t[key].replace("_", " "),
            "address": _osm_address(t),
            "phone": t.get("phone") or t.get("contact:phone") or t.get("contact:mobile"),
            "website": _web(t.get("website") or t.get("contact:website") or t.get("url")),
            "emails": emails,
            "opening_hours": t.get("opening_hours"),
            "cuisine": t.get("cuisine"),
            "lat": lat, "lon": lon,
            "maps_url": f"https://www.openstreetmap.org/{el.get('type')}/{el.get('id')}",
            "id": f"osm:{el.get('type')}/{el.get('id')}",
        }
        if center:
            p["distance_m"] = haversine_m(center[0], center[1], lat, lon)
        places.append({k: v for k, v in p.items() if k == "name" or v not in (None, "")})
    places.sort(key=lambda p: (not p.get("name"), p.get("distance_m", 0)))
    return places


def parse_google_places(data: dict, center: tuple[float, float] | None = None) -> list[dict]:
    places = []
    for g in (data or {}).get("places") or []:
        loc = g.get("location") or {}
        lat, lon = loc.get("latitude"), loc.get("longitude")
        hours = ((g.get("regularOpeningHours") or {}).get("weekdayDescriptions")) or []
        p = {
            "name": (g.get("displayName") or {}).get("text") or "",
            "category": (g.get("primaryTypeDisplayName") or {}).get("text")
                        or ((g.get("types") or [""])[0]).replace("_", " "),
            "address": g.get("formattedAddress"),
            "phone": g.get("nationalPhoneNumber") or g.get("internationalPhoneNumber"),
            "website": _web(g.get("websiteUri")),
            "emails": [],
            "opening_hours": "; ".join(hours) or None,
            "rating": g.get("rating"),
            "reviews": g.get("userRatingCount"),
            "lat": lat, "lon": lon,
            "maps_url": g.get("googleMapsUri"),
            "status": g.get("businessStatus"),
            "id": f"google:{g.get('id')}" if g.get("id") else None,
        }
        if center and lat is not None and lon is not None:
            p["distance_m"] = haversine_m(center[0], center[1], lat, lon)
        places.append({k: v for k, v in p.items() if k == "name" or v not in (None, "")})
    return places
