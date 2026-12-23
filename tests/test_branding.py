"""WP1 + WP2 branding/legal-metadata tests.

`mailpi/branding.py` exists (added in WP2) and is imported directly below;
the WP2 cases exercise the rendered template surfaces (login/setup/base
footer) against it. Keep this file appendable (plain module-level test
functions).
"""

import re
import tomllib
from pathlib import Path

from mailpi import __version__, branding

REPO_ROOT = Path(__file__).parents[1]


def _assert_h1_has_byline(html: str) -> None:
    """R2-N2(b): assert the brand byline lives inside the page's <h1>
    specifically (login.html/setup.html render `<h1>Mailpi <span
    class="brand-byline">by Tripcuro</span></h1>`), so deleting the byline
    span from the heading fails this even though the footer's own
    "Mailpi"/"by Tripcuro" text would otherwise keep an unscoped
    `in r.text` check green."""
    m = re.search(r"<h1>(.*?)</h1>", html, re.S)
    assert m, "page must have an <h1>"
    h1 = m.group(1)
    assert "Mailpi" in h1
    assert "by Tripcuro" in h1


def test_license_is_apache2():
    license_path = REPO_ROOT / "LICENSE"
    assert license_path.exists(), "LICENSE file must exist at repo root"

    text = license_path.read_text()
    lines = [line for line in text.splitlines() if line.strip()]
    assert lines, "LICENSE must not be empty"
    assert "Apache License" in lines[0], (
        f"first non-blank line must contain 'Apache License', got: {lines[0]!r}"
    )
    assert "Version 2.0" in text
    assert "Copyright 2026 Tripcuro" in text


def test_pyproject_brand_and_license():
    pyproject_path = REPO_ROOT / "pyproject.toml"
    with open(pyproject_path, "rb") as f:
        data = tomllib.load(f)

    project = data["project"]
    assert "Mailpi by Tripcuro" in project["description"]
    assert project["license"]["text"] == "Apache-2.0"
    assert project["urls"]["Homepage"] == "https://github.com/tripcuro/mailpi"
    assert project["name"] == "mailpi"


def test_security_and_contributing_exist():
    security_path = REPO_ROOT / "SECURITY.md"
    contributing_path = REPO_ROOT / "CONTRIBUTING.md"

    assert security_path.exists(), "SECURITY.md must exist at repo root"
    assert contributing_path.exists(), "CONTRIBUTING.md must exist at repo root"

    security_text = security_path.read_text()
    contributing_text = contributing_path.read_text()

    assert len(security_text) > 200
    assert len(contributing_text) > 200
    assert "security@tripcuro.com" in security_text


def test_uv_sync_still_parses():
    pyproject_path = REPO_ROOT / "pyproject.toml"
    with open(pyproject_path, "rb") as f:
        data = tomllib.load(f)

    project = data["project"]
    assert project["name"] == "mailpi"
    assert project["version"] == "0.1.0"


# ---------------------------------------------------------------------------
# WP2 cases: mailpi/branding.py now exists — these import it directly and
# exercise the rendered template surfaces (login/setup/base footer).
# ---------------------------------------------------------------------------


def test_branding_constants():
    assert branding.BRAND_FULL == "Mailpi by Tripcuro"
    assert re.match(r"^#[0-9a-f]{6}$", branding.THEME_COLOR)
    assert branding.BRAND_FULL == f"{branding.PRODUCT_NAME} by {branding.STEWARD}"


def test_theme_color_matches_css():
    css_path = REPO_ROOT / "mailpi" / "static" / "app.css"
    css_text = css_path.read_text()
    m = re.search(r"--bg:\s*(#[0-9a-fA-F]{6})", css_text)
    assert m, "--bg custom property must be defined in app.css"
    assert m.group(1).lower() == branding.THEME_COLOR


def test_login_and_setup_pages_show_brand(fresh_db):
    """Mirrors tests/test_webapp_hardening.py::_setup_and_login's CSRF
    cookie + session dance, inlined so the single /ui/setup GET below can
    double as both the brand-markup assertion and the CSRF-token source
    (the middleware only re-issues the cookie on a client's first visit)."""
    from fastapi.testclient import TestClient

    from mailpi.main import app

    username, password = "op", "longenough1"

    with TestClient(app, follow_redirects=False) as c:
        r = c.get("/ui/setup")
        assert r.status_code == 200
        # R2-N2(b): scope the byline assertion to the page's <h1> (the
        # brand-byline span lives there) rather than r.text at large — the
        # page footer ALSO says "Mailpi"/"by Tripcuro", so an unscoped check
        # would still pass even if the <h1> byline were deleted.
        _assert_h1_has_byline(r.text)

        # S6: the login page is unauthenticated and renders unconditionally
        # (no session-redirect branch) — fetch it directly rather than just
        # inferring its markup from /ui/setup's shared template.
        login_r = c.get("/ui/login")
        assert login_r.status_code == 200
        _assert_h1_has_byline(login_r.text)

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
        m = re.search(r"mailpi_session=([^;]+)", r.headers.get("set-cookie", ""))
        assert m
        c.headers["Cookie"] = f"mailpi_session={m.group(1)}; mailpi_csrf={token}"

        r = c.get("/ui/inbox")
        assert r.status_code == 200
        assert "Mailpi by Tripcuro" in r.text
        assert f"v{__version__}" in r.text


def test_readme_title_branded():
    readme_path = REPO_ROOT / "README.md"
    lines = [line for line in readme_path.read_text().splitlines() if line.strip()]
    assert lines, "README.md must not be empty"
    assert "by Tripcuro" in lines[0]


def test_readme_has_launch_sections():
    readme_path = REPO_ROOT / "README.md"
    text = readme_path.read_text()

    assert "## Install in one command" in text
    assert "## Connect your agent in 5 minutes" in text

    install_lines = [line for line in text.splitlines() if "scripts/install.sh" in line]
    assert install_lines, "the install one-liner must reference scripts/install.sh"


def test_install_sh_banner_branded():
    install_sh_path = REPO_ROOT / "scripts" / "install.sh"
    text = install_sh_path.read_text()
    assert branding.BRAND_FULL in text


def test_inner_titles_stay_clean(fresh_db):
    from fastapi.testclient import TestClient

    from mailpi.main import app

    with TestClient(app, follow_redirects=False) as c:
        r = c.get("/ui/login")
        assert r.status_code == 200
        m = re.search(r"<title>(.*?)</title>", r.text, re.S)
        assert m, "login page must have a <title> tag"
        assert "Tripcuro" not in m.group(1)
