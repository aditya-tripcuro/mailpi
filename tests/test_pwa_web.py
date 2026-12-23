"""PWA wiring (Work Package 4): manifest route, service worker, head tags,
exemption of PWA endpoints from the setup-redirect, and a CSRF regression
check after editing ForceRotationMiddleware.EXEMPT_PATHS."""
import re

import pytest

from mailpi import __version__, branding
from mailpi.main import STATIC_DIR, app


@pytest.fixture()
def client(fresh_db):
    """TestClient against an ISOLATED DB (fresh_db patches config in place —
    the app's lifespan and handlers read config.DB_PATH at call time)."""
    from fastapi.testclient import TestClient

    with TestClient(app, follow_redirects=False) as c:
        yield c


def _setup_and_login(c, username="op", password="longenough1"):
    r = c.get("/ui/setup")
    token = r.cookies.get("mailpi_csrf")
    assert token, "csrf cookie must be set"
    c.cookies.set("mailpi_csrf", token)
    r = c.post("/ui/setup", data={
        "username": username, "password": password,
        "confirm_password": password, "csrf_token": token,
    })
    assert r.status_code == 303
    r = c.post("/ui/login", data={
        "username": username, "password": password, "csrf_token": token,
    })
    assert r.status_code == 303
    # httpx drops Secure cookies over http — install manually.
    m = re.search(r"mailpi_session=([^;]+)", r.headers.get("set-cookie", ""))
    assert m
    c.headers["Cookie"] = f"mailpi_session={m.group(1)}; mailpi_csrf={token}"
    return token


def test_manifest_served_and_branded(client):
    r = client.get("/manifest.webmanifest")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/manifest+json")
    data = r.json()
    assert data["name"] == branding.BRAND_FULL
    assert data["short_name"] == branding.PRODUCT_NAME
    assert data["scope"] == "/"
    assert data["display"] == "standalone"
    for icon in data["icons"]:
        src = icon["src"]
        assert src.startswith("/static/")
        rel = src[len("/static/"):]
        assert (STATIC_DIR / rel).is_file(), f"manifest icon missing on disk: {src}"


def test_sw_served_with_version_and_scope(client):
    r = client.get("/sw.js")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/javascript")
    body = r.text
    assert "mailpi-static-" in body
    assert __version__ in body
    assert "__MAILPI_VERSION__" not in body
    assert r.headers.get("cache-control") == "no-cache"


def test_pwa_endpoints_exempt_from_setup_redirect(client):
    # Fresh (userless) DB: /sw.js and /manifest.webmanifest must NOT be
    # redirected to /ui/setup by ForceRotationMiddleware.
    r = client.get("/sw.js")
    assert r.status_code == 200
    r = client.get("/manifest.webmanifest")
    assert r.status_code == 200
    # H4 negative case: a non-exempt path on the same fresh DB still
    # redirects to setup, proving the EXEMPT_PATHS edit didn't loosen
    # ForceRotation generally.
    r = client.get("/ui/inbox")
    assert r.status_code == 303
    assert r.headers["location"] == "/ui/setup"


def test_sw_source_caching_rules():
    # B2 tripwire: read the real source (not a route) so this test still
    # catches regressions even if the route's substitution logic changes.
    src = (STATIC_DIR / "sw.js").read_text(encoding="utf-8")
    for needle in (
        '"/api/"',
        '"/ui/internal/"',
        'method !== "GET"',
        'mode === "navigate"',
        '"/static/offline.html"',
        "resp.ok",
        "navigations are NEVER cached",
    ):
        assert needle in src, f"missing required substring: {needle!r}"

    assert src.count(".put(") == 1, "exactly one cache.put() call is allowed"

    # Locate the navigate branch and the static branch; confirm the single
    # .put( call is in the static branch, and the navigate branch (the text
    # strictly between the two markers) contains no .put( call at all.
    nav_idx = src.index('mode === "navigate"')
    static_idx = src.index('pathname.startsWith("/static/")')
    assert nav_idx < static_idx, "navigate branch must precede the /static/ branch"
    between = src[nav_idx:static_idx]
    assert ".put(" not in between, "navigation handling must never cache"
    after_static = src[static_idx:]
    assert ".put(" in after_static, "the single .put( must live in the /static/ branch"


def test_base_head_has_pwa_tags(client):
    r = client.get("/ui/login")
    assert r.status_code == 200
    html = r.text
    assert 'rel="manifest"' in html
    assert f'name="theme-color" content="{branding.THEME_COLOR}"' in html
    assert "apple-touch-icon" in html
    assert "sw-register.js" in html
    assert "viewport-fit=cover" in html
    # A7: no pinch-zoom-disabling viewport attributes.
    assert "user-scalable" not in html
    assert "maximum-scale" not in html


def test_csrf_flows_unchanged(client):
    # Full setup+login dance (all CSRF-protected POSTs) still succeeds after
    # the EXEMPT_PATHS edit.
    token = _setup_and_login(client)
    # An authenticated CSRF-protected POST without a token must still be
    # rejected...
    r = client.post("/ui/logout", data={})
    assert r.status_code == 403
    # ...while the correct token still works, proving the middleware edit
    # didn't loosen CSRF protection generally.
    r = client.post("/ui/logout", data={"csrf_token": token})
    assert r.status_code == 303
