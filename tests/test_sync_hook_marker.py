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
    if not p.exists():
        return None
    rec = json.loads(p.read_text())
    events = rec.get("events") or {}
    if not events and rec.get("event"):  # legacy flat format
        events = {rec["event"]: rec}
    return {"at": rec.get("at"), "events": events}


def _serve(status, connections: int = 1, payload: bytes = b"") -> int:
    """Loopback HTTP server answering `connections` requests with `status`
    (an int, or a list of per-connection statuses), so the hook's success and
    error paths are exercised for real. The hook's stop path posts twice
    (sync-hook then classify-new) to the same base URL."""
    statuses = status if isinstance(status, list) else [status] * connections
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.listen(4)

    def serve():
        try:
            for i in range(len(statuses)):
                conn, _ = sock.accept()
                conn.recv(65536)
                code = statuses[i]
                head = (f"HTTP/1.1 {code} X\r\nContent-Length: {len(payload)}\r\n"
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
    assert marker is not None and "token" in marker["events"]["start"]["error"]


def test_connection_refused_records_marker(iso):
    env = {**iso, "MAILPI_WEB_PORT": "1"}  # nothing listens on port 1
    r = _run_hook(env, "start")
    assert r.returncode == 0
    marker = _marker(iso)
    ev = marker["events"]["start"]
    assert ev["base_url"].endswith(":1")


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
    assert marker is not None and "start" in marker["events"]


def test_classify_new_failure_distinguished(iso):
    # sync-hook succeeds (204), classify-new gets a 500 — the marker must say
    # which endpoint failed so indexing is never blamed for it.
    env = {**iso, "MAILPI_WEB_PORT": str(_serve(204))}  # sync-hook POST gets the 204;
    # the classify-new POST then finds the one-shot server closed → refused
    r = _run_hook(env, "stop", "success")
    assert r.returncode == 0
    marker = _marker(iso)
    assert marker is not None and set(marker["events"]) == {"classify-new"}


def test_both_posts_failing_keeps_both_events(iso):
    """A failing classify-new must never overwrite a still-unacknowledged
    sync-hook/indexing failure — the marker keeps one entry per event."""
    env = {**iso, "MAILPI_WEB_PORT": str(_serve(500, connections=2))}
    r = _run_hook(env, "stop", "success")
    assert r.returncode == 0
    marker = _marker(iso)
    assert set(marker["events"]) == {"stop", "classify-new"}


def test_success_clears_stop_events_but_keeps_classify(iso):
    """A successful stop resolves start/stop (indexing fired) but a
    classify-new failure is only resolved by a successful classify POST."""
    env = {**iso, "MAILPI_WEB_PORT": str(_serve([204, 500]))}
    Path(iso["MAILPI_DATA_DIR"], "sync-hook-last-error").write_text(json.dumps({
        "at": "old", "events": {
            "start": {"at": "t1", "error": "x", "base_url": "u"},
            "classify-new": {"at": "t2", "error": "y", "base_url": "u"},
        }}))
    r = _run_hook(env, "stop", "success")
    assert r.returncode == 0
    marker = _marker(iso)
    assert marker is not None
    # stop success resolves only "stop": the pre-existing start failure (a
    # newer cycle's) and the classify-new failure both survive it.
    assert set(marker["events"]) == {"start", "classify-new"}


def test_failed_sync_leaves_no_marker_when_none_existed(iso):
    """A delivered-but-failed sync (ok=False) records account error status in
    the app, not a marker here — indexing never fired, so there is no POST
    failure to report."""
    env = {**iso, "MAILPI_WEB_PORT": str(_serve(204))}
    r = _run_hook(env, "stop", "exit-code")
    assert r.returncode == 0
    assert _marker(iso) is None


def test_legacy_flat_marker_carried_into_nested(iso):
    """A marker written by the pre-round-3 flat format is carried over into
    the per-event nested format instead of being lost."""
    Path(iso["MAILPI_DATA_DIR"], "sync-hook-last-error").write_text(json.dumps({
        "at": "2026-12-01T00:00:00Z", "event": "stop",
        "base_url": "http://127.0.0.1:9999", "error": "older indexing failure",
    }))
    env = {**iso, "MAILPI_WEB_PORT": "1"}  # new start POST fails too
    r = _run_hook(env, "start")
    assert r.returncode == 0
    marker = _marker(iso)
    assert set(marker["events"]) == {"stop", "start"}
    assert "older indexing failure" in marker["events"]["stop"]["error"]


def test_corrupt_marker_does_not_break_writes(iso):
    Path(iso["MAILPI_DATA_DIR"], "sync-hook-last-error").write_text("[]")  # valid JSON, not a dict
    env = {**iso, "MAILPI_WEB_PORT": "1"}
    r = _run_hook(env, "start")
    assert r.returncode == 0
    marker = _marker(iso)
    assert marker is not None and "start" in marker["events"]


def test_failed_sync_keeps_prior_failure_marker(iso):
    """A delivered-but-failed sync (ok=False) does NOT fire the indexer — so
    it must not clear an unacknowledged failure marker."""
    env = {**iso, "MAILPI_WEB_PORT": str(_serve(204, connections=1))}
    Path(iso["MAILPI_DATA_DIR"], "sync-hook-last-error").write_text(json.dumps({
        "at": "old", "events": {"stop": {"at": "old", "error": "earlier post failed",
                                         "base_url": "u"}}}))
    r = _run_hook(env, "stop", "exit-code")  # mbsync failed
    assert r.returncode == 0
    marker = _marker(iso)
    assert marker is not None, "failed sync must leave the failure marker up"


def test_corrupt_marker_unlinked_by_successful_stop(iso):
    """A corrupt (non-JSON) marker would keep index_status/doctor stuck in
    error forever — a successful stop removes it."""
    Path(iso["MAILPI_DATA_DIR"], "sync-hook-last-error").write_text("{not valid json")
    env = {**iso, "MAILPI_WEB_PORT": str(_serve([204, 204]))}
    r = _run_hook(env, "stop", "success")
    assert r.returncode == 0
    assert _marker(iso) is None


def test_non_dict_json_marker_unlinked_by_successful_stop(iso):
    """Valid JSON that isn't an object ("[]") used to crash _clear_events
    (agy round 7, live-reproduced exit 1) — now removed cleanly."""
    Path(iso["MAILPI_DATA_DIR"], "sync-hook-last-error").write_text("[]")
    env = {**iso, "MAILPI_WEB_PORT": str(_serve([204, 204]))}
    r = _run_hook(env, "stop", "success")
    assert r.returncode == 0
    assert _marker(iso) is None


def test_scoped_clear_keeps_newer_same_event_failure(iso):
    """A successful invocation resolves only failures STAMPED before it
    started — a newer failure for the same event (an overlapping cycle's)
    survives the clear (codex round 10)."""
    import time as _t
    future = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(_t.time() + 3600))
    Path(iso["MAILPI_DATA_DIR"], "sync-hook-last-error").write_text(json.dumps({
        "at": future, "events": {
            "start": {"at": future, "error": "newer cycle start failure",
                      "base_url": "u"},
        }}))
    env = {**iso, "MAILPI_WEB_PORT": str(_serve([204, 204]))}
    r = _run_hook(env, "stop", "success")
    assert r.returncode == 0
    marker = _marker(iso)
    assert marker is not None, "a NEWER same-event failure must survive"
    assert "newer cycle start failure" in marker["events"]["start"]["error"]


