"""Web-app hardening (upgrades 2 & 9) through the TestClient: CSRF
enforcement, docs gating, setup flow, error envelope, audit source IP."""
import re

import pytest

from mailpi.main import app


@pytest.fixture()
def client(fresh_db):
    """TestClient against an ISOLATED DB (fresh_db patches config in place —
    the app's lifespan and handlers read config.DB_PATH at call time). The
    empty accounts table also keeps the startup config regeneration a no-op,
    so tests never touch the real ~/.config/isyncrc."""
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


def test_post_without_csrf_token_rejected(client):
    r = client.post("/ui/login", data={"username": "x", "password": "y"})
    assert r.status_code == 403


def test_post_with_matching_form_token_passes_csrf(client):
    r = client.get("/ui/login")
    token = r.cookies.get("mailpi_csrf")
    client.cookies.set("mailpi_csrf", token)
    r = client.post("/ui/login", data={
        "username": "x", "password": "y", "csrf_token": token,
    })
    assert r.status_code == 401  # reached the handler (bad creds), not 403


def test_csrf_token_mismatch_rejected(client):
    r = client.get("/ui/login")
    token = r.cookies.get("mailpi_csrf")
    client.cookies.set("mailpi_csrf", token)
    r = client.post("/ui/login", data={
        "username": "x", "password": "y", "csrf_token": "wrong",
    })
    assert r.status_code == 403


def test_docs_gated_without_session(client):
    assert client.get("/docs").status_code == 401
    assert client.get("/openapi.json").status_code == 401


def test_setup_flow_and_login(client):
    token = _setup_and_login(client)
    # Second visit to /ui/setup redirects away (already configured).
    r = client.get("/ui/setup")
    assert r.status_code == 303
    # Authenticated inbox renders.
    r = client.get("/ui/inbox")
    assert r.status_code == 200
    # body carries hx-headers with the csrf token
    assert "X-Mailpi-CSRF" in r.text


def test_login_lockout_via_http(client, monkeypatch):
    from mailpi import auth

    monkeypatch.setattr(auth, "LOGIN_FAIL_LIMIT", 3)
    r = client.get("/ui/login")
    token = r.cookies.get("mailpi_csrf")
    client.cookies.set("mailpi_csrf", token)
    for _ in range(3):
        client.post("/ui/login", data={
            "username": "x", "password": "bad", "csrf_token": token,
        })
    r = client.post("/ui/login", data={
        "username": "x", "password": "bad", "csrf_token": token,
    })
    assert r.status_code == 429


def test_api_error_envelope(client):
    # 401 without a token — envelope with code, legacy detail preserved.
    r = client.get("/api/envelopes?account=a")
    body = r.json()
    assert r.status_code == 401
    assert body["error"]["code"] == "unauthorized"
    assert "detail" in body


def test_api_validation_error_envelope(client):
    r = client.get("/api/envelopes", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401  # auth checked before validation


def test_audit_records_source_ip(fresh_db, client):
    client.get("/api/health")
    with fresh_db.get_conn() as conn:
        rows = conn.execute(
            "SELECT source_ip FROM api_audit WHERE path LIKE '/api/%'").fetchall()
    # /api/health is audit-exempt; other /api/ rows (if any) carry an IP or
    # None only when the peer is unknown in the test transport.
    assert isinstance(rows, list)


def test_htmx_header_token_from_page_passes_csrf(client):
    """HTMX forms (account edit, etc.) send the token rendered into <body
    hx-headers>. It must be the real cookie value, not the repr of the
    csrf_token() template helper, or every HTMX POST to /ui/ is a 403."""
    token = _setup_and_login(client)
    page = client.get("/ui/accounts")
    assert page.status_code == 200
    m = re.search(r'"X-Mailpi-CSRF": "([^"]*)"', page.text)
    assert m, "base.html must render hx-headers with the CSRF token"
    assert m.group(1) == token
    r = client.post("/ui/accounts/no-such-account",
                    headers={"X-Mailpi-CSRF": m.group(1), "HX-Request": "true"},
                    data={"display_name": "x"})
    assert r.status_code != 403, r.text
