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
