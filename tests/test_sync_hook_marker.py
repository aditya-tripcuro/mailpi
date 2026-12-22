"""bin/mailpi-sync-hook failure-marker tests.

The hook must never fail the mbsync unit, but its POST failures must also
never be invisible again (the 2026-11-14 TLS-mismatch era froze indexing for
weeks because every cycle logged 'post failed' and nothing else observed it).
These tests drive the script as a subprocess with an isolated HOME /
MAILPI_DATA_DIR so the real machine config is never touched."""
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parent.parent / "bin" / "mailpi-sync-hook"


def _run_hook(env_extra, *argv):
    env = {k: v for k, v in os.environ.items()
           if k not in ("MAILPI_DATA_DIR", "MAILPI_WEB_URL", "MAILPI_WEB_PORT")}
    env.update({"HOME": str(env_extra["home"]), "PATH": os.environ.get("PATH", "")})
    env.update({k: v for k, v in env_extra.items() if k != "home"})
    return subprocess.run(
        [sys.executable, str(HOOK), *argv],
        env=env, capture_output=True, text=True, timeout=60,
    )


@pytest.fixture()
def iso(tmp_path):
    home = tmp_path / "home"
    cfg = home / ".config" / "mailpi"
    cfg.mkdir(parents=True)
    (cfg / "sync-hook.token").write_text("test-token-123")
    data = tmp_path / "data"
    data.mkdir()
    return {"home": str(home), "MAILPI_DATA_DIR": str(data)}


def _marker(env):
    p = Path(env["MAILPI_DATA_DIR"]) / "sync-hook-last-error"
    return json.loads(p.read_text()) if p.exists() else None


def _serve(status: int, connections: int = 1, payload: bytes = b"") -> int:
    """Loopback HTTP server answering `connections` requests with `status`, so
    the hook's success and error paths are exercised for real. The hook's stop
    path posts twice (sync-hook then classify-new) to the same base URL."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.listen(4)

    def serve():
        try:
            for _ in range(connections):
                conn, _ = sock.accept()
                conn.recv(65536)
                head = (f"HTTP/1.1 {status} X\r\nContent-Length: {len(payload)}\r\n"
                        "Connection: close\r\n\r\n").encode() + payload
                conn.sendall(head)
                conn.close()
        finally:
            sock.close()

    threading.Thread(target=serve, daemon=True).start()
    return port


def test_missing_token_records_marker(iso):
    Path(iso["home"], ".config/mailpi/sync-hook.token").unlink()
    env = {**iso, "MAILPI_WEB_PORT": str(_serve(204))}
    r = _run_hook(env, "start")
    assert r.returncode == 0  # never fails the sync unit
    marker = _marker(iso)
    assert marker is not None and "token" in marker["error"]


def test_connection_refused_records_marker(iso):
    env = {**iso, "MAILPI_WEB_PORT": "1"}  # nothing listens on port 1
    r = _run_hook(env, "start")
    assert r.returncode == 0
    marker = _marker(iso)
    assert marker is not None and marker["event"] == "start"
    assert marker["base_url"].endswith(":1")


def test_success_clears_marker(iso):
    env = {**iso, "MAILPI_WEB_PORT": str(_serve(204, connections=2))}
    Path(iso["MAILPI_DATA_DIR"], "sync-hook-last-error").write_text('{"at":"old"}')
    r = _run_hook(env, "stop", "success")
    assert r.returncode == 0
    assert _marker(iso) is None  # both POSTs succeeded → marker cleared


def test_server_error_records_marker(iso):
    # `start` phase does a single POST — a 500 must land in the marker. (The
    # marker keeps only the LATEST failure by design; the stop phase would
    # otherwise overwrite it with the classify-new result.)
    env = {**iso, "MAILPI_WEB_PORT": str(_serve(500))}
    r = _run_hook(env, "start")
    assert r.returncode == 0
    marker = _marker(iso)
    assert marker is not None and marker["event"] == "start"


def test_classify_new_failure_distinguished(iso):
    # sync-hook succeeds (204), classify-new gets a 500 — the marker must say
    # which endpoint failed so indexing is never blamed for it.
    env = {**iso, "MAILPI_WEB_PORT": str(_serve(204))}  # sync-hook POST gets the 204;
    # the classify-new POST then finds the one-shot server closed → refused
    r = _run_hook(env, "stop", "success")
    assert r.returncode == 0
    marker = _marker(iso)
    assert marker is not None and marker["event"] == "classify-new"
