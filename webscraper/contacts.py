"""Datos de contacto de los negocios: correos, redes, WhatsApp, especialidad, estado de la web,
teléfono y dirección.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, unquote, urljoin, urlparse

from .util import _fold, _soup, extract_links, in_mexico


MAX_EMAIL_PAGES = 4             # web del negocio + hasta 3 páginas de contacto del mismo sitio
MAX_EMAILS_PER_PLACE = 10

# ---------- Correos publicados en la web del negocio ----------
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})*\.[A-Za-z]{2,24}")
_EMAIL_JUNK_TLD = re.compile(r"\.(png|jpe?g|gif|svg|webp|avif|css|js)$", re.I)
_EMAIL_JUNK_DOMAINS = ("example.com", "example.org", "domain.com", "email.com", "sentry.io",
                       "wixpress.com", "sentry-next.wixpress.com", "yourdomain.com", "tudominio.com")
_CONTACT_PATH = re.compile(r"contact|contacto|contactanos|contactenos|escribenos")
_ABOUT_PATH = re.compile(r"nosotros|about|acerca|quienes|empresa|aviso|privacidad|privacy|impressum|legal")


def _valid_email(addr: str) -> str | None:
    addr = addr.strip().strip(".").lower()
    if not _EMAIL.fullmatch(addr) or _EMAIL_JUNK_TLD.search(addr):
        return None
    domain = addr.rsplit("@", 1)[1]
    if any(domain == d or domain.endswith("." + d) for d in _EMAIL_JUNK_DOMAINS):
        return None
    return addr


def extract_emails(html: str) -> list[str]:
    """Correos publicados en una página: enlaces mailto: y texto visible (no scripts ni estilos)."""
    soup = _soup(html)
    found: dict[str, None] = {}
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.lower().startswith("mailto:"):
            for part in unquote(href[7:]).split("?")[0].split(","):
                if (e := _valid_email(part)):
                    found[e] = None
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    for m in _EMAIL.finditer(soup.get_text(" ")):
        if (e := _valid_email(m.group(0))):
            found[e] = None
    return list(found)[:MAX_EMAILS_PER_PLACE]


def contact_links(html: str, base_url: str, limit: int = MAX_EMAIL_PAGES - 1) -> list[str]:
    """Hasta `limit` páginas del mismo sitio con pinta de contacto (primero) o de 'nosotros'."""
    internal, _ = extract_links(html, base_url)
    scored = []
    for u in internal:
        path = _fold(unquote(urlparse(u).path))
        if _CONTACT_PATH.search(path):
            scored.append((0, len(u), u))
        elif _ABOUT_PATH.search(path):
            scored.append((1, len(u), u))
    return [u for _, _, u in sorted(scored)[:limit]]


_SOCIAL_HOSTS = (("facebook", ("facebook.com", "fb.com", "fb.me")), ("instagram", ("instagram.com",)),
                 ("tiktok", ("tiktok.com",)), ("x", ("twitter.com", "x.com")), ("linkedin", ("linkedin.com",)),
                 ("youtube", ("youtube.com", "youtu.be")))
_SOCIAL_SKIP = re.compile(r"^/(sharer|share|intent|dialog|plugins|tr|login|hashtag|search|embed|home\.php|"
                          r"policies|privacy|legal|help|about)\b", re.I)
# Segmentos que no son perfiles y cuentas de las plataformas que traen las plantillas de sitios web
_SOCIAL_RESERVED = {"explore", "p", "reel", "reels", "stories", "accounts", "intent", "share", "i", "home",
                    "hashtag", "search", "tag", "tags", "watch", "embed", "events", "photo", "photos", "video",
                    "videos", "sharer", "dialog", "plugins", "tr", "login", "signup", "help", "about", "legal",
                    "privacy", "policies", "settings", "music", "discover", "feed", "jobs", "notifications"}
_SOCIAL_PLATFORM_ACCOUNTS = {"wordpress", "wix", "squarespace", "godaddy", "elementor", "shopify", "hostgator",
                             "envato", "themeforest", "joomla", "weebly", "webflow", "hostinger", "jimdo",
                             "facebook", "instagram", "twitter", "youtube", "tiktok", "linkedin", "meta"}
_WA_HOSTS = ("wa.me", "api.whatsapp.com", "web.whatsapp.com", "whatsapp.com", "wa.link")


def _host(url: str) -> str:
    h = (urlparse(url).hostname or "").lower()
    for pre in ("www.", "m.", "mobile.", "web.", "es-la.", "es.", "mx."):
        if h.startswith(pre) and h.count(".") > 1:
            h = h[len(pre):]
    return h


def social_network(url: str | None) -> str | None:
    """"facebook", "instagram", "tiktok", "x", "linkedin" o "youtube" si la URL es de esa red."""
    h = _host(url or "")
    for name, hosts in _SOCIAL_HOSTS:
        if any(h == d or h.endswith("." + d) for d in hosts):
            return name
    return None


def whatsapp_number(url: str | None) -> str | None:
    """Número de un enlace de WhatsApp (wa.me/52449..., api.whatsapp.com/send?phone=...) como +52449..."""
    u = urlparse(url or "")
    if _host(url or "") not in _WA_HOSTS:
        return None
    raw = parse_qs(u.query).get("phone", [""])[0] or u.path.strip("/").split("/")[0]
    digits = re.sub(r"\D", "", unquote(raw))
    if len(digits) == 10:          # número mexicano sin lada internacional
        digits = "52" + digits
    if len(digits) == 13 and digits.startswith("521"):
        digits = "52" + digits[3:]
    return "+" + digits if 10 <= len(digits) <= 15 else None


def extract_social(html: str, base_url: str) -> dict:
    """Perfiles en redes sociales y WhatsApp enlazados en una página: {"facebook": url, ..., "whatsapp": "+52..."}.
    Se ignoran los botones de compartir y las páginas genéricas de cada red."""
    out: dict = {}
    for a in _soup(html).find_all("a", href=True):
        href = urljoin(base_url, a["href"].strip())
        if not href.lower().startswith(("http://", "https://")):
            continue
        if (wa := whatsapp_number(href)):
            out.setdefault("whatsapp", wa)
            continue
        net = social_network(href)
        u = urlparse(href)
        if not net or net in out or _SOCIAL_SKIP.match(u.path):
            continue
        if (path := _social_profile_path(net, u)):
            out[net] = f"https://{_host(href) if net != 'youtube' else 'youtube.com'}{path}"
    return out


def _social_profile_path(net: str, u) -> str | None:
    """Ruta del perfil (no de una publicación, video o etiqueta), o None."""
    segs = [x for x in u.path.split("/") if x]
    if not segs:
        return None
    first = segs[0].lower()
    if net == "facebook":
        if first == "profile.php":
            pid = parse_qs(u.query).get("id", [""])[0]
            return f"/profile.php?id={pid}" if pid.isdigit() else None
        if first in ("pages", "groups", "people") and len(segs) >= 2:
            return "/" + "/".join(segs[:3])
    elif net == "youtube":
        if first.startswith("@"):
            return "/" + segs[0]
        if first in ("c", "channel", "user") and len(segs) >= 2:
            return f"/{first}/{segs[1]}"
        return None
    elif net == "linkedin":
        return f"/{first}/{segs[1]}" if first in ("company", "in", "school") and len(segs) >= 2 else None
    if first in _SOCIAL_RESERVED or first.lstrip("@") in _SOCIAL_PLATFORM_ACCOUNTS or "." in first.strip("."):
        return None if not (net == "instagram" and "." in first) else "/" + segs[0]
    return "/" + segs[0]


_FREE_MAIL = {"gmail.com", "googlemail.com", "hotmail.com", "hotmail.es", "outlook.com", "outlook.es", "live.com",
              "live.com.mx", "yahoo.com", "yahoo.com.mx", "yahoo.es", "icloud.com", "me.com", "aol.com",
              "prodigy.net.mx", "msn.com", "protonmail.com", "proton.me", "gmx.com", "zoho.com"}
_GENERIC_MAIL = {"info", "informes", "informacion", "contacto", "contact", "contactanos", "hola", "hello", "ventas",
                 "sales", "admin", "administracion", "recepcion", "atencion", "atencionaclientes", "clientes",
                 "oficina", "despacho", "notaria", "facturacion", "facturas", "citas", "soporte", "servicio",
                 "servicios", "office", "mail", "correo", "general", "comercial", "asesoria", "consultas",
                 "juridico", "legal", "abogados", "gerencia", "direccion", "rh", "webmaster", "noreply"}


async def _mail_domain_ok(resolver, domain: str, dns) -> bool | None:
    """True si el dominio tiene MX (o, sin MX, una dirección A: RFC 5321); False si no existe, no tiene
    ninguno de los dos o declara que no recibe correo (MX nulo); None si el DNS no respondió."""
    try:
        ans = await resolver.resolve(domain, "MX")
        return any(str(r.exchange).rstrip(".") for r in ans)
    except dns.resolver.NXDOMAIN:
        return False
    except (dns.resolver.NoAnswer, dns.resolver.NoNameservers):
        pass
    except (dns.exception.Timeout, dns.exception.DNSException):
        return None
    try:
        await resolver.resolve(domain, "A")
        return True
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return False
    except dns.exception.DNSException:
        return None


def email_type(email: str) -> str:
    """"genérico" (info@, contacto@…), "personal" (cuenta de una persona en Gmail, Hotmail…) o "empresa"
    (nombre en el dominio propio del negocio)."""
    local, _, domain = (email or "").lower().partition("@")
    word = re.sub(r"[^a-z]", "", _fold(local))
    if word in _GENERIC_MAIL or any(word.startswith(g) and len(g) >= 5 for g in _GENERIC_MAIL):
        return "genérico"
    return "personal" if domain in _FREE_MAIL else "empresa"


# Especialidades por giro: etiqueta -> raíces que la delatan en el nombre, la categoría o la web
# (una raíz que termina en espacio tiene que ser la palabra completa: «fiscal » no es «fiscalía»).
SPECIALTIES: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "abogados": (
        ("penal", ("penal", "penalista", "criminal", "delitos", "juicios orales")),
        ("familiar", ("familiar", "divorcio", "pension alimenticia", "custodia", "patria potestad")),
        ("laboral", ("laboral", "laborista", "despido", "imss", "seguridad social")),
        ("fiscal", ("fiscal ", "fiscales ", "fiscalista", "tributari", "impuestos")),
        ("mercantil", ("mercantil", "cobranza", "pagare")),
        ("civil", ("civil", "arrendamiento", "sucesion", "testamento", "intestado", "juicio sucesorio")),
        ("amparo", ("amparo", "constitucional")),
        ("migratorio", ("migratori", "migracion", "visas", "inmigracion")),
        ("agrario", ("agrari", "ejidal", "ejido")),
        ("administrativo", ("administrativo", "contencioso administrativo")),
        ("corporativo", ("derecho corporativo", "corporativo empresarial", "empresarial", "societari")),
        ("inmobiliario", ("inmobiliari", "bienes raices", "escrituracion")),
        ("propiedad intelectual", ("propiedad intelectual", "marcas", "patentes", "derechos de autor"))),
    "dentistas": (
        ("ortodoncia", ("ortodonci", "brackets", "alineadores")),
        ("endodoncia", ("endodonci", "tratamiento de conductos")),
        ("implantes", ("implante", "implantologi")),
        ("odontopediatría", ("odontopediatr", "dentista infantil", "odontologia infantil")),
        ("periodoncia", ("periodonci",)),
        ("estética dental", ("blanqueamiento", "carillas", "diseno de sonrisa", "estetica dental")),
        ("cirugía maxilofacial", ("maxilofacial",))),
    "médicos": (
        ("pediatría", ("pediatr",)), ("ginecología", ("ginecolog", "obstetri")),
        ("medicina general", ("medicina general", "medico general")), ("cardiología", ("cardiolog",)),
        ("dermatología", ("dermatolog",)), ("traumatología", ("traumatolog", "ortopedi")),
        ("oftalmología", ("oftalmolog",)), ("otorrinolaringología", ("otorrino",)),
        ("psiquiatría", ("psiquiatr",)), ("urología", ("urolog",)), ("neurología", ("neurolog",)),
        ("gastroenterología", ("gastroenterolog",)), ("medicina interna", ("medicina interna", "internista")),
        ("nutrición", ("nutriolog", "nutricion")), ("cirugía general", ("cirugia general", "cirujano general")),
        ("endocrinología", ("endocrinolog",)), ("oncología", ("oncolog",))),
    "contadores": (
        ("fiscal", ("fiscal ", "fiscales ", "impuestos", "declaraciones")), ("auditoría", ("auditor",)),
        ("nóminas", ("nomina",)), ("contabilidad electrónica", ("contabilidad electronica", "facturacion"))),
    "psicólogos": (
        ("infantil", ("infantil", "ninos", "adolescente")), ("pareja", ("pareja", "terapia familiar")),
        ("clínica", ("clinica", "ansiedad", "depresion")), ("neuropsicología", ("neuropsicolog",)),
        ("tanatología", ("tanatolog", "duelo"))),
}


def find_specialties(text: str, topic_name: str | None) -> list[str]:
    """Especialidades del giro que aparecen en un texto (nombre, categoría o página web)."""
    table = SPECIALTIES.get(topic_name or "")
    if not table or not text:
        return []
    f = " " + " ".join(re.findall(r"[a-z0-9]+", _fold(text))) + " "
    return [label for label, roots in table if any(f" {r}" in f for r in roots)]


_PARKED = ("domain is for sale", "domain may be for sale", "this domain is available", "buy this domain",
           "dominio esta a la venta", "este dominio esta en venta", "dominio en venta", "hugedomains",
           "sedoparking", "parkingcrew", "afternic", "bodis com", "domain has expired", "dominio ha expirado",
           "dominio ha caducado", "this domain has been registered", "domain name is parked", "parked free")


def _site_domain(host: str) -> str:
    """Dominio registrable aproximado: «www.despacho.com.mx» -> «despacho.com.mx»."""
    parts = (host or "").lower().removeprefix("www.").split(".")
    if len(parts) >= 3 and parts[-2] in ("com", "org", "net", "gob", "edu", "co", "gov", "ac"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def website_status(url: str, final_url: str | None, status: int | None, text: str | None,
                   error: str | None) -> str:
    """"ok", "no responde", "error 404", "a la venta" (dominio estacionado o vencido) o
    "redirige a otro sitio: host"."""
    if error and not status:
        return "no responde"
    if status and status >= 400:
        return f"error {status}"
    f = " ".join(re.findall(r"[a-z0-9]+", _fold((text or "")[:200_000])))
    if any(m in f for m in _PARKED):
        return "a la venta"
    a, b = _host(url), _host(final_url or url)
    da, db = _site_domain(a), _site_domain(b)
    if a and b and da != db and da.split(".")[0] != db.split(".")[0]:      # .mx -> .com.mx es el mismo
        return "redirige a otro sitio: " + b.removeprefix("www.")
    return "ok"


def contact_score(p: dict) -> int:
    """0 a 5: cuántas vías de contacto tiene (teléfono, WhatsApp, correo, web, redes)."""
    return sum((bool(p.get("phone") or p.get("phone_e164")), bool(p.get("whatsapp")), bool(p.get("emails")),
                bool(p.get("website")), bool(p.get("facebook") or p.get("instagram") or p.get("social"))))


def set_social(p: dict, found: dict) -> None:
    """Pone las redes en el lugar: facebook, instagram y whatsapp en su columna; las demás en social."""
    for k, v in found.items():
        if k in ("facebook", "instagram", "whatsapp"):
            p.setdefault(k, v)
        elif v not in (p.get("social") or []):
            p["social"] = [*(p.get("social") or []), v]


def mx_phone(phone: str | None) -> str | None:
    """Primer teléfono mexicano de un texto en formato internacional: "449 123 4567" -> "+524491234567"."""
    first = re.split(r"[,;/]|\sy\s|\so\s|\bext\b|\bx\b", phone or "", maxsplit=1)[0]
    d = re.sub(r"\D", "", first)
    if d.startswith("00"):
        d = d[2:]
    if len(d) == 13 and d.startswith("521"):
        d = "52" + d[3:]
    if len(d) == 13 and d[:3] in ("044", "045"):
        d = "52" + d[3:]
    if len(d) == 12 and d.startswith("52"):
        return "+" + d
    if len(d) == 10:
        return "+52" + d
    return None


_ADDR_CP = re.compile(r"(?:C\.?\s?P\.?\s*)?\b(\d{5})\b")
_ADDR_COLONIA = re.compile(r"\b(?:Col\.?|Colonia|Fracc\.?|Fraccionamiento|Barrio|Bo\.|Residencial|Unidad Hab\.?)"
                           r"\s+([^,]+)", re.I)
_ADDR_CITY = re.compile(r"\b\d{5}\s+([^,\d][^,]*)")


def address_parts(address: str | None) -> dict:
    """Colonia, código postal y municipio que se puedan leer de una dirección mexicana."""
    a = address or ""
    out = {}
    if (m := _ADDR_COLONIA.search(a)):
        out["colonia"] = " ".join(m.group(1).split()).strip(" .")
    if (m := _ADDR_CP.search(a)):
        out["cp"] = m.group(1)
    if (m := _ADDR_CITY.search(a)):
        out["municipio"] = " ".join(m.group(1).split()).strip(" .")
    return out


def tidy_place(p: dict) -> dict:
    """Completa campos ordenados: teléfono +52, colonia, CP y municipio desde la dirección, y pasa a su
    columna una "web" que en realidad es una red social (muchos negocios solo tienen Facebook)."""
    web = p.get("website")
    if web and (net := social_network(web)):
        set_social(p, {net: web})
        p.pop("website", None)
    if web and (wa := whatsapp_number(web)):
        p.setdefault("whatsapp", wa)
        p.pop("website", None)
    if p.get("lat") is not None and in_mexico(p["lat"], p["lon"]):
        if p.get("phone") and (e164 := mx_phone(p["phone"])):
            p["phone_e164"] = e164
        for k, v in address_parts(p.get("address")).items():
            if not p.get(k):
                p[k] = v
    return p
