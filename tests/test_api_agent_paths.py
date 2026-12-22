"""Agent-facing API paths: durable-id read route (by-mid) and the fail-loud
query-filter contract on /api/search."""
import pytest
from fastapi.testclient import TestClient

from email.message import EmailMessage

from mailpi.main import app


@pytest.fixture()
def client(fresh_db):
    with TestClient(app, follow_redirects=False) as c:
        yield c


@pytest.fixture()
def read_token(fresh_db):
    from mailpi import tokens

    return tokens.mint(label="tests-read", scope="read")["plaintext"]


def _auth(tok):
    return {"Authorization": f"Bearer {tok}"}


def _index_one(tmp_path):
    from mailpi import search

    m = EmailMessage()
    m["Subject"] = "Api by-mid"
    m["From"] = "a@b.com"
    m["To"] = "me@x.com"
    m["Message-ID"] = "<api1@x>"
    m["Date"] = "Sat, 02 May 2026 10:00:00 +0000"
    m.set_content("api-bymid-body")
    p = tmp_path / "Mail" / "Work" / "INBOX" / "cur"
    p.mkdir(parents=True, exist_ok=True)
    p = p / "1.a,U=9:2,S"
    p.write_bytes(m.as_bytes())
    from mailpi import db as db_mod

    conn = db_mod.connect()
    assert search.index_message(conn, "Work", "INBOX", "1.a,U=9", p)
    conn.close()


def test_search_reports_filters_and_by_mid_roundtrip(client, read_token, tmp_path):
    _index_one(tmp_path)
    r = client.get("/api/search", params={"q": "api-bymid-body"}, headers=_auth(read_token))
    assert r.status_code == 200
    body = r.json()
    hit = body["hits"][0]
    assert hit["mid"] and hit["uid"] == "9"
    assert body["filters_applied"]["now_ts"] > 0

    r2 = client.get(f"/api/messages/by-mid/{hit['mid']}", headers=_auth(read_token))
    assert r2.status_code == 200
    assert "Api by-mid" in (r2.json().get("subject") or "")

    # by-mid is a literal route: the {message_id} path param must not swallow it
    r3 = client.get("/api/messages/by-mid/m_zzzzzzzzzzzzzzzzzzzzzzzzzz",
                    headers=_auth(read_token))
    assert r3.status_code == 404
    assert r3.json()["error"]["code"] == "not_found"


def test_api_search_invalid_filter_is_422_unsupported_query(client, read_token):
    """An invalid window value must fail loud with a dedicated envelope code —
    never silently degrade to unfiltered newest-N."""
    r = client.get("/api/search", params={"q": "x after:not-a-date"},
                   headers=_auth(read_token))
    assert r.status_code == 422
    body = r.json()
    assert body["error"]["code"] == "unsupported_query"
    assert "not-a-date" in body["error"]["message"]


def test_api_index_status_requires_and_allows_read(client, fresh_db):
    r = client.get("/api/index-status")
    assert r.status_code == 401
    from mailpi import tokens

    plaintext = tokens.mint(label="tests-read2", scope="read")["plaintext"]
    r2 = client.get("/api/index-status", headers=_auth(plaintext))
    assert r2.status_code == 200
    assert "accounts" in r2.json()


def test_index_flag_combinations_rejected(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    bin_ = Path(__file__).resolve().parent.parent / "bin" / "mailpi-index"
    for args in (["--run-once", "--repair"], ["--run-once", "--stats"],
                 ["--repair", "--prepass"], ["--run-once", "--account", "x"],
                 ["--repair", "--account", "y"]):
        r = subprocess.run([sys.executable, str(bin_), *args],
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 2, (args, r.stderr)


def test_envelopes_unsupported_query_is_422(client, read_token, tmp_path):
    """The strict-envelope contract end to end: an untranslatable window on
    /api/envelopes is a 422 unsupported_query, never a silent unfiltered list."""
    from mailpi import db as db_mod
    import datetime as _dt

    now = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
    with db_mod.get_conn() as conn:
        conn.execute(
            "INSERT INTO accounts(name, email, display_name, smtp_host, smtp_port,"
            " created_at, updated_at) VALUES ('Work','w@x.com','Work','smtp.x',587,"
            " ?, ?)", (now, now))
    _index_one(tmp_path)
    for q in ("since:1h", "from:amazon or subject:receipt", "before:not-a-date"):
        r = client.get("/api/envelopes", params={"account": "Work", "q": q},
                       headers=_auth(read_token))
        assert r.status_code == 422, (q, r.status_code, r.text)
        assert r.json()["error"]["code"] == "unsupported_query", q
