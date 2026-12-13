from conftest import LONG, page
from scraper import classify, decode_body, html_to_markdown, looks_blocked, paginate


def test_decode_latin1_from_meta():
    raw = '<html><head><meta charset="iso-8859-1"></head><body>Público año</body></html>'.encode("latin-1")
    assert "Público año" in decode_body(raw, "text/html")


def test_decode_header_wins_and_utf8_default():
    assert decode_body("ñ".encode("utf-8"), "text/html") == "ñ"
    assert decode_body("ñ".encode("cp1252"), "text/html; charset=windows-1252") == "ñ"
    assert decode_body("\ufeffhola".encode("utf-8"), "") == "hola"


def test_classify():
    assert classify("application/pdf", b"") == "pdf"
    assert classify("", b"%PDF-1.7") == "pdf"
    assert classify("text/html; charset=utf-8", b"") == "html"
    assert classify("application/json", b"{}") == "json"
    assert classify("text/plain", b"hola") == "text"
    assert classify("image/png", b"\x89PNG") == "binary"
    assert classify("application/octet-stream", b"\x00\x01") == "binary"
    assert classify("", b"<!DOCTYPE html><html>") == "html"


def test_cloudflare_script_on_normal_page_is_not_blocked():
    html = page(LONG + '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>')
    assert not looks_blocked(html, 200)
    form = page(LONG + '<div class="g-recaptcha"></div>')
    assert not looks_blocked(form, 200)


def test_real_challenge_is_blocked():
    assert looks_blocked("<html><head><title>Just a moment...</title></head><body>Checking</body></html>")
    assert looks_blocked(page('<div class="g-recaptcha"></div>'), 200)          # casi sin texto
    assert looks_blocked(page("<p>" + "x " * 400 + '</p><div id="px-captcha"></div>'), 403)


def test_markdown_links_are_absolute():
    body = LONG.replace("</p>", ' Consulta <a href="/docs/guia">la guía</a> y <a href="rel">esto</a>.</p>')
    md = html_to_markdown(page(body), "https://x.com/a/")
    assert "(https://x.com/docs/guia)" in md and "(https://x.com/a/rel)" in md
    md2 = html_to_markdown("<html><body><a href='/b'>b</a></body></html>", "https://x.com/", False)
    assert "(https://x.com/b)" in md2


def test_paginate():
    text = "a" * 100 + "\n\n" + "b" * 100
    p = paginate(text, 0, 150)
    assert p["markdown"] == "a" * 100 and p["next_offset"] == 100 and p["truncated"]
    rest = paginate(text, p["next_offset"], 150)
    assert rest["next_offset"] is None and not rest["truncated"]
    assert paginate(text, 0, 0)["markdown"] == text


# ---------------------------------------------------------------- PDFs (fase 4)
import pytest  # noqa: E402

import scraper  # noqa: E402
from webscraper import content  # noqa: E402


def _tiny_pdf(text: str = "Hola PDF de prueba") -> bytes:
    """PDF mínimo de una página, escrito a mano (sin depender de ninguna librería)."""
    stream = f"BT /F1 24 Tf 72 720 Td ({text}) Tj ET".encode()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Title (Documento de prueba) >>",
    ]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R /Info 6 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


def test_pdf_with_pypdf(monkeypatch):
    monkeypatch.setattr(content, "pdf_engine", lambda: "pypdf")
    md, meta = scraper.pdf_to_markdown(_tiny_pdf())
    assert "Hola PDF de prueba" in md
    assert meta == {"title": "Documento de prueba", "pages": 1, "pdf_engine": "pypdf"}


def test_pdf_with_pymupdf4llm(monkeypatch):
    pytest.importorskip("pymupdf4llm")
    monkeypatch.setattr(content, "pdf_engine", lambda: "pymupdf4llm")
    md, meta = scraper.pdf_to_markdown(_tiny_pdf())
    assert "Hola PDF de prueba" in md and meta["pdf_engine"] == "pymupdf4llm"


# Páginas sin charset declarado que no son UTF-8: cada una en su página de códigos de siempre
UNDECLARED = [
    ("latin-1", "<p>Canción de acción, niño pequeño, educación española</p>"),
    ("latin-1", "<p>Não há informação disponível sobre a operação; você está à espera, João.</p>"),
    ("cp1252", "<p>L'été dernier, à Noël, nous étions très contents — garçon, « déjà vu ».</p>"),
    ("cp1252", "<p>Größere Bäume für die Straße, schöne Grüße aus München.</p>"),
    ("cp1250", "<p>Zażółć gęślą jaźń, łódź, źrebię, ćma, Kraków jest piękny.</p>"),
    ("cp1250", "<p>Árvíztűrő tükörfúrógép, Magyarország fővárosa Budapest.</p>"),
    ("cp1254", "<p>Türkiye Cumhuriyeti'nin başkenti Ankara'dır; en büyük şehri İstanbul'dur.</p>"),
    ("cp1251", "<p>Москва является столицей Российской Федерации и крупнейшим городом страны.</p>"),
    ("cp1256", "<p>القاهرة هي عاصمة جمهورية مصر العربية وأكبر مدنها من حيث عدد السكان.</p>"),
    ("shift_jis", "<p>東京都は日本の首都であり、政治や経済の中心地として知られている。</p>"),
]


@pytest.mark.parametrize("encoding,text", UNDECLARED, ids=[f"{e}-{i}" for i, (e, _) in enumerate(UNDECLARED)])
def test_decode_undeclared_legacy_encodings(encoding, text):
    assert decode_body(text.encode(encoding), "text/html") == text