def test_non_utc_tz_newer_failure_survives_scoped_clear(iso, monkeypatch):
    """codex round 11, live bug: stamps are UTC but time.mktime parses them
    as LOCAL time — under a non-UTC TZ a newer failure looked 5.5h older and
    was wrongly cleared. Uses calendar.timegm; verified under TZ=Asia/Kolkata
    with a NEWER same-event failure."""
    import subprocess
    import sys
    import time as _t

    now_epoch = _t.time()
    newer = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(now_epoch + 600))  # 10min ahead
    Path(iso["MAILPI_DATA_DIR"], "sync-hook-last-error").write_text(json.dumps({
        "at": newer, "events": {
            "stop": {"at": newer, "error": "newer stop failure", "base_url": "u"},
        }}))
    env = {k: v for k, v in os.environ.items()
           if k not in ("MAILPI_DATA_DIR", "MAILPI_WEB_URL", "MAILPI_WEB_PORT")}
    env.update({"HOME": iso["home"], "MAILPI_DATA_DIR": iso["MAILPI_DATA_DIR"],
                "TZ": "Asia/Kolkata", "PATH": os.environ.get("PATH", ""),
                "MAILPI_WEB_PORT": str(_serve([204, 204]))})
    r = subprocess.run(
        [sys.executable, str(HOOK), "stop", "success"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert r.returncode == 0, r.stderr
    marker = _marker(iso)
    assert marker is not None, "UTC stamp must not be misread under non-UTC TZ"
    assert "newer stop failure" in marker["events"]["stop"]["error"]


def test_same_second_newer_failure_survives_scoped_clear(tmp_path, monkeypatch):
    """codex round 14 (live-reproduced): stamps have whole-second precision;
    a failure written 0.8s AFTER invocation start in the SAME second satisfied
    `stamped < before` (float) and was wrongly cleared. The floor comparison
    (`stamped < int(before)`) keeps same-second entries. Deterministic: freeze
    the module clock at T0.9 while the stamp is at second T0."""
    import importlib.util
    import time as _t
    from importlib.machinery import SourceFileLoader

    loader = SourceFileLoader("msh", str(HOOK))
    spec = importlib.util.spec_from_loader("msh", loader)
    msh = importlib.util.module_from_spec(spec)
    loader.exec_module(msh)

    T0 = 1_800_000_000  # whole second
    stamp = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(T0))
    marker_path = tmp_path / "data" / "sync-hook-last-error"
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    marker_path.write_text(json.dumps({
        "at": stamp, "events": {
            "stop": {"at": stamp, "error": "same-second newer failure",
                     "base_url": "u"},
        }}))
    monkeypatch.setattr(msh, "_marker_path", lambda: marker_path)
    monkeypatch.setattr(msh.time, "time", lambda: T0 + 0.8)  # same second, later

    msh._clear_events(("stop",), before=T0 + 0.8)
    assert marker_path.exists(), "same-second newer failure must survive"

    # A failure stamped BEFORE the invocation (a genuinely older one) still
    # resolves.
    older = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(T0 - 10))
    marker_path.write_text(json.dumps({
        "at": older, "events": {
            "stop": {"at": older, "error": "older failure", "base_url": "u"},
        }}))
    msh._clear_events(("stop",), before=T0 + 0.8)
    assert not marker_path.exists()


