"""bin/mailpi-deploy end to end against a throwaway repo: a bare "origin", a
dev clone, a live worktree on its own branch, and fake systemctl/uv on PATH.
Each test commit carries its own bin/mailpi-doctor, so a commit can be made
"unhealthy" and the automatic rollback exercised."""
import http.server
import os
import sqlite3
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "bin" / "mailpi-deploy"


def _git(cwd, *argv):
    return subprocess.run(
        ["git", "-C", str(cwd), *argv], check=True, text=True, capture_output=True
    ).stdout.strip()


def _exe(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _commit(dev: Path, msg: str, doctor_exit: int = 0) -> str:
    _exe(dev / "bin" / "mailpi-doctor", f"#!/bin/sh\necho '14 checks: x'\nexit {doctor_exit}\n")
    (dev / "VERSION").write_text(msg)
    _git(dev, "add", "-A")
    _git(dev, "commit", "-q", "-m", msg)
    return _git(dev, "rev-parse", "HEAD")


@pytest.fixture
def env(tmp_path):
    origin, dev, live = tmp_path / "origin.git", tmp_path / "dev", tmp_path / "live"
    data, fakebin = tmp_path / "data", tmp_path / "fakebin"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(dev)], check=True,
                   capture_output=True)
    _git(dev, "config", "user.email", "t@example.com")
    _git(dev, "config", "user.name", "t")
    base = _commit(dev, "v1")
    _git(dev, "push", "-q", "origin", "HEAD:main")
    _git(dev, "worktree", "add", "-q", "-b", "live", str(live), base)

    data.mkdir()
    with sqlite3.connect(data / "app.db") as c:
        c.execute("CREATE TABLE t (x)")
        c.execute("INSERT INTO t VALUES (42)")

    log = tmp_path / "calls.log"
    for tool in ("systemctl", "uv"):
        _exe(fakebin / tool, f'#!/bin/sh\necho "{tool} $*" >> "{log}"\n')

    class Ok(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Ok)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    environ = {
        **os.environ,
        "PATH": f"{fakebin}:{os.environ['PATH']}",
        "MAILPI_LIVE_DIR": str(live),
        "MAILPI_DATA_DIR": str(data),
        "MAILPI_DEPLOY_HEALTH_URL": f"http://127.0.0.1:{srv.server_port}/healthz",
        "MAILPI_DEPLOY_HEALTH_TIMEOUT": "5",
        "MAILPI_DEPLOY_KEEP_BACKUPS": "2",
    }

    def deploy(*args):
        return subprocess.run([sys.executable, str(SCRIPT), *args], env=environ,
                              text=True, capture_output=True)

    yield {"dev": dev, "live": live, "data": data, "log": log, "deploy": deploy, "base": base}
    srv.shutdown()


def _push(e, msg, doctor_exit=0):
    sha = _commit(e["dev"], msg, doctor_exit)
    _git(e["dev"], "push", "-q", "origin", "HEAD:main")
    return sha


def test_deploys_published_main_and_records_rollback(env):
    v2 = _push(env, "v2")
    r = env["deploy"]()
    assert r.returncode == 0, r.stdout
    assert _git(env["live"], "rev-parse", "HEAD") == v2
    assert (env["live"] / "VERSION").read_text() == "v2"
    assert _git(env["live"], "rev-parse", "refs/deploys/rollback") == env["base"]
    calls = env["log"].read_text()
    assert "uv sync --frozen" in calls and "systemctl --user restart mailpi-web" in calls
    backups = list((env["data"] / "backups").glob("app-predeploy-*.db"))
    assert len(backups) == 1
    assert sqlite3.connect(backups[0]).execute("SELECT x FROM t").fetchone() == (42,)
    assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600

    r = env["deploy"]("--rollback")
    assert r.returncode == 0, r.stdout
    assert _git(env["live"], "rev-parse", "HEAD") == env["base"]


def test_unhealthy_deploy_rolls_back(env):
    _push(env, "broken", doctor_exit=1)
    r = env["deploy"]("--no-backup")
    assert r.returncode == 1
    assert "rolled back" in r.stdout
    assert _git(env["live"], "rev-parse", "HEAD") == env["base"]
    assert (env["live"] / "VERSION").read_text() == "v1"


def test_refuses_unpublished_and_dirty(env):
    local_only = _commit(env["dev"], "not pushed")
    r = env["deploy"](local_only)
    assert r.returncode == 2 and "not on origin/main" in r.stdout

    (env["live"] / "VERSION").write_text("hand edit")
    _push(env, "v3")
    r = env["deploy"]()
    assert r.returncode == 2 and "local edits" in r.stdout
    assert not env["log"].exists()  # nothing restarted


def test_dry_run_and_status_change_nothing(env):
    _push(env, "v2")
    r = env["deploy"]("--dry-run")
    assert r.returncode == 0 and "would move live" in r.stdout
    r = env["deploy"]("--status")
    assert r.returncode == 0 and "v2" in r.stdout
    assert _git(env["live"], "rev-parse", "HEAD") == env["base"]
    assert not (env["data"] / "backups").exists()
