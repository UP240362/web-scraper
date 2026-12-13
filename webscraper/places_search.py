"""Búsqueda de lugares de Scraper (places): geocodificación, OSM, DENUE, Google Places, Google Maps con
Playwright y correos de cada negocio.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import Counter
import hashlib
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import quote, urlparse

import httpx
from bs4 import BeautifulSoup

from .util import (USER_AGENT, _fold, _ssl_context, dedupe_key, drop_checkpoint, in_mexico, load_checkpoint,
    same_site, save_checkpoint)
from .search import _primary_lang, _strip_tags
from .contacts import (MAX_EMAIL_PAGES, MAX_EMAILS_PER_PLACE, _mail_domain_ok, contact_links, contact_score,
    email_type, extract_emails, extract_social, find_specialties, set_social, tidy_place, website_status)
from .places import (_GM_COORDS, DEFAULT_PLACES_RADIUS, DENUE_ATTRIBUTION, DENUE_BASE, DENUE_CONCURRENCY,
    DENUE_ENDPOINT, DENUE_PAGE, GMAPS_ATTRIBUTION, GMAPS_CONCURRENCY, GMAPS_FORCE_SPLIT_M, GMAPS_LIST_CAP,
    GMAPS_MAX_SECONDS, GMAPS_MAX_SECONDS_STATE, GMAPS_MIN_TILE_M, GMAPS_SEARCH_URL, GMAPS_SPLIT_MIN,
    GOOGLE_FIELDS, GOOGLE_PLACES_ENDPOINT, MAX_DENUE_RADIUS, MAX_DENUE_TILES, MAX_GMAPS_SEARCHES,
    MAX_PLACES_ALL, MAX_PLACES_DENUE, MAX_PLACES_GMAPS, MAX_PLACES_GOOGLE, MAX_PLACES_OSM, MAX_PLACES_RADIUS,
    NOMINATIM_ENDPOINT, OSM_ATTRIBUTION, OVERPASS_ENDPOINTS, OVERPASS_TIMEOUT, PLACE_TOPICS, TOOL_USER_AGENT,
    _polygons, _web, box_touches_polygon, build_overpass_query, circle_box, denue_conditions, denue_tiles,
    gmaps_zoom, haversine_m, in_polygon, merge_places, mx_state, osm_filters, parse_bbox, parse_denue,
    parse_gmaps_card, parse_google_places, parse_osm_tag, parse_overpass, place_relevant, place_topic,
    places_provider, topic_queries)
from .export import compare_places, load_places_file


class PlacesMixin:
    """Métodos de Scraper para buscar lugares y negocios (modo places)."""

    # ---------- Lugares y negocios ----------
    async def places(self, query: str, near: str | None = None, limit: int = 20, provider: str | None = None,
                     radius_m: int | None = None, bbox: str | None = None, tags: list[str] | None = None,
                     emails: bool = False, use_cache: bool = True, area: str | None = None,
                     details: bool = False, max_time: float | None = None, estado: str | None = None,
                     keep_all: bool = False, synonyms: bool = True, resume: bool = False,
                     compare: str | None = None, verify_emails: bool = False,
                     municipio: str | list[str] | None = None) -> dict:
        """Negocios y lugares por categoría o nombre cerca de un sitio, en una ciudad (area) o en un
        estado de México entero (estado). Si el giro es conocido se buscan también sus sinónimos y se
        quitan los resultados que no son del giro (keep_all=True los deja marcados con relevant=false).
        Con emails=True visita la web de cada uno para buscar correos, redes sociales y WhatsApp.
        resume=True continúa un recorrido de Google Maps que se cortó; compare=archivo marca los
        nuevos frente a una lista guardada antes y devuelve los que ya no aparecen. estado puede ser una
        lista (se busca uno tras otro) y municipio limita el estado a uno o varios municipios.
        Nunca lanza excepciones."""
        estados = [e for e in (" ".join(x.split()) for x in ([estado] if isinstance(estado, str) else estado or [])) if e]
        municipios = [m for m in (" ".join(x.split()) for x in ([municipio] if isinstance(municipio, str)
                                                                  else municipio or [])) if m]
        if len(estados) > 1:
            if municipios:
                return {"success": False, "query": query,
                        "error": "--municipio va con un solo --estado (el estado al que pertenecen)."}
            return await self._places_states(query, estados, limit, provider, tags, emails, use_cache, details,
                                             max_time, keep_all, synonyms, resume, compare, verify_emails)
        estado = estados[0] if estados else None
        query = " ".join((query or "").split())
        near = " ".join((near or "").split()) or None
        area = " ".join((area or "").split()) or None
        estado = " ".join((estado or "").split()) or None
        tags = [t for t in (tags or []) if t.strip()]
        out: dict = {"success": False, "query": query}
        if near:
            out["near"] = near
        if area:
            out["area"] = area
        if not query and not tags:
            out["error"] = "Indica qué buscar (p. ej. \"cafeterías\") o una etiqueta con --tag."
            return out
        previous = None
        if compare:
            try:
                previous = load_places_file(compare)
            except (OSError, ValueError) as e:
                out["error"] = f"No se pudo leer la lista anterior {compare}: {e}"
                return out
        try:
            prov = places_provider(provider)
            box = parse_bbox(bbox) if bbox else None
            tag_filters = [parse_osm_tag(t) for t in tags]
        except ValueError as e:
            out["error"] = str(e)
            return out
        if radius_m is not None and not 1 <= int(radius_m) <= MAX_PLACES_RADIUS:
            out["error"] = f"El radio debe estar entre 1 y {MAX_PLACES_RADIUS} metros."
            return out
        if box and radius_m is not None:
            out["error"] = "Usa --radius o --bbox, no ambos."
            return out
        if area and (near or box or radius_m is not None):
            out["error"] = "--area ya define la zona: no la combines con --near, --bbox ni --radius."
            return out
        state = polygon = None
        if estado:
            if area or near or box or radius_m is not None:
                out["error"] = "--estado ya define la zona: no lo combines con --area, --near, --bbox ni --radius."
                return out
            state = mx_state(estado)
            if not state:
                out["error"] = (f"No reconozco el estado «{estado}». --estado es para los 32 estados de México "
                                "(p. ej. \"Aguascalientes\", \"Nuevo León\", \"CDMX\"); para otra zona usa --area.")
                return out
            out["estado"] = state[1]
            try:
                geo = await self.geocode(f"{state[1]}, México", use_cache, state=True)
            except httpx.HTTPError as e:
                geo = None
                if prov != "denue":
                    out["error"] = f"No se pudo ubicar «{state[1]}»: {type(e).__name__}: {e}"
                    return out
            if geo and geo.get("bbox"):
                box = tuple(geo["bbox"])
                polygon = geo.get("polygon")
            elif prov != "denue":
                out["error"] = f"No encontré el contorno de «{state[1]}» en OpenStreetMap; usa --area o --bbox."
                return out
        mun_names: set[str] = set()
        if municipios:
            if not state:
                out["error"] = "--municipio necesita --estado (p. ej. --estado Aguascalientes --municipio \"Jesús María\")."
                return out
            polys, boxes, names = [], [], []
            for m in municipios:
                geo = None
                try:
                    for q in (f"Municipio de {m}, {state[1]}, México", f"{m}, {state[1]}, México"):
                        geo = await self.geocode(q, use_cache, municipio=True)
                        if geo and _fold(state[1].split()[0]) in _fold(geo.get("name") or ""):
                            break
                        geo = None
                except httpx.HTTPError as e:
                    out["error"] = f"No se pudo ubicar el municipio «{m}»: {type(e).__name__}: {e}"
                    return out
                if not geo or not geo.get("bbox"):
                    out["error"] = (f"No encontré el municipio «{m}» en {state[1]} en OpenStreetMap; revisa el "
                                    "nombre (p. ej. \"Jesús María\") o usa --area.")
                    return out
                polys += _polygons(geo["polygon"])
                boxes.append(geo["bbox"])
                names.append(geo["short_name"])
            polygon = {"type": "MultiPolygon", "coordinates": polys}
            box = (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))
            mun_names = {_fold(n) for n in names}
            out["municipios"] = names
        if area:          # la ciudad o colonia entera: su rectángulo según OpenStreetMap
            try:
                geo = await self.geocode(area, use_cache)
            except httpx.HTTPError as e:
                out["error"] = f"No se pudo ubicar «{area}»: {type(e).__name__}: {e}"
                return out
            if not geo or not geo.get("bbox"):
                out["error"] = (f"No encontré «{area}»; escribe ciudad, estado y país "
                                "(p. ej. \"Aguascalientes, México\") o usa --bbox.")
                return out
            box = tuple(geo["bbox"])
        auto = not (provider or os.environ.get("SCRAPER_PLACES_PROVIDER"))
        if prov in ("osm", "denue", "gmaps", "todas") and not near and not box and not state:
            src = {"osm": "OpenStreetMap", "denue": "el DENUE", "gmaps": "Google Maps"}.get(prov, "todas las fuentes")
            out["error"] = f"Con {src} indica dónde buscar: --near \"Ciudad, Estado\", --area o --bbox."
            return out
        if prov in ("gmaps", "todas") and not query:
            out["error"] = "Con Google Maps hace falta texto de búsqueda (--tag es solo para OpenStreetMap)."
            return out
        warnings = []
        if tags and prov == "denue" and not query:
            if auto:
                prov = "osm"
            else:
                out["error"] = "--tag es solo para OpenStreetMap; con el DENUE escribe qué buscar."
                return out
        if tags and prov in ("google", "denue", "gmaps"):
            warnings.append(f"--tag solo aplica a OpenStreetMap; se ignoró con {prov}.")
        if prov == "google" and not query:
            out["error"] = "Con Google Places hace falta texto de búsqueda (--tag es solo para OpenStreetMap)."
            return out
        cap = {"google": MAX_PLACES_GOOGLE, "denue": MAX_PLACES_DENUE, "gmaps": MAX_PLACES_GMAPS,
               "todas": MAX_PLACES_ALL}.get(prov, MAX_PLACES_OSM)
        if int(limit) > cap:
            warnings.append(f"--limit se redujo a {cap}, el máximo con {prov}.")
        limit = max(1, min(int(limit), cap))
        out["provider"] = prov
        lang, region = _primary_lang(self.headers["Accept-Language"])
        endpoints = [os.environ.get("SCRAPER_NOMINATIM_URL", ""), os.environ.get("SCRAPER_OVERPASS_URL", "")]
        topic = place_topic(query) if query else None
        queries = topic_queries(query, topic if synonyms else None)
        if state and max_time is None:
            max_time = GMAPS_MAX_SECONDS_STATE
        key = "places:" + json.dumps([prov, auto, endpoints, query, near, limit, radius_m, box, tag_filters, lang, region,
                                      details if prov in ("gmaps", "todas") else False, state, synonyms, 2])

        res = self.cache.get(key) if use_cache and not resume else None
        if res is not None:
            out["cached"] = True
        else:
            try:
                if prov == "google":
                    res = await self._places_google(query, near, limit, radius_m, box, lang, region, use_cache)
                elif prov == "gmaps":
                    res = await self._places_gmaps(query, near, radius_m, box, limit, details, use_cache,
                                                   max_time, queries, polygon, resume)
                elif prov == "todas":
                    res = await self._places_all(query, near, radius_m, box, limit, tag_filters, lang,
                                                 region, details, use_cache, max_time, topic, queries, polygon,
                                                 state, synonyms, resume)
                elif prov == "denue":
                    res = await self._places_denue(query, near, radius_m, box, use_cache, topic, state, synonyms)
                    if res.get("outside_mexico") and auto:
                        prov = "osm"
                        res = await self._places_osm(query, near, min(limit, MAX_PLACES_OSM), radius_m, box,
                                                     tag_filters, lang, use_cache)
                        res["warning"] = " ".join(x for x in (
                            "El lugar está fuera de México (el DENUE solo cubre México); se usó OpenStreetMap.",
                            res.get("warning")) if x)
                    elif res.get("outside_mexico"):
                        res = {"error": "El DENUE solo tiene negocios de México; usa --provider osm."}
                else:
                    res = await self._places_osm(query, near, limit, radius_m, box, tag_filters, lang, use_cache)
                out["provider"] = prov
            except httpx.HTTPError as e:
                res = {"error": f"No se pudo consultar {prov}: {type(e).__name__}: {e}"}
            except ValueError:
                res = {"error": f"{prov} no devolvió JSON válido; inténtalo de nuevo en un momento."}
            res.setdefault("provider", prov)
            if not res.get("error") and not res.get("partial") and use_cache:
                self.cache.set(key, res)
        if res.get("error"):
            out["error"] = res["error"]
            return out

        found = res.get("places", [])
        if mun_names:        # el DENUE trae el estado entero: se queda lo de esos municipios
            found = [p for p in found if in_polygon(p["lat"], p["lon"], polygon)
                     or _fold(p.get("municipio") or "") in mun_names]
        elif polygon:        # el rectángulo del estado incluye pedazos de los vecinos (el DENUE ya viene por estado)
            found = [p for p in found if "denue" in (p.get("sources") or [res.get("provider", prov)])
                     or in_polygon(p["lat"], p["lon"], polygon)]
        if topic:
            found = [{**p, "relevant": place_relevant(p, topic, res.get("provider", prov))} for p in found]
            off = [p for p in found if not p["relevant"]]
            if off and not keep_all:
                found = [p for p in found if p["relevant"]]
                for p in found:
                    p.pop("relevant", None)
                cats = Counter(p.get("category") or "sin categoría" for p in off).most_common(4)
                out["filtered_out"] = len(off)
                warnings.append(f"Quité {len(off)} resultados que no parecen ser {topic['name']} ("
                                + ", ".join(f"{c}: {n}" for c, n in cats)
                                + "). Usa --keep-all para conservarlos marcados con relevant=false.")
            elif not keep_all:
                for p in found:
                    p.pop("relevant", None)
            out["topic"] = topic["name"]
        places = [{"position": i + 1, **p} for i, p in enumerate(found[:limit])]
        if len(found) > limit:
            warnings.append(f"Hay {len(found)} resultados; se devuelven {limit} (sube --limit para ver más).")
        for k in ("center", "radius_m", "bbox", "tiles", "searches", "sources", "partial", "blocked", "resumed"):
            if res.get(k) is not None:
                out[k] = res[k]
        if res.get("provider"):          # resultado de caché tras un cambio automático de fuente
            out["provider"] = res["provider"]
        if out["provider"] == "osm":
            out["attribution"] = OSM_ATTRIBUTION
        elif out["provider"] == "denue":
            out["attribution"] = DENUE_ATTRIBUTION
        elif out["provider"] == "gmaps":
            out["attribution"] = GMAPS_ATTRIBUTION
        elif out["provider"] == "todas":
            out["attribution"] = " ".join(
                {"denue": DENUE_ATTRIBUTION + ".", "osm": OSM_ATTRIBUTION, "gmaps": GMAPS_ATTRIBUTION,
                 "google": ""}.get(s, "") for s in res.get("sources") or []).strip()
        if res.get("warning"):
            warnings.append(res["warning"])
        if not places:
            warnings.append("Sin resultados: prueba otra palabra, un radio mayor (--radius) o una etiqueta "
                            "de OSM (--tag amenity=...).")
        for p in places:
            tidy_place(p)
        topic_name = topic["name"] if topic else None
        for p in places:
            spec = find_specialties(" ".join([p.get("name") or "", p.get("category") or "", p.get("legal_name") or "",
                                              *(p.get("other_names") or [])]), topic_name)
            if spec:
                p["specialty"] = spec
        await self._enrich_places(out, places, warnings, emails, verify_emails, use_cache, topic_name,
                                  previous, compare, res.get("sources") or [out.get("provider")],
                                  bool(res.get("partial") or res.get("blocked") or len(found) > limit))
        return out

    async def _places_states(self, query, estados, limit, provider, tags, emails, use_cache, details, max_time,
                             keep_all, synonyms, resume, compare, verify_emails) -> dict:
        """--estado repetido: un estado tras otro con las mismas opciones; la lista final los junta."""
        out: dict = {"success": False, "query": query}
        previous = None
        if compare:
            try:
                previous = load_places_file(compare)
            except (OSError, ValueError) as e:
                out["error"] = f"No se pudo leer la lista anterior {compare}: {e}"
                return out
        parts, warnings, done = [], [], []
        for i, e in enumerate(estados):
            o = await self.places(query, limit=limit, provider=provider, tags=tags, use_cache=use_cache,
                                  details=details, max_time=max_time, estado=e, keep_all=keep_all,
                                  synonyms=synonyms, resume=resume)
            if not o.get("success"):
                out["error"] = f"{e}: {o.get('error')}"
                return out
            parts.append(o)
            done.append(o["estado"])
            if o.get("warning"):
                warnings.append(f"{o['estado']}: {o['warning']}")
            if o.get("blocked"):
                left = estados[i + 1:]
                if left:
                    warnings.append("Google Maps bloqueó la búsqueda: no se buscó en " + ", ".join(left)
                                    + ". Espera y repite con --resume.")
                break
        places = [p for o in parts for p in o["places"]]
        for i, p in enumerate(places, 1):
            p["position"] = i
        out["estados"] = done
        out["by_state"] = {o["estado"]: o["results_total"] for o in parts}
        for k in ("provider", "topic", "attribution"):
            if parts[0].get(k):
                out[k] = parts[0][k]
        sources = list(dict.fromkeys(x for o in parts for x in o.get("sources") or []))
        if sources:
            out["sources"] = sources
        if any(o.get("searches") for o in parts):
            out["searches"] = sum(o.get("searches") or 0 for o in parts)
        if any(o.get("partial") for o in parts) or len(done) < len(estados):
            out["partial"] = True
        if any(o.get("blocked") for o in parts):
            out["blocked"] = next(o["blocked"] for o in parts if o.get("blocked"))
        await self._enrich_places(out, places, warnings, emails, verify_emails, use_cache,
                                  next((t["name"] for t in PLACE_TOPICS if t["name"] == out.get("topic")), None),
                                  previous, compare, sources or [out.get("provider")], bool(out.get("partial")))
        return out

    async def _enrich_places(self, out: dict, places: list[dict], warnings: list[str], emails: bool,
                             verify_emails: bool, use_cache: bool, topic_name: str | None, previous: list | None,
                             compare: str | None, used_sources: list[str], incomplete: bool) -> None:
        """Correos y redes (emails), revisión de dominios de correo, calificación de contacto y
        comparación con una lista anterior. Completa out (success, results_total, places, warning)."""
        if emails and places:
            await self._find_emails(places, use_cache, topic_name)
            webs = Counter(p["website_status"].split(":")[0] for p in places if p.get("website_status"))
            if webs:
                out["websites"] = dict(webs)
            out["social_found"] = sum(1 for p in places if p.get("facebook") or p.get("instagram") or p.get("social"))
            out["whatsapp_found"] = sum(1 for p in places if p.get("whatsapp"))
        if (emails or verify_emails) and any(p.get("emails") for p in places):
            check = await self._check_email_domains(places, use_cache)
            if check:
                out["emails_invalid"] = check["invalid"]
                if check.get("warning"):
                    warnings.append(check["warning"])
        if emails:
            out["emails_found"] = sum(1 for p in places if p.get("emails"))
        for p in places:
            if p.get("emails"):
                p["email_type"] = email_type(p["emails"][0])
            p["contact_score"] = contact_score(p)
        if previous is not None:
            gone = compare_places(places, previous)
            out["compare"] = {"file": str(Path(compare).resolve()), "previous": len(previous),
                              "new": sum(1 for p in places if p["change"] == "nuevo"),
                              "unchanged": sum(1 for p in places if p["change"] == "sin cambio"),
                              "gone": len(gone)}
            out["gone"] = gone
            used = set(used_sources)
            missing = sorted({x for q in previous for x in (q.get("sources") or [])} - used)
            if missing:
                warnings.append("La lista anterior traía fuentes que esta búsqueda no usó (" + ", ".join(missing)
                                + "): sus lugares salen como «ya no aparece» aunque sigan existiendo.")
            if incomplete:
                warnings.append("La búsqueda quedó incompleta o recortada por --limit: algunos «ya no aparece» "
                                "pueden seguir existiendo.")
        out.update(success=True, results_total=len(places))
        if warnings:
            out["warning"] = " ".join(warnings)
        out["places"] = places

    def _tool_client(self, timeout: float | None = None) -> httpx.AsyncClient:
        """Cliente para servicios que configura el usuario (Nominatim, Overpass, Google): no pasa por
        el filtro anti-SSRF y se identifica como la herramienta, como piden sus políticas de uso."""
        return httpx.AsyncClient(timeout=timeout or self.timeout, follow_redirects=True, verify=_ssl_context(),
                                 headers={"User-Agent": TOOL_USER_AGENT,
                                          "Accept-Language": self.headers["Accept-Language"]})

    async def geocode(self, place: str, use_cache: bool = True, state: bool = False,
                      municipio: bool = False) -> dict | None:
        """Coordenadas de un lugar con Nominatim (OpenStreetMap): {lat, lon, name, bbox} o None.
        Con state=True busca solo estados y con municipio=True solo límites municipales (o alcaldías);
        en los dos casos añade su contorno simplificado (polygon, GeoJSON)."""
        endpoint = os.environ.get("SCRAPER_NOMINATIM_URL", "").strip() or NOMINATIM_ENDPOINT
        kind = ["state"] if state else ["municipio"] if municipio else []
        key = "geocode2:" + json.dumps([endpoint, place, self.headers["Accept-Language"]] + kind)
        if use_cache and (hit := self.cache.get(key)) is not None:
            return hit.get("result")
        lang, _ = _primary_lang(self.headers["Accept-Language"])
        params = {"q": place, "format": "jsonv2", "limit": 1}
        if state:
            params.update(featureType="state", polygon_geojson=1, polygon_threshold=0.003)
        elif municipio:
            params.update(limit=5, polygon_geojson=1, polygon_threshold=0.001)
        if lang:
            params["accept-language"] = lang
        async with self._tool_client() as client:
            r = await client.get(endpoint, params=params)
            if r.status_code in (403, 429):
                raise httpx.HTTPStatusError(
                    f"Nominatim rechazó la petición (HTTP {r.status_code}); espera un momento.",
                    request=r.request, response=r)
            r.raise_for_status()
            data = r.json()
        result = None
        if municipio and isinstance(data, list):
            data = [d for d in data if d.get("category") == "boundary" and _polygons(d.get("geojson"))
                    and d.get("addresstype") in ("county", "municipality", "borough", "city_district", "city")]
        if isinstance(data, list) and data:
            d = data[0]
            result = {"lat": float(d["lat"]), "lon": float(d["lon"]), "name": d.get("display_name")}
            try:          # Nominatim: [sur, norte, oeste, este]
                s, n, w, e = (float(x) for x in d.get("boundingbox") or ())
                if s < n and w < e:
                    result["bbox"] = [s, w, n, e]
            except (TypeError, ValueError):
                pass
            if (state or municipio) and _polygons(d.get("geojson")):
                result["polygon"] = d["geojson"]
            if municipio:
                result["short_name"] = re.sub(r"^(?:municipio|alcald[ií]a|delegaci[oó]n) de\s+", "",
                                              d.get("name") or place.split(",")[0], flags=re.I)
        if use_cache:
            self.cache.set(key, {"result": result})
        return result

    async def _places_osm(self, query, near, limit, radius_m, box, tag_filters, lang, use_cache) -> dict:
        center = None
        res: dict = {}
        if near:
            geo = await self.geocode(near, use_cache)
            if not geo:
                return {"error": f"No encontré «{near}» en OpenStreetMap; escribe ciudad, estado y país "
                                 "(p. ej. \"Aguascalientes, México\") o usa --bbox."}
            center = (geo["lat"], geo["lon"])
            res["center"] = {"lat": geo["lat"], "lon": geo["lon"], "name": geo.get("name")}
        if box:
            area = "({:.6f},{:.6f},{:.6f},{:.6f})".format(*box)
            res["bbox"] = list(box)
            if not center:
                center = ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)
        else:
            radius = int(radius_m or DEFAULT_PLACES_RADIUS)
            area = f"(around:{radius},{center[0]:.6f},{center[1]:.6f})"
            res["radius_m"] = radius
        filters, name_re = osm_filters(query)
        filters += [f for f in tag_filters if f not in filters]
        if not filters and not name_re:
            return {"error": "No entendí qué buscar; usa palabras como \"farmacias\" o --tag amenity=pharmacy."}
        ql = build_overpass_query(filters, name_re, area, min(max(limit * 5, 100), 1000))
        custom = os.environ.get("SCRAPER_OVERPASS_URL", "").strip()
        endpoints = (custom,) if custom else OVERPASS_ENDPOINTS
        data, failures = None, []
        # Las instancias públicas a veces tardan 30-40 s en una búsqueda por nombre: margen amplio
        async with self._tool_client(timeout=max(self.timeout, OVERPASS_TIMEOUT + 15)) as client:
            for endpoint in endpoints:
                host = urlparse(endpoint).hostname or endpoint
                try:
                    r = await client.post(endpoint, data={"data": ql})
                except httpx.TimeoutException:
                    failures.append(f"{host}: tiempo agotado")
                    continue
                except httpx.TransportError as e:
                    failures.append(f"{host}: {type(e).__name__}")
                    continue
                if r.status_code == 400:
                    return {"error": "Overpass rechazó la consulta (HTTP 400); revisa las etiquetas de --tag."}
                if r.status_code != 200:
                    failures.append(f"{host}: HTTP {r.status_code}")
                    continue
                if "json" not in r.headers.get("content-type", ""):
                    m = re.search(r"Error</strong>:\s*(.*?)</p>", r.text, re.S)
                    failures.append(f"{host}: " + (_strip_tags(m.group(1)).strip()[:120] if m else "no devolvió JSON"))
                    continue
                d = r.json()
                remark = (d.get("remark") or "").lower()
                if "runtime error" in remark or "timed out" in remark:
                    failures.append(f"{host}: {d['remark'].strip()[:120]}")
                    continue
                data = d
                break
        if data is None:
            return {"error": "Ninguna instancia de Overpass respondió (" + "; ".join(failures) + "). "
                             "Suelen estar saturadas un rato: repite en unos minutos o usa un radio menor."}
        res["places"] = parse_overpass(data, center)
        if name_re and not tag_filters:
            res["warning"] = ("No reconocí la categoría; busqué negocios cuyo nombre contiene esas palabras. "
                              "Para una categoría exacta usa --tag (p. ej. --tag shop=car_repair).")
        return res

    async def _places_denue(self, query, near, radius_m, box, use_cache, topic=None, state=None,
                            synonyms=True) -> dict:
        """Búsqueda en el DENUE del INEGI (API oficial y gratuita, requiere INEGI_DENUE_TOKEN). La API
        solo busca hasta 5 km alrededor de un punto: las zonas mayores se dividen en partes. Con
        state=(clave, nombre) consulta el estado entero por actividad SCIAN o por palabra."""
        token = os.environ.get("INEGI_DENUE_TOKEN", "").strip()
        if not token:
            return {"error": "Falta INEGI_DENUE_TOKEN con el token gratuito de la API del DENUE "
                             "(se pide en inegi.org.mx/servicios/api_denue.html)."}
        if state:
            return await self._denue_state(query, box, token, topic, state)
        res: dict = {}
        if box:
            s, w, n, e = box
            center = ((s + n) / 2, (w + e) / 2)
            res["bbox"] = list(box)
            half_diag = haversine_m(s, w, n, e) / 2
            if half_diag <= MAX_DENUE_RADIUS:
                queries = [(center, int(half_diag) + 1)]
            else:
                queries = [(pt, MAX_DENUE_RADIUS) for pt in denue_tiles(box)]
        else:
            geo = await self.geocode(near, use_cache)
            if not geo:
                return {"error": f"No encontré «{near}»; escribe ciudad, estado y país "
                                 "(p. ej. \"Aguascalientes, México\") o usa --bbox."}
            center = (geo["lat"], geo["lon"])
            radius = int(radius_m or MAX_DENUE_RADIUS)
            res.update(center={"lat": geo["lat"], "lon": geo["lon"], "name": geo.get("name")}, radius_m=radius)
            if radius <= MAX_DENUE_RADIUS:
                queries = [(center, radius)]
            else:
                queries = [(pt, MAX_DENUE_RADIUS) for pt in denue_tiles(circle_box(*center, radius))]
        if not in_mexico(*center):
            return {"outside_mexico": True}
        if len(queries) > MAX_DENUE_TILES:
            return {"error": f"La zona es demasiado grande para el DENUE: harían falta {len(queries)} búsquedas "
                             f"de 5 km y el máximo es {MAX_DENUE_TILES}. Usa una zona más chica (--radius, "
                             "--bbox o --area con una ciudad en vez de un estado)."}
        conds = denue_conditions(query)
        if not conds:
            return {"error": "Escribe qué buscar (p. ej. \"abogados\" o el nombre del negocio)."}
        if topic and synonyms:          # otras palabras del giro; lo ajeno se descarta luego por clave SCIAN
            conds += [w for w in topic["denue"] if _fold(w) not in (_fold(c) for c in conds)]
        if len(queries) > 1:
            res["tiles"] = len(queries)

        sem = asyncio.Semaphore(DENUE_CONCURRENCY)
        async with self._tool_client(timeout=max(self.timeout, 30.0)) as client:
            async def one(pt, radius, cond):
                async with sem:
                    return await self._denue_request(client, cond, pt, radius, token)
            results = await asyncio.gather(*(one(pt, r, c) for pt, r in queries for c in conds))
        merged: dict[str, dict] = {}
        for rows in results:
            if isinstance(rows, dict):          # error
                return rows
            for p in parse_denue(rows, center):
                merged.setdefault(p.get("id") or f"{p['name']}|{p['lat']}|{p['lon']}", p)
        places = list(merged.values())
        if box:
            s, w, n, e = box
            places = [p for p in places if s <= p["lat"] <= n and w <= p["lon"] <= e]
        else:
            places = [p for p in places if p.get("distance_m", 0) <= res["radius_m"]]
        res["places"] = sorted(places, key=lambda p: p.get("distance_m", 0))
        notes = []
        if len(conds) > 1:
            notes.append(f"Busqué «{conds[0].replace(',', ' ')}» y también "
                         + ", ".join(f"«{c.replace(',', ' ')}»" for c in conds[1:])
                         + ", que es como el DENUE nombra esa actividad.")
        if len(queries) > 1:
            notes.append(f"El DENUE busca hasta 5 km por consulta: dividí la zona en {len(queries)} partes "
                         "y junté los resultados sin repetidos.")
        if notes:
            res["warning"] = " ".join(notes)
        return res

    async def _denue_state(self, query, box, token, topic, state) -> dict:
        """El estado entero: por clase/rama SCIAN si el giro es conocido (BuscarAreaAct) o por palabra
        (BuscarEntidad), en páginas de 5000 filas."""
        code, name = state
        res: dict = {"state": name}
        center = None
        if box:
            res["bbox"] = list(box)
            center = ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)
        paths = []
        if topic:
            for sc in topic["scian"]:
                slots = {2: 0, 3: 1, 4: 2, 6: 3}[len(sc)]
                act = ["0", "0", "0", "0"]
                act[slots] = sc
                paths.append(lambda a, b, act=act: f"BuscarAreaAct/{code}/0/0/0/0/{'/'.join(act)}/0/{a}/{b}/0")
        else:
            for cond in denue_conditions(query):
                paths.append(lambda a, b, cond=cond: f"BuscarEntidad/{quote(cond, safe=',')}/{code}/{a}/{b}")
        if not paths:
            return {"error": "Escribe qué buscar (p. ej. \"abogados\" o el nombre del negocio)."}
        sem = asyncio.Semaphore(DENUE_CONCURRENCY)
        async with self._tool_client(timeout=max(self.timeout, 60.0)) as client:
            async def pages(path):
                rows, start = [], 1
                while len(rows) < MAX_PLACES_ALL:
                    async with sem:
                        part = await self._denue_get(
                            client, f"{DENUE_BASE}/{path(start, start + DENUE_PAGE - 1)}/{quote(token, safe='')}")
                    if isinstance(part, dict):
                        return part
                    rows += part
                    if len(part) < DENUE_PAGE:
                        break
                    start += DENUE_PAGE
                return rows
            results = await asyncio.gather(*(pages(pth) for pth in paths))
        merged: dict[str, dict] = {}
        for rows in results:
            if isinstance(rows, dict):
                return rows
            for p in parse_denue(rows, center):
                merged.setdefault(p.get("id") or f"{p['name']}|{p['lat']}|{p['lon']}", p)
        res["places"] = sorted(merged.values(), key=lambda p: p.get("distance_m", 0))
        res["warning"] = (f"Consulté el DENUE de todo {name} por actividad SCIAN "
                          f"({', '.join(topic['scian'])}: {topic['name']})." if topic else
                          f"Consulté el DENUE de todo {name} por la palabra «{query}» (giro no reconocido: "
                          "busca en el nombre y la actividad).")
        return res

    async def _denue_request(self, client, cond, pt, radius, token) -> list | dict:
        """Una consulta al DENUE: lista de filas, o {"error": ...}."""
        url = (f"{DENUE_ENDPOINT}/{quote(cond, safe=',')}/{pt[0]:.6f},{pt[1]:.6f}/"
               f"{int(radius)}/{quote(token, safe='')}")
        return await self._denue_get(client, url)

    async def _denue_get(self, client, url) -> list | dict:
        r = await client.get(url, headers={"Accept": "application/json"})
        body = r.text.strip()
        if "no autorizado" in body[:200].lower() or r.status_code in (401, 403):
            return {"error": "El INEGI rechazó el token: revisa INEGI_DENUE_TOKEN "
                             "(se pide gratis en inegi.org.mx/servicios/api_denue.html)."}
        if r.status_code == 429:
            return {"error": "El DENUE limitó las peticiones (429); espera un momento."}
        r.raise_for_status()
        if body.startswith('"'):        # el DENUE a veces manda el JSON dentro de una cadena JSON
            try:
                inner = json.loads(body)
            except ValueError:
                inner = None
            if isinstance(inner, str):
                body = inner.strip()
        if not body or body in ("[]", "null") or body.lower().startswith("no hay resultados"):
            return []
        if not body.startswith(("[", "{")):
            if "captcha" in body.lower() or "bot" in body.lower():
                return {"error": "El sitio del INEGI respondió con una verificación anti-bots en lugar "
                                 "de datos; espera un rato y repite.", "blocked": True}
            return {"error": f"El DENUE respondió algo inesperado: {body[:150]}"}
        data = json.loads(body)
        return data if isinstance(data, list) else []

    async def _places_gmaps(self, query, near, radius_m, box, limit, details, use_cache, max_time=None,
                            queries=None, polygon=None, resume=False) -> dict:
        """Google Maps leído con el navegador, como lo vería una persona. La lista de una búsqueda
        llega como mucho a ~120 lugares, así que si se llena la zona se divide en cuatro y se repite.
        queries: varias búsquedas (sinónimos) que se recorren a la vez; polygon: contorno del estado
        (las zonas que quedan fuera no se buscan)."""
        queries = list(queries or [query])
        res: dict = {}
        circle = None
        if box:
            area = tuple(box)
            center = ((area[0] + area[2]) / 2, (area[1] + area[3]) / 2)
            res["bbox"] = list(box)
        else:
            geo = await self.geocode(near, use_cache)
            if not geo:
                return {"error": f"No encontré «{near}»; escribe ciudad, estado y país "
                                 "(p. ej. \"Aguascalientes, México\") o usa --bbox."}
            center = (geo["lat"], geo["lon"])
            radius = int(radius_m or DEFAULT_PLACES_RADIUS)
            circle = (center, radius)
            area = circle_box(*center, radius)
            res.update(center={"lat": geo["lat"], "lon": geo["lon"], "name": geo.get("name")}, radius_m=radius)
        hl = (self.locale or "es").split("-")[0]
        deadline = time.monotonic() + float(max_time or GMAPS_MAX_SECONDS)
        found: dict[str, dict] = {}
        state = {"searches": 0, "blocked": None, "partial": False, "errors": []}
        ckpt_key = json.dumps(["gmaps", queries, [round(x, 6) for x in area], circle and circle[1],
                               hashlib.sha1(json.dumps(polygon).encode()).hexdigest() if polygon else None, hl])
        ckpt = load_checkpoint(ckpt_key) if resume else None
        prev_searches = 0
        if ckpt:
            found = {p["id"]: p for p in ckpt.get("found", []) if p.get("id")}
            prev_searches = int(ckpt.get("searches") or 0)
            res["resumed"] = True

        def inside(p):
            if polygon:
                return in_polygon(p["lat"], p["lon"], polygon)
            if circle:
                return haversine_m(center[0], center[1], p["lat"], p["lon"]) <= circle[1]
            return area[0] <= p["lat"] <= area[2] and area[1] <= p["lon"] <= area[3]

        browser = await self._get_browser()
        context = await browser.new_context(
            user_agent=USER_AGENT, locale=self.locale, viewport={"width": 1366, "height": 900},
            extra_http_headers={"Accept-Language": self.headers["Accept-Language"]})
        try:
            async def _light(route):
                if route.request.resource_type in ("image", "media", "font"):
                    await route.abort()
                else:
                    await route.continue_()
            await context.route("**/*", _light)
            pages: asyncio.Queue = asyncio.Queue()
            for _ in range(GMAPS_CONCURRENCY):
                pages.put_nowait(await context.new_page())

            async def run(item):
                q, cell_box = item
                page = await pages.get()
                try:
                    return await self._gmaps_search(page, q, cell_box, hl, center, deadline)
                finally:
                    pages.put_nowait(page)

            level = [(q, area) for q in queries]
            if ckpt:
                level = [(q, tuple(b)) for q, b in ckpt["level"]]
            while level:
                todo, rest = [], []
                for i, b in enumerate(level):
                    if state["searches"] >= MAX_GMAPS_SEARCHES or time.monotonic() > deadline:
                        state["partial"] = True
                        rest = level[i:]
                        break
                    state["searches"] += 1
                    todo.append(b)
                outcomes = await asyncio.gather(*(run(b) for b in todo), return_exceptions=True)
                nxt = []
                for (q, b), oc in zip(todo, outcomes):
                    if isinstance(oc, Exception):
                        state["errors"].append(f"{type(oc).__name__}: {str(oc).splitlines()[0] if str(oc) else ''}")
                        continue
                    if oc.get("blocked"):
                        state["blocked"] = oc["blocked"]
                        rest.append((q, b))          # se repetirá al continuar con --resume
                        continue
                    s, w, n, e = b
                    in_cell = 0
                    for p in oc["places"]:
                        if inside(p):
                            found.setdefault(p["id"], p)
                        if s <= p["lat"] <= n and w <= p["lon"] <= e:
                            in_cell += 1
                    width = max(haversine_m(s, w, s, e), haversine_m(s, w, n, w))
                    big = width > GMAPS_MIN_TILE_M * 2
                    # Google rellena la lista con lugares de fuera: solo se divide si la zona en sí está llena,
                    # salvo las zonas muy grandes (un estado), donde con el zoom lejano la lista sale corta
                    if big and ((oc["full"] and in_cell >= GMAPS_SPLIT_MIN)
                                or (width > GMAPS_FORCE_SPLIT_M and in_cell > 0)):
                        mlat, mlon = (s + n) / 2, (w + e) / 2
                        nxt += [(q, c) for c in ((s, w, mlat, mlon), (s, mlon, mlat, e), (mlat, w, n, mlon),
                                                 (mlat, mlon, n, e)) if box_touches_polygon(c, polygon)]
                # punto de control tras cada ronda: si se corta (tope, bloqueo o el proceso muere) se sigue aquí
                save_checkpoint(ckpt_key, {"found": list(found.values()), "level": [[q, list(b)] for q, b in rest + nxt],
                                           "searches": prev_searches + state["searches"]})
                if state["blocked"] or rest:
                    state["partial"] = True
                    break
                level = nxt
            if not state["partial"]:
                drop_checkpoint(ckpt_key)
            places = sorted(found.values(), key=lambda p: p.get("distance_m", 0))
            if details and places and not state["blocked"]:
                await self._gmaps_details(pages, places[:limit], deadline, state)
        finally:
            with contextlib.suppress(Exception):
                await context.close()

        res["places"] = places
        res["searches"] = prev_searches + state["searches"]
        notes = [f"Leí {res['searches']} búsquedas de Google Maps (la lista de cada una llega a ~120; "
                 "las zonas llenas se dividieron en partes)."]
        if len(queries) > 1:
            notes.append("Busqué en Google Maps «" + "», «".join(queries) + "».")
        if state["blocked"]:
            res["blocked"] = True
            if not places:
                return {"error": state["blocked"], "blocked": True}
            notes.append(state["blocked"] + " Se devuelve lo reunido hasta ese momento.")
        if state["partial"]:
            res["partial"] = True
            if not state["blocked"]:
                notes.append("Se alcanzó el tope de búsquedas o de tiempo: puede haber más lugares.")
            notes.append("Repite el mismo comando con --resume para continuar donde se quedó.")
        if state["errors"] and not places:
            return {"error": "Google Maps no respondió: " + "; ".join(state["errors"][:3])}
        if state["errors"]:
            notes.append(f"{len(state['errors'])} búsquedas fallaron.")
        res["warning"] = " ".join(notes)
        return res

    async def _gmaps_search(self, page, query, box, hl, center, deadline) -> dict:
        """Una búsqueda en Google Maps centrada en el rectángulo: {places, full} o {blocked}."""
        s, w, n, e = box
        lat, lon = (s + n) / 2, (w + e) / 2
        width = max(haversine_m(lat, w, lat, e), haversine_m(s, lon, n, lon) * 1.5)
        url = GMAPS_SEARCH_URL.format(q=quote(query), lat=lat, lon=lon, z=gmaps_zoom(width, lat), hl=hl)
        timeout = max(self.timeout, 30) * 1000
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        if "consent.google." in page.url:
            # Aviso de cookies (Europa): se eligen las opciones que menos datos comparten
            for label in ("Rechazar todo", "Reject all"):
                btn = page.get_by_role("button", name=label)
                if await btn.count():
                    await btn.first.click()
                    await page.wait_for_load_state("domcontentloaded")
                    break
        if "/sorry/" in page.url or await page.locator("form#captcha-form, #recaptcha").count():
            return {"blocked": "Google mostró su verificación anti-bots («tráfico inusual»); espera un rato "
                               "(a veces horas) antes de volver a usar Google Maps."}
        feed = page.locator('div[role="feed"]')
        try:
            await feed.wait_for(timeout=15000)
        except Exception:  # noqa: BLE001
            # Un solo resultado abre la ficha directamente; o no hubo resultados
            if await page.locator("h1").count() and _GM_COORDS.search(page.url):
                name = (await page.locator("h1").first.inner_text()).strip()
                p = parse_gmaps_card(name, "", page.url, None, center)
                return {"places": [p] if p else [], "full": False}
            return {"places": [], "full": False}
        last, still, end = -1, 0, False
        while time.monotonic() < deadline:
            n_cards = await page.locator('div[role="feed"] a[href*="/maps/place/"]').count()
            end = bool(await page.get_by_text(re.compile(r"final de la lista|end of the list", re.I)).count())
            if end or n_cards >= 125:
                break
            still = still + 1 if n_cards == last else 0
            if still >= 3:
                break
            last = n_cards
            await feed.evaluate("el => el.scrollBy(0, el.scrollHeight)")
            await page.wait_for_timeout(1000)
        rows = await page.evaluate("""() => Array.from(
            document.querySelectorAll('div[role="feed"] a[href*="/maps/place/"]')).map(a => {
              const c = a.parentElement;
              const w = c && c.querySelector('a[data-value="Sitio web"], a[data-value="Website"], ' +
                                             'a[aria-label^="Sitio web"], a[aria-label^="Visit"]');
              return [a.getAttribute('aria-label') || '', c ? c.innerText : '', a.href, w ? w.href : null];
            })""")
        places = [p for p in (parse_gmaps_card(*r, center=center) for r in rows) if p]
        # Google pone "final de la lista" también cuando corta en ~120: lo que cuenta es el tamaño
        return {"places": places, "full": len(rows) >= GMAPS_LIST_CAP}

    async def _gmaps_details(self, pages, places, deadline, state) -> None:
        """Abre la ficha de cada lugar para la dirección completa, el teléfono y la web."""
        async def one(p):
            if time.monotonic() > deadline or state["blocked"]:
                state["partial"] = True
                return
            page = await pages.get()
            try:
                await page.goto(p["maps_url"], wait_until="domcontentloaded", timeout=max(self.timeout, 30) * 1000)
                if "/sorry/" in page.url:
                    state["blocked"] = "Google mostró su verificación anti-bots al abrir las fichas."
                    return
                await page.locator("h1").first.wait_for(timeout=12000)
                info = await page.evaluate("""() => {
                  const a = (s, at) => { const e = document.querySelector(s); return e ? e.getAttribute(at) : null };
                  return { addr: a('button[data-item-id="address"]', 'aria-label'),
                           phone: a('button[data-item-id^="phone:tel:"]', 'data-item-id'),
                           web: a('a[data-item-id="authority"]', 'href'),
                           plus: a('button[data-item-id="oloc"]', 'aria-label') } }""")
                if info.get("addr"):
                    p["address"] = info["addr"].split(":", 1)[-1].strip()
                if info.get("phone"):
                    p["phone"] = info["phone"].split("tel:", 1)[-1]
                if info.get("web") and (web := _web(info["web"])):
                    p["website"] = web
                if info.get("plus"):
                    p["plus_code"] = info["plus"].split(":", 1)[-1].strip()
            except Exception:  # noqa: BLE001 - una ficha que falla no tumba el resto
                pass
            finally:
                pages.put_nowait(page)
        await asyncio.gather(*(one(p) for p in places))

    async def _places_all(self, query, near, radius_m, box, limit, tag_filters, lang, region, details,
                          use_cache, max_time=None, topic=None, queries=None, polygon=None, state=None,
                          synonyms=True, resume=False) -> dict:
        """Todas las fuentes a la vez (Google Maps, DENUE si hay token, Google Places API si hay
        clave y OpenStreetMap), unidas sin repetidos."""
        jobs = {"gmaps": self._places_gmaps(query, near, radius_m, box, limit, details, use_cache, max_time,
                                            queries, polygon, resume)}
        if os.environ.get("INEGI_DENUE_TOKEN", "").strip():
            jobs["denue"] = self._places_denue(query, near, radius_m, box, use_cache, topic, state, synonyms)
        if os.environ.get("GOOGLE_PLACES_API_KEY", "").strip():
            jobs["google"] = self._places_google(query, near, MAX_PLACES_GOOGLE, radius_m, box, lang, region, use_cache)
        jobs["osm"] = self._places_osm(query, near, MAX_PLACES_OSM, radius_m, box, tag_filters, lang, use_cache)
        outcomes = await asyncio.gather(*jobs.values(), return_exceptions=True)
        names = {"gmaps": "Google Maps", "denue": "DENUE", "google": "Google Places API", "osm": "OpenStreetMap"}
        lists, notes, used, res = [], [], [], {}
        for src, oc in zip(jobs, outcomes):
            if isinstance(oc, Exception):
                notes.append(f"{names[src]} falló ({type(oc).__name__}).")
                continue
            if oc.get("outside_mexico"):
                continue
            if oc.get("error"):
                notes.append(f"{names[src]}: {oc['error']}")
                continue
            for k in ("center", "radius_m", "bbox", "tiles"):
                if oc.get(k) is not None:
                    res.setdefault(k, oc[k])
            if oc.get("partial"):
                res["partial"] = True
            if oc.get("blocked"):
                res["blocked"] = True
            if src == "gmaps" and oc.get("searches"):
                res["searches"] = oc["searches"]
            if src == "gmaps" and oc.get("resumed"):
                res["resumed"] = True
            if src == "gmaps" and (oc.get("partial") or oc.get("blocked")) and oc.get("warning"):
                notes.append(oc["warning"])
            lists.append((src, oc.get("places", [])))
            used.append(src)
            notes.append(f"{names[src]}: {len(oc.get('places', []))}.")
        if not lists:
            return {"error": "Ninguna fuente respondió. " + " ".join(notes)}
        c = res.get("center")
        center = (c["lat"], c["lon"]) if c else (
            ((res["bbox"][0] + res["bbox"][2]) / 2, (res["bbox"][1] + res["bbox"][3]) / 2) if res.get("bbox") else None)
        order = {"gmaps": 0, "google": 1, "denue": 2, "osm": 3}
        res["places"] = merge_places(sorted(lists, key=lambda x: order[x[0]]), center)
        res["sources"] = used
        res["warning"] = ("Resultados por fuente antes de quitar repetidos: " + " ".join(notes) +
                          f" Total sin repetidos: {len(res['places'])}.")
        return res

    async def _places_google(self, query, near, limit, radius_m, box, lang, region, use_cache) -> dict:
        api_key = os.environ.get("GOOGLE_PLACES_API_KEY", "").strip()
        if not api_key:
            return {"error": "Falta GOOGLE_PLACES_API_KEY con una clave de Places API (New)."}
        res: dict = {}
        center = None
        body: dict = {"textQuery": f"{query}, {near}" if near else query, "pageSize": min(limit, 20)}
        if lang:
            body["languageCode"] = lang
        if region:
            body["regionCode"] = region.lower()
        if box:
            s, w, n, e = box
            body["locationRestriction"] = {"rectangle": {"low": {"latitude": s, "longitude": w},
                                                         "high": {"latitude": n, "longitude": e}}}
            res["bbox"] = list(box)
            center = ((s + n) / 2, (w + e) / 2)
        elif radius_m and near:
            geo = await self.geocode(near, use_cache)
            if not geo:
                return {"error": f"No encontré «{near}» para centrar el radio; escribe ciudad, estado y país."}
            center = (geo["lat"], geo["lon"])
            res.update(center={"lat": geo["lat"], "lon": geo["lon"], "name": geo.get("name")},
                       radius_m=int(radius_m))
            body["locationBias"] = {"circle": {"center": {"latitude": center[0], "longitude": center[1]},
                                               "radius": float(radius_m)}}
        hdrs = {"X-Goog-Api-Key": api_key, "Content-Type": "application/json",
                "X-Goog-FieldMask": ",".join(f"places.{f}" for f in GOOGLE_FIELDS) + ",nextPageToken"}
        places: list[dict] = []
        async with self._tool_client() as client:
            for _ in range(3):
                r = await client.post(GOOGLE_PLACES_ENDPOINT, json=body, headers=hdrs)
                if r.status_code in (401, 403):
                    return {"error": "Google rechazó la clave: revisa GOOGLE_PLACES_API_KEY y que "
                                     "\"Places API (New)\" esté activada en tu proyecto con facturación."}
                if r.status_code == 429:
                    return {"error": "Se agotó la cuota de Google Places (429); espera o revisa tu proyecto."}
                if r.status_code == 400:
                    msg = ((r.json() if r.content else {}).get("error") or {}).get("message", "")
                    return {"error": f"Google rechazó la búsqueda (HTTP 400): {msg}".strip()}
                r.raise_for_status()
                data = r.json()
                places += parse_google_places(data, center)
                token = data.get("nextPageToken")
                if len(places) >= limit or not token:
                    break
                body["pageToken"] = token
        res["places"] = places[:limit]
        return res

    async def _check_email_domains(self, places: list[dict], use_cache: bool) -> dict | None:
        """Comprueba en el DNS (registros MX, o A como respaldo) que el dominio de cada correo recibe
        correo; los que no, pasan de emails a emails_invalid. No envía nada ni se conecta al servidor."""
        try:
            import dns.asyncresolver
            import dns.exception
            import dns.resolver
        except ImportError:
            return {"invalid": 0, "warning": "Sin dnspython no se revisó si los dominios de los correos existen "
                                              "(python -m pip install dnspython)."}
        resolver = dns.asyncresolver.Resolver()
        resolver.lifetime = 6
        sem = asyncio.Semaphore(10)

        async def accepts(domain: str) -> bool | None:
            key = "mx:" + domain
            hit = self.cache.get(key) if use_cache else None
            if hit is not None:
                return hit["ok"]
            async with sem:
                ok = await _mail_domain_ok(resolver, domain, dns)
            if ok is not None:
                self.cache.set(key, {"ok": ok})
            return ok

        domains = sorted({e.rsplit("@", 1)[-1].lower() for p in places for e in p.get("emails") or [] if "@" in e})
        verdict = dict(zip(domains, await asyncio.gather(*(accepts(d) for d in domains))))
        invalid = 0
        for p in places:
            bad = [e for e in p.get("emails") or [] if verdict.get(e.rsplit("@", 1)[-1].lower()) is False]
            if bad:
                p["emails"] = [e for e in p["emails"] if e not in bad]
                p["emails_invalid"] = bad
                invalid += len(bad)
                if not p["emails"]:
                    del p["emails"]
        unknown = sum(1 for v in verdict.values() if v is None)
        res = {"invalid": invalid}
        if unknown:
            res["warning"] = f"No se pudo revisar el dominio de {unknown} correo(s) (el DNS no respondió); se dejaron."
        return res

    async def _find_emails(self, places: list[dict], use_cache: bool, topic_name: str | None = None) -> None:
        sem = asyncio.Semaphore(3)

        async def one(p: dict) -> None:
            if not p.get("website"):
                return
            async with sem:
                try:
                    site = await self._site_emails(p["website"], use_cache)
                except Exception as e:  # noqa: BLE001 - un sitio roto no tumba la lista
                    site = {"emails": [], "social": {}, "checked": 0, "error": f"{type(e).__name__}: {e}",
                            "status": "no responde"}
            found, err = site["emails"], site.get("error")
            p["emails"] = list(dict.fromkeys([*(p.get("emails") or []), *found]))
            if not p["emails"]:
                del p["emails"]
            set_social(p, site.get("social") or {})
            p["email_pages_checked"] = site["checked"]
            if site.get("status"):
                p["website_status"] = site["status"]
            spec = find_specialties(site.get("text") or "", topic_name)
            if spec:
                p["specialty"] = list(dict.fromkeys([*(p.get("specialty") or []), *spec]))
            if err and not found and not p.get("emails"):
                p["email_error"] = err

        await asyncio.gather(*(one(p) for p in places))

    async def _site_emails(self, url: str, use_cache: bool) -> dict:
        """Correos, redes sociales y WhatsApp publicados en la web de un negocio: la página indicada y,
        si no hay correo, hasta 3 páginas de contacto del mismo sitio. Respeta robots.txt y el filtro
        anti-SSRF; sin navegador. Devuelve {emails, social, checked, error, status, text}: status dice
        si la web funciona y text es un extracto del texto visible (para la especialidad)."""
        key = "contacts2:" + dedupe_key(url)
        if use_cache and (hit := self.cache.get(key)) is not None:
            return hit
        queue, checked, err, status = [url], 0, None, None
        found: dict[str, None] = {}
        social: dict = {}
        texts: list[str] = []
        i = 0
        while i < len(queue) and i < MAX_EMAIL_PAGES:
            u = queue[i]
            i += 1
            rules = await self.robots(u)
            if not rules.can_fetch(u):
                err = err or "robots.txt no permite leer esa página"
                if i == 1:
                    status = ("sin revisar (dirección interna)" if await self.blocked_reason(u) else
                              "no responde" if rules.status == "unreachable" else "sin revisar (robots.txt)")
                continue
            r = await self.fetch_http(u)
            checked += 1
            if i == 1:
                status = ("sin revisar (dirección interna)" if r.blocked_private else
                          website_status(u, r.final_url, r.status, r.text if r.kind == "html" else None, r.error))
            if r.error or r.kind != "html" or not r.text:
                err = err or (r.error or f"la página no es HTML ({r.kind})")
                continue
            texts.append(BeautifulSoup(r.text, "lxml").get_text(" ", strip=True)[:20_000])
            for e in extract_emails(r.text):
                found[e] = None
            for k, v in extract_social(r.text, r.final_url or u).items():
                social.setdefault(k, v)
            if found:
                break
            if i == 1:
                base = r.final_url or u
                queue += [c for c in contact_links(r.text, base) if same_site(c, base)]
        res = {"emails": list(found)[:MAX_EMAILS_PER_PLACE], "social": social, "checked": checked, "error": err,
               "status": status, "text": " ".join(texts)[:40_000]}
        if use_cache:
            self.cache.set(key, res)
        return res
