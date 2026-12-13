"""Listas de lugares: lectura, comparación y exportación a CSV/JSONL/XLSX/HTML/VCF."""

from __future__ import annotations

import json
import re
from pathlib import Path

from .places import PLACES_CSV_COLUMNS, same_place


# --------------------------------------------------------------- comparar con una lista anterior

def load_places_file(path: str) -> list[dict]:
    """Lee una lista guardada antes con --out (.csv o .jsonl)."""
    import csv

    p = Path(path)
    ext = p.suffix.lower()
    if ext == ".jsonl":
        rows = [json.loads(line) for line in p.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    elif ext == ".csv":
        with p.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
    else:
        raise ValueError("--compare debe ser un .csv o .jsonl guardado antes con --out")
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        try:
            r["lat"], r["lon"] = float(r.get("lat")), float(r.get("lon"))
        except (TypeError, ValueError):
            r["lat"] = r["lon"] = None
        for k in ("sources", "emails", "social", "other_names"):        # listas guardadas como "a; b"
            if isinstance(r.get(k), str):
                r[k] = [x.strip() for x in r[k].split(";") if x.strip()]
        if isinstance(r.get("id"), str) and ";" in r["id"]:       # varias fuentes: todos sus ids
            r["ids"] = [x.strip() for x in r["id"].split(";") if x.strip()]
            r["id"] = r["ids"][0]
        out.append(r)
    return out


def compare_places(current: list[dict], previous: list[dict]) -> list[dict]:
    """Marca cada lugar actual con change="nuevo" o "sin cambio" según aparezca en la lista anterior
    (mismo id o mismo negocio según same_place). Devuelve los anteriores que ya no aparecen."""
    prev_ids: dict[str, int] = {}
    grid: dict[tuple[int, int], list[int]] = {}
    for i, q in enumerate(previous):
        for pid in [q.get("id"), *(q.get("ids") or [])]:
            if pid:
                prev_ids[str(pid)] = i
        if q.get("lat") is not None:
            grid.setdefault((int(q["lat"] // 0.005), int(q["lon"] // 0.005)), []).append(i)
    matched: set[int] = set()
    for p in current:
        hit = next((prev_ids[i] for i in [p.get("id"), *(p.get("ids") or [])] if i and i in prev_ids), None)
        if hit is None and p.get("lat") is not None:
            ci, cj = int(p["lat"] // 0.005), int(p["lon"] // 0.005)
            hit = next((i for di in (-1, 0, 1) for dj in (-1, 0, 1) for i in grid.get((ci + di, cj + dj), ())
                        if i not in matched and same_place(previous[i], p)), None)
        if hit is None:
            p["change"] = "nuevo"
        else:
            p["change"] = "sin cambio"
            matched.add(hit)
    return [{**q, "change": "ya no aparece"} for i, q in enumerate(previous) if i not in matched]


# --------------------------------------------------------------- archivos de salida

def _cell(v) -> str:
    return "; ".join(str(x) for x in v) if isinstance(v, list) else ("" if v is None else v)


def _csv_safe(v):
    """Evita que Excel ejecute como fórmula un nombre que empieza con = o @ (o +/- sin ser número)."""
    if isinstance(v, str) and v and (v[0] in "=@\t\r" or (v[0] in "+-" and not re.match(r"^[+-][\d\s().]+$", v))):
        return "'" + v
    return v


_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def _xlsx_col(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _write_xlsx(places: list[dict], path: Path, columns: tuple[str, ...]) -> None:
    """Excel mínimo (sin dependencias): una hoja, encabezado en negritas, fila fija y autofiltro."""
    import zipfile
    from xml.sax.saxutils import escape

    def cell(ref, v, style=0):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            text = escape(_XML_BAD.sub("", str(_cell(v)))[:32767])
            return (f'<c r="{ref}" t="inlineStr"{f" s={chr(34)}{style}{chr(34)}" if style else ""}>'
                    f'<is><t xml:space="preserve">{text}</t></is></c>')
        return f'<c r="{ref}"><v>{v}</v></c>'

    rows = ["<row r=\"1\">" + "".join(cell(f"{_xlsx_col(j + 1)}1", c, 1) for j, c in enumerate(columns)) + "</row>"]
    for i, pl in enumerate(places, start=2):
        rows.append(f'<row r="{i}">' + "".join(
            cell(f"{_xlsx_col(j + 1)}{i}", pl.get(c)) for j, c in enumerate(columns) if pl.get(c) not in (None, "", []))
            + "</row>")
    widths = {"name": 40, "category": 28, "address": 50, "colonia": 24, "municipio": 18, "website": 32,
              "emails": 32, "facebook": 32, "instagram": 32, "social": 32, "maps_url": 30, "opening_hours": 30,
              "legal_name": 30, "phone": 16, "phone_e164": 16, "whatsapp": 16, "sources": 14, "change": 14}
    cols = "".join(f'<col min="{j + 1}" max="{j + 1}" width="{widths.get(c, 11)}" customWidth="1"/>'
                   for j, c in enumerate(columns))
    last = f"{_xlsx_col(len(columns))}{len(places) + 1}"
    sheet = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
             '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
             '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" '
             'state="frozen"/></sheetView></sheetViews>'
             f'<cols>{cols}</cols><sheetData>{"".join(rows)}</sheetData><autoFilter ref="A1:{last}"/></worksheet>')
    ns = "http://schemas.openxmlformats.org"
    files = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Types xmlns="{ns}/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/styles.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>'),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{ns}/package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{ns}/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/></Relationships>'),
        "xl/workbook.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<workbook xmlns="{ns}/spreadsheetml/2006/main" xmlns:r="{ns}/officeDocument/2006/relationships">'
            '<sheets><sheet name="Lugares" sheetId="1" r:id="rId1"/></sheets>'
            '<definedNames><definedName name="_xlnm._FilterDatabase" localSheetId="0" hidden="1">'
            f'Lugares!$A$1:${_xlsx_col(len(columns))}${len(places) + 1}</definedName></definedNames></workbook>'),
        "xl/_rels/workbook.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{ns}/package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{ns}/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/>'
            f'<Relationship Id="rId2" Type="{ns}/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            '</Relationships>'),
        "xl/styles.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<styleSheet xmlns="{ns}/spreadsheetml/2006/main">'
            '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
            '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
            '<fills count="2"><fill><patternFill patternType="none"/></fill>'
            '<fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
            '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
            '</styleSheet>'),
        "xl/worksheets/sheet1.xml": sheet,
    }
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)


_MAP_HTML = """<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
 integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin="">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
 integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin=""></script>
<style>html,body,#map{height:100%;margin:0;font:14px system-ui,sans-serif}
#box{position:absolute;z-index:1000;top:10px;right:10px;background:#fff;padding:8px 10px;border-radius:6px;
box-shadow:0 1px 4px #0004;max-width:260px}#box h1{font-size:15px;margin:0 0 6px}
.k{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:5px}
.popup b{font-size:14px}.popup div{margin-top:2px}</style></head>
<body><div id="map"></div><div id="box"><h1 id="t"></h1><div id="legend"></div></div>
<script id="data" type="application/json">__DATA__</script>
<script>
const D = JSON.parse(document.getElementById('data').textContent);
document.getElementById('t').textContent = D.title;
const COLORS = {both: '#1a9850', gmaps: '#d73027', denue: '#4575b4', other: '#f39c12', nuevo: '#8e44ad'};
const LABELS = {both: 'Google Maps y DENUE', gmaps: 'Solo Google Maps', denue: 'Solo DENUE', other: 'Otra fuente',
                nuevo: 'Nuevo desde la lista anterior'};
function kind(p) {
  if (p.change === 'nuevo') return 'nuevo';
  const s = [].concat(p.sources || [D.provider]);
  if (s.includes('gmaps') && s.includes('denue')) return 'both';
  if (s.includes('gmaps') || s.includes('google')) return 'gmaps';
  if (s.includes('denue')) return 'denue';
  return 'other';
}
const OK = typeof L !== 'undefined';
const map = OK ? L.map('map', {preferCanvas: true}) : null;
if (!OK) document.getElementById('map').textContent =
  'No se pudo cargar el mapa: necesita conexión a internet (Leaflet y los mosaicos de OpenStreetMap).';
// tile.openstreetmap.org exige un Referer válido y bloquea (403) las páginas abiertas como archivo
// (file://), así que en ese caso se usan los mosaicos de CARTO, hechos con los mismos datos de OSM.
const OSM_ATTR = '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>';
if (OK) {
  if (/^https?:$/.test(location.protocol))
    L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {maxZoom: 19, attribution: OSM_ATTR}).addTo(map);
  else
    L.tileLayer('https://{s}.basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}{r}.png', {maxZoom: 20,
      subdomains: 'abcd', attribution: OSM_ATTR + ' &copy; <a href="https://carto.com/attributions">CARTO</a>'}).addTo(map);
}
function line(parent, text, href) {
  if (!text) return;
  const d = document.createElement('div');
  if (href && /^https?:\\/\\//i.test(href)) {
    const a = document.createElement('a'); a.href = href; a.target = '_blank'; a.rel = 'noopener noreferrer';
    a.textContent = text; d.appendChild(a);
  } else d.textContent = text;
  parent.appendChild(d);
}
const counts = {}, pts = [];
for (const p of D.places) {
  if (typeof p.lat !== 'number' || typeof p.lon !== 'number') continue;
  const k = kind(p); counts[k] = (counts[k] || 0) + 1; pts.push([p.lat, p.lon]);
  if (!OK) continue;
  const el = document.createElement('div'); el.className = 'popup';
  const b = document.createElement('b'); b.textContent = p.name || ''; el.appendChild(b);
  line(el, p.category); line(el, p.address); line(el, p.phone);
  line(el, p.whatsapp ? 'WhatsApp ' + p.whatsapp : '', p.whatsapp ? 'https://wa.me/' + p.whatsapp.replace(/\\D/g, '') : '');
  line(el, p.website, p.website); line(el, [].concat(p.emails || []).join(', '));
  line(el, p.facebook ? 'Facebook' : '', p.facebook); line(el, p.instagram ? 'Instagram' : '', p.instagram);
  line(el, 'Ver en el mapa', p.maps_url);
  line(el, 'Fuentes: ' + [].concat(p.sources || [D.provider]).join(', '));
  L.circleMarker([p.lat, p.lon], {radius: 6, weight: 1, color: '#fff', fillColor: COLORS[k], fillOpacity: .9})
    .bindPopup(el).addTo(map);
}
if (OK) { if (pts.length) map.fitBounds(pts, {padding: [20, 20]}); else map.setView([23.6, -102.5], 5); }
const lg = document.getElementById('legend');
for (const k of Object.keys(LABELS)) if (counts[k]) {
  const d = document.createElement('div'), s = document.createElement('span');
  s.className = 'k'; s.style.background = COLORS[k]; d.appendChild(s);
  d.appendChild(document.createTextNode(LABELS[k] + ': ' + counts[k])); lg.appendChild(d);
}
</script></body></html>
"""


def _write_map(places: list[dict], path: Path, title: str, provider: str | None) -> None:
    """Mapa HTML con Leaflet: un punto por lugar, con color según la fuente y ficha al hacer clic.
    Los datos van como JSON y se pintan con textContent (sin HTML de terceros)."""
    keep = ("name", "category", "address", "phone", "whatsapp", "website", "emails", "facebook", "instagram",
            "maps_url", "sources", "lat", "lon", "change")
    data = {"title": title, "provider": provider,
            "places": [{k: pl[k] for k in keep if pl.get(k) not in (None, "", [])} for pl in places]}
    blob = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    from html import escape as _esc
    head, tail = _MAP_HTML.split("__DATA__")
    path.write_text(head.replace("__TITLE__", _esc(title)) + blob + tail, encoding="utf-8")


PLACES_OUT_EXTS = (".csv", ".jsonl", ".xlsx", ".html", ".vcf")


def _vcard_text(v) -> str:
    v = "; ".join(map(str, v)) if isinstance(v, (list, tuple)) else str(v)
    v = re.sub(r"[\r\n]+", " ", v)
    return v.replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;")


def _vcard_fold(line: str) -> str:
    """Corta en líneas de 75 octetos como pide el estándar (sin partir caracteres UTF-8)."""
    out, cur, size = [], "", 0
    for ch in line:
        n = len(ch.encode("utf-8"))
        if size + n > 75:
            out.append(cur)
            cur, size = " ", 1
        cur += ch
        size += n
    out.append(cur)
    return "\r\n".join(out)


def _write_vcf(places: list[dict], path: Path) -> None:
    """Una tarjeta vCard 3.0 por negocio, para importar en los contactos del celular o de un CRM."""
    cards = []
    for p in places:
        if p.get("change") == "ya no aparece" or not p.get("name"):
            continue
        lines = ["BEGIN:VCARD", "VERSION:3.0", "FN:" + _vcard_text(p["name"]), "ORG:" + _vcard_text(p["name"])]
        tel = p.get("phone_e164") or p.get("phone")
        if tel:
            lines.append("TEL;TYPE=WORK,VOICE:" + _vcard_text(tel))
        if p.get("whatsapp") and p["whatsapp"] != tel:
            lines.append("TEL;TYPE=CELL:" + _vcard_text(p["whatsapp"]))
        for e in p.get("emails") or []:
            lines.append("EMAIL;TYPE=INTERNET,WORK:" + _vcard_text(e))
        for u in [p.get("website"), p.get("facebook"), p.get("instagram"), *(p.get("social") or [])]:
            if u:
                lines.append("URL:" + _vcard_text(u))
        if p.get("address"):
            lines.append("ADR;TYPE=WORK:;;" + ";".join(_vcard_text(p.get(k) or "") for k in ("address", "municipio"))
                         + ";;" + _vcard_text(p.get("cp") or "") + ";")
        if p.get("lat") is not None and p.get("lon") is not None:
            lines.append(f"GEO:{p['lat']};{p['lon']}")
        note = " · ".join(x for x in (p.get("category"), ", ".join(p.get("specialty") or []),
                                       "Fuente: " + ", ".join(p.get("sources") or []) if p.get("sources") else "")
                          if x)
        if note:
            lines.append("NOTE:" + _vcard_text(note))
        lines.append("END:VCARD")
        cards.append("\r\n".join(_vcard_fold(x) for x in lines))
    path.write_text("\r\n".join(cards) + ("\r\n" if cards else ""), encoding="utf-8", newline="")


def write_places_file(places: list[dict], path: str, title: str = "Lugares", provider: str | None = None) -> str:
    """Guarda los lugares en .csv (UTF-8 con BOM, para Excel), .jsonl, .xlsx (Excel), .html (mapa) o
    .vcf (contactos).
    Devuelve la ruta absoluta."""
    import csv

    p = Path(path)
    ext = p.suffix.lower()
    if ext not in PLACES_OUT_EXTS:
        raise ValueError("--out debe terminar en .csv, .jsonl, .xlsx, .html o .vcf")
    p.parent.mkdir(parents=True, exist_ok=True)
    columns = tuple(c for c in PLACES_CSV_COLUMNS
                    if c not in ("relevant", "change") or any(c in pl for pl in places))
    if ext == ".jsonl":
        with p.open("w", encoding="utf-8", newline="\n") as f:
            for place in places:
                f.write(json.dumps(place, ensure_ascii=False) + "\n")
    elif ext == ".xlsx":
        _write_xlsx(places, p, columns)
    elif ext == ".html":
        _write_map(places, p, title, provider)
    elif ext == ".vcf":
        _write_vcf(places, p)
    else:
        with p.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(columns)
            for place in places:
                w.writerow([_csv_safe(_cell(place.get("ids") or place.get("id") if c == "id" else place.get(c)))
                            for c in columns])
    return str(p.resolve())