def test_fractional_ts_same_second_survive_and_clear(tmp_path, monkeypatch):
    """round 17 (agy SHOULD-FIX): round 16 added a fractional `ts` stamp that was
    never tested. A failure stamped just AFTER the invocation start survives; one
    stamped just BEFORE clears. And (round 17 NIT) a malformed boolean `ts` must
    NOT be read as the integer stamp 1 — it falls through to the `at` stamp."""
    import importlib.util
    import time as _t
    from importlib.machinery import SourceFileLoader

    loader = SourceFileLoader("msh2", str(HOOK))
    spec = importlib.util.spec_from_loader("msh2", loader)
    msh = importlib.util.module_from_spec(spec)
    loader.exec_module(msh)

    marker_path = tmp_path / "data" / "sync-hook-last-error"
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(msh, "_marker_path", lambda: marker_path)

    before = 1_800_000_000.5
    future_at = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(1_800_000_600))

    def _write(ts, at="unparseable"):
        marker_path.write_text(json.dumps({
            "at": at,
            "events": {"stop": {"ts": ts, "at": at, "error": "f", "base_url": "u"}}}))

    # Same-second NEWER fractional ts (ts > before): must survive.
    _write(before + 0.3)
    msh._clear_events(("stop",), before=before)
    assert marker_path.exists(), "same-second newer fractional ts must survive"

    # Same-second OLDER fractional ts (ts < before): must clear.
    _write(before - 0.3)
    msh._clear_events(("stop",), before=before)
    assert not marker_path.exists(), "same-second older fractional ts must clear"

    # Boolean ts must NOT resolve as stamp 1; it falls through to a NEWER `at`
    # stamp, so the fresh failure survives.
    _write(True, at=future_at)
    msh._clear_events(("stop",), before=before)
    assert marker_path.exists(), "boolean ts must not be read as the integer 1"

    # NaN / ±Infinity / out-of-float-range int (10**400 overflows isfinite) are
    # not real stamps: they fall through to the (future) `at` and must neither
    # clear the marker nor crash the hook.
    for bad in (float("nan"), float("inf"), float("-inf"), 10 ** 400):
        _write(bad, at=future_at)
        msh._clear_events(("stop",), before=before)
        assert marker_path.exists(), f"invalid ts {bad!r} must not clear the marker"
