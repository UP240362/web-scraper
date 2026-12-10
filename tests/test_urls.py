from scraper import clean_url, dedupe_key, normalize_url, same_site


def test_clean_url_keeps_ref_params_and_trailing_slash():
    u = clean_url("https://gitlab.com/a/b/-/tree/x/?ref=dev&utm_source=x&b=2&a=1")
    assert u == "https://gitlab.com/a/b/-/tree/x/?ref=dev&b=2&a=1"


def test_clean_url_keeps_matrix_params_and_router_fragment():
    assert clean_url("https://x.com/p;v=2") == "https://x.com/p;v=2"
    assert clean_url("https://app.com/#/precios") == "https://app.com/#/precios"
    assert clean_url("https://app.com/doc#seccion") == "https://app.com/doc"


def test_clean_url_relative_and_invalid():
    assert clean_url("/b?q=1", "https://X.com:443/a") == "https://x.com/b?q=1"
    assert clean_url("#/contacto", "https://app.com/") == "https://app.com/#/contacto"
    assert clean_url("#ancla", "https://app.com/") is None
    assert clean_url("mailto:a@b.c") is None
    assert clean_url("ftp://x.com") is None


def test_normalize_and_dedupe():
    assert normalize_url("https://x.com/a/?b=2&a=1") == "https://x.com/a?a=1&b=2"
    assert dedupe_key("http://www.x.com/a/") == dedupe_key("https://x.com/a")
    assert dedupe_key("https://x.com/?ref=main") != dedupe_key("https://x.com/?ref=dev")
    assert dedupe_key("https://app.com/#/a") != dedupe_key("https://app.com/#/b")


def test_same_site_subdomains():
    assert same_site("https://www.x.com/a", "https://x.com")
    assert not same_site("https://docs.x.com", "https://x.com")
    assert same_site("https://docs.x.com", "https://x.com", include_subdomains=True)
    # el dominio padre y los hermanos NO son subdominios del host inicial
    assert not same_site("https://x.com", "https://docs.x.com", include_subdomains=True)
    assert not same_site("https://api.x.com", "https://docs.x.com", include_subdomains=True)
