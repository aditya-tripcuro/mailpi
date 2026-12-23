"""Behavioral tests for scripts/install.sh.

These never touch real systemd, real uv/git/mbsync, or the network: every
external binary the script calls is a recording shim on a throwaway PATH,
and HOME is a tmp dir. The dry-run test and the truncation test (B3) are the
real enforcement that the script never writes outside of its single `run()`
chokepoint and never executes anything past a truncated download.
"""
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).parents[1]
SCRIPT = REPO / "scripts" / "install.sh"
BASH = shutil.which("bash") or "/bin/bash"

# Core (non-shimmed) utilities install.sh needs that must keep resolving to
# the real host binaries even when a shimmed "app" binary (mbsync, himalaya,
# tailscale, git, curl, uv, systemctl, loginctl, sudo) is deliberately
# removed from the shim dir to test a missing-dependency path. Without this,
# PATH would need a host fallback directory (e.g. /usr/bin) that *also*
# contains the real mbsync etc., defeating the "missing" simulation.
_CORE_TOOLS = [
    "cat",
    "chmod",
    "cmp",
    "cp",
    "cut",
    "date",
    "dirname",
    "grep",
    "head",
    "id",
    "ln",
    "mkdir",
    "realpath",
    "rm",
    "sh",
    "sleep",
    "uname",
]
UNIT_NAMES = [
    "mailpi-index.service",
    "mailpi-index.timer",
    "mailpi-maintenance.service",
    "mailpi-maintenance.timer",
    "mailpi-prune.service",
    "mailpi-prune.timer",
    "mailpi-web.service",
    "mbsync.service",
    "mbsync.timer",
]

_SHIM_TEMPLATE = """#!/bin/bash
echo "$0 $*" >> "$HOME/calls.log"
case "$(basename "$0")" in
  curl)
    echo '{{"ok":true}}'
    ;;
  systemctl)
    if [ "$1" = "show-environment" ]; then
      echo "LANG=C.UTF-8"
    fi
    ;;
esac
exit 0
"""

_SUDO_SHIM = """#!/bin/bash
echo "SUDO-INVOKED" >> "$HOME/calls.log"
exit 1
"""

SHIMMED_BINS = [
    "systemctl",
    "loginctl",
    "curl",
    "uv",
    "git",
    "mbsync",
    "himalaya",
    "tailscale",
]


class FakeEnv:
    def __init__(self, tmp_path: Path):
        self.tmp_path = tmp_path
        self.home = tmp_path / "home"
        self.bin = tmp_path / "bin"
        self.core = tmp_path / "core"
        self.home.mkdir(parents=True, exist_ok=True)
        self.bin.mkdir(parents=True, exist_ok=True)
        self.core.mkdir(parents=True, exist_ok=True)
        for name in SHIMMED_BINS:
            self._write_shim(name, _SHIM_TEMPLATE)
        self._write_shim("sudo", _SUDO_SHIM)
        for tool in _CORE_TOOLS:
            real = shutil.which(tool)
            assert real, f"host is missing required core utility {tool!r}"
            (self.core / tool).symlink_to(real)

    def _write_shim(self, name: str, content: str) -> None:
        path = self.bin / name
        path.write_text(content)
        path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

    def remove_shim(self, name: str) -> None:
        (self.bin / name).unlink()

    @property
    def env(self) -> dict:
        return {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:{self.core}",
            "USER": os.environ.get("USER", "testuser"),
        }

    def run(self, *args: str, cwd: Path = REPO, timeout: int = 30) -> subprocess.CompletedProcess:
        return subprocess.run(
            [BASH, str(SCRIPT), *args],
            env=self.env,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def calls_log(self) -> str:
        path = self.home / "calls.log"
        return path.read_text() if path.exists() else ""

    def unit_dir(self) -> Path:
        return self.home / ".config" / "systemd" / "user"


@pytest.fixture()
def fake_env(tmp_path) -> FakeEnv:
    return FakeEnv(tmp_path)


def test_bash_syntax():
    result = subprocess.run(
        ["bash", "-n", str(SCRIPT)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_main_is_last_line():
    lines = [l for l in SCRIPT.read_text().splitlines() if l.strip()]
    assert lines[-1] == 'main "$@"'


def test_truncation_is_safe(fake_env):
    """B3: a script truncated before the final `main "$@"` line must be a
    pure no-op — it only ever defines functions at the top level."""
    full_text = SCRIPT.read_text()
    lines = full_text.splitlines()
    # Drop the trailing `main "$@"` line (and any trailing blank lines).
    while lines and not lines[-1].strip():
        lines.pop()
    assert lines[-1] == 'main "$@"'
    truncated = "\n".join(lines[:-1]) + "\n"

    truncated_script = fake_env.tmp_path / "truncated_install.sh"
    truncated_script.write_text(truncated)

    result = subprocess.run(
        [BASH, str(truncated_script), "--dry-run", "--yes"],
        env=fake_env.env,
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=30,
    )
    # Defining functions and never calling main should exit 0 and do nothing.
    assert result.returncode == 0
    assert not (fake_env.home / "mailpi").exists()
    assert not (fake_env.home / ".config").exists()
    calls = fake_env.calls_log()
    assert calls == ""


# M10: calls.log records EVERY invocation of a shimmed binary, regardless of
# whether it went through run() (the single write chokepoint, which no-ops
# under --dry-run). A handful of read-only env/dependency probes
# deliberately bypass run() and execute for real even under --dry-run (see
# install.sh's own doc comment); everything else reaching calls.log under
# --dry-run is a bug.
_DRY_RUN_ALLOWED_CALLS = (
    re.compile(r"/systemctl --user show-environment$"),
    re.compile(r"/tailscale status(\s+--json)?$"),
    re.compile(r"/command -v\b"),
)

_WRITE_CLASS_SUBSTRINGS = (
    "cp ",
    "mkdir",
    "ln -s",
    "enable --now",
    "daemon-reload",
    "enable-linger",
    "uv sync",
    "git clone",
)


def test_dry_run_writes_nothing(fake_env):
    result = fake_env.run("--dry-run", "--yes")
    assert result.returncode == 0, result.stdout + result.stderr

    entries = {p.name for p in fake_env.home.iterdir()}
    assert entries == {"calls.log"}

    out = result.stdout
    assert "DRY-RUN:" in out
    assert "Mailpi by Tripcuro" in out
    assert "Next steps" in out

    # The real enforcement: a mutating command that bypasses run() must
    # still show up here and must fail the test, even though stdout alone
    # (checked above) would look identical either way.
    calls = fake_env.calls_log()
    lines = [l for l in calls.splitlines() if l.strip()]
    assert lines, "expected at least the read-only env/dep probes to run"
    for line in lines:
        assert any(pat.search(line) for pat in _DRY_RUN_ALLOWED_CALLS), (
            f"--dry-run executed a command not on the read-only allowlist: {line!r}\n"
            f"full calls.log:\n{calls}"
        )
        for marker in _WRITE_CLASS_SUBSTRINGS:
            assert marker not in line, (
                f"--dry-run executed a write-class command ({marker!r} found in {line!r})"
            )


def test_install_copies_units_and_enables(fake_env):
    result = fake_env.run("--yes", "--no-doctor")
    assert result.returncode == 0, result.stdout + result.stderr

    unit_dir = fake_env.unit_dir()
    for name in UNIT_NAMES:
        installed = unit_dir / name
        assert installed.exists(), f"missing {name}"
        assert installed.read_bytes() == (REPO / "systemd" / name).read_bytes()

    calls = fake_env.calls_log()
    assert "daemon-reload" in calls
    enable_lines = [l for l in calls.splitlines() if "enable --now" in l]
    assert len(enable_lines) == 1
    assert (
        "mailpi-web.service mbsync.timer mailpi-prune.timer "
        "mailpi-maintenance.timer mailpi-index.timer" in enable_lines[0]
    )
    assert "enable-linger" in calls


def test_rerun_is_idempotent(fake_env):
    first = fake_env.run("--yes", "--no-doctor")
    assert first.returncode == 0, first.stdout + first.stderr

    unit_dir = fake_env.unit_dir()
    before = {p.name: p.read_bytes() for p in unit_dir.iterdir()}

    second = fake_env.run("--yes", "--no-doctor")
    assert second.returncode == 0, second.stdout + second.stderr

    after = {p.name: p.read_bytes() for p in unit_dir.iterdir()}
    assert before == after
    bak_files = [n for n in after if ".bak." in n]
    assert bak_files == []


def test_modified_unit_backed_up_not_lost(fake_env):
    first = fake_env.run("--yes", "--no-doctor")
    assert first.returncode == 0, first.stdout + first.stderr

    unit_dir = fake_env.unit_dir()
    target = unit_dir / "mailpi-web.service"
    corrupted = b"# corrupted by test\n"
    target.write_bytes(corrupted)

    second = fake_env.run("--yes", "--no-doctor")
    assert second.returncode == 0, second.stdout + second.stderr

    bak_candidates = [
        p for p in unit_dir.iterdir() if p.name.startswith("mailpi-web.service.bak.")
    ]
    assert len(bak_candidates) == 1
    assert bak_candidates[0].read_bytes() == corrupted
    assert target.read_bytes() == (REPO / "systemd" / "mailpi-web.service").read_bytes()


def test_never_sudo(fake_env):
    result = fake_env.run("--yes", "--no-doctor")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SUDO-INVOKED" not in fake_env.calls_log()


def test_refuses_foreign_mailpi_dir(fake_env):
    foreign = fake_env.home / "mailpi"
    foreign.mkdir()
    (foreign / "README.txt").write_text("not mailpi")

    # Invoke via `bash -c "$(cat script)"` so BASH_SOURCE is unusable and
    # resolve_source falls into its curl-piped branch (mode 2), which is the
    # branch that inspects an existing ~/mailpi directory.
    script_text = SCRIPT.read_text()
    result = subprocess.run(
        [BASH, "-c", script_text, "install.sh", "--yes", "--no-doctor"],
        env=fake_env.env,
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 4
    combined = result.stdout + result.stderr
    assert "already exists" in combined


def test_missing_mbsync_exits_2(fake_env):
    fake_env.remove_shim("mbsync")
    result = fake_env.run("--yes", "--no-doctor")
    assert result.returncode == 2
    combined = result.stdout + result.stderr
    assert "isync" in combined
    assert "sudo apt install" in combined


def test_fresh_clone_installs_correct_unit_paths(fake_env):
    """S7(a): regression test for M1. On a genuine fresh-clone install (no
    pre-existing ~/mailpi, AND BASH_SOURCE unusable so resolve_source cannot
    take the "symlink my own checkout" shortcut — it must go through the
    real `git clone` branch), the installed mailpi-index.service must
    reference %h/mailpi/, never the %h/mailpi-live/ outlier that broke the
    index timer (203/EXEC) on every fresh install."""
    git_shim = f"""#!/bin/bash
echo "$0 $*" >> "$HOME/calls.log"
if [ "$1" = "clone" ]; then
    shift
    while [ "$1" != "--" ]; do shift; done
    shift
    repo="$1"
    dest="$2"
    mkdir -p "$dest"
    cp -r "{REPO}/systemd" "$dest/systemd"
    cp "{REPO}/pyproject.toml" "$dest/pyproject.toml"
fi
exit 0
"""
    git_path = fake_env.bin / "git"
    git_path.write_text(git_shim)
    git_path.chmod(
        git_path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH
    )

    # Invoke via `bash -c "$(cat script)"` so BASH_SOURCE is unusable —
    # resolve_source must fall into the curl-piped branch, and since
    # ~/mailpi does not exist, that branch's only option is `git clone`.
    script_text = SCRIPT.read_text()
    result = subprocess.run(
        [BASH, "-c", script_text, "install.sh", "--yes", "--no-doctor"],
        env=fake_env.env,
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    calls = fake_env.calls_log()
    assert "clone" in calls, f"the fresh-clone path must actually invoke git clone; calls.log:\n{calls}"

    installed = fake_env.unit_dir() / "mailpi-index.service"
    assert installed.exists(), "mailpi-index.service must be installed"
    text = installed.read_text()
    assert "%h/mailpi/" in text
    assert "%h/mailpi-live/" not in text


def test_uv_absent_flow_reaches_uv_sync_via_local_bin(fake_env):
    """S7(b): regression test for M4. With no `uv` anywhere on PATH, the
    official installer (shimmed here to behave like the real
    astral.sh/uv/install.sh — it writes a usable binary straight to
    ~/.local/bin/uv) runs, and the rest of the script — notably
    sync_deps()'s `uv sync` — must still resolve that binary even though
    ~/.local/bin was never on PATH to begin with."""
    fake_env.remove_shim("uv")

    curl_shim = """#!/bin/bash
echo "$0 $*" >> "$HOME/calls.log"
case "$*" in
  *astral.sh/uv/install.sh*)
    cat <<'INSTALLER_EOF'
mkdir -p "$HOME/.local/bin"
cat > "$HOME/.local/bin/uv" <<'UV_EOF'
#!/bin/bash
echo "UV_INVOKED $0 $* PATH=$PATH" >> "$HOME/calls.log"
exit 0
UV_EOF
chmod +x "$HOME/.local/bin/uv"
INSTALLER_EOF
    ;;
  *)
    echo '{"ok":true}'
    ;;
esac
exit 0
"""
    curl_path = fake_env.bin / "curl"
    curl_path.write_text(curl_shim)
    curl_path.chmod(
        curl_path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH
    )

    result = fake_env.run("--yes", "--no-doctor")
    assert result.returncode == 0, result.stdout + result.stderr

    installed_uv = fake_env.home / ".local" / "bin" / "uv"
    assert installed_uv.exists(), "the (shimmed) official installer must write ~/.local/bin/uv"

    calls = fake_env.calls_log()
    uv_invocations = [l for l in calls.splitlines() if l.startswith("UV_INVOKED")]
    assert uv_invocations, f"uv sync must have reached the ~/.local/bin/uv binary; calls.log:\n{calls}"
    sync_calls = [l for l in uv_invocations if " sync " in l or l.endswith(" sync")]
    assert sync_calls, f"expected a `uv sync` invocation; got:\n{uv_invocations}"
    assert str(fake_env.home / ".local" / "bin") in sync_calls[0], (
        f"uv sync must resolve via ~/.local/bin on PATH; invocation was: {sync_calls[0]!r}"
    )


def test_dangling_local_bin_uv_symlink_is_repaired(fake_env):
    """SF2: regression test for the R2 dangling-~/.local/bin/uv-symlink
    repair in _symlink_uv_if_needed(). Even though a working `uv` shim is
    already on PATH (the default fake_env fixture), a dangling symlink left
    at ~/.local/bin/uv (its old target moved/removed) must not short-
    circuit as "already usable" — mailpi-web.service's
    `ExecStart=%h/.local/bin/uv` needs a resolving executable there. If the
    repair in install.sh were removed (reverting to a bare `[ -e ]` check,
    which is false for a dangling symlink, OR skipping the relink
    entirely), this symlink would either stay dangling or never get
    created/replaced — this test fails either way."""
    local_bin = fake_env.home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    target = local_bin / "uv"
    target.symlink_to(local_bin / "does-not-exist-anymore")
    assert target.is_symlink() and not target.exists(), "fixture setup: must start as a dangling symlink"

    result = fake_env.run("--yes", "--no-doctor")
    assert result.returncode == 0, result.stdout + result.stderr

    assert target.is_symlink(), "~/.local/bin/uv should still be a symlink after repair"
    assert target.exists(), "~/.local/bin/uv must no longer be dangling"
    resolved_shim = fake_env.bin / "uv"
    assert target.resolve() == resolved_shim.resolve(), (
        f"expected ~/.local/bin/uv to resolve to the PATH uv shim {resolved_shim}, "
        f"got {target.resolve()}"
    )


@pytest.mark.parametrize("conflict_kind", ["non_exec_file", "directory"])
def test_conflicting_local_bin_uv_refuses_and_exits_4(fake_env, conflict_kind):
    """R4-S2: regression test for the conflict/refusal branch of
    _symlink_uv_if_needed(). A non-executable regular file, or a directory,
    left at ~/.local/bin/uv is unknown user data that install.sh must not
    clobber — even though a working `uv` shim is present elsewhere on PATH
    (the default fake_env fixture) and could otherwise satisfy the relink.
    This is a conflict/refusal (exit 4 per the documented exit-code
    taxonomy at the top of install.sh), not a missing-dependency error
    (exit 2) — the dependency is present, the path is just occupied by
    something the script can't safely interpret."""
    local_bin = fake_env.home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    target = local_bin / "uv"
    if conflict_kind == "non_exec_file":
        target.write_text("not a uv binary")
        target.chmod(0o644)
    else:
        target.mkdir()
    before_is_dir = target.is_dir()
    before_mode = target.stat().st_mode

    result = fake_env.run("--yes", "--no-doctor")

    assert result.returncode == 4, result.stdout + result.stderr
    assert not target.is_symlink(), "must not have been replaced with a symlink"
    assert target.is_dir() == before_is_dir, "conflicting path's type must be untouched"
    assert target.stat().st_mode == before_mode, "conflicting path's mode must be untouched"
    if conflict_kind == "non_exec_file":
        assert target.read_text() == "not a uv binary", "conflicting file's contents must be untouched"


def test_symlinked_unit_replaced_without_writing_through_link(fake_env):
    """R2-S2(a) / M5 regression: if a destination unit path is a symlink —
    whether it resolves to a real file elsewhere, or is dangling — a
    reinstall must replace the symlink ITSELF with a plain file, never
    write through the link into whatever (if anything) it points at."""
    first = fake_env.run("--yes", "--no-doctor")
    assert first.returncode == 0, first.stdout + first.stderr

    unit_dir = fake_env.unit_dir()
    target = unit_dir / "mailpi-web.service"
    canonical = (REPO / "systemd" / "mailpi-web.service").read_bytes()

    # --- Case 1: symlink resolving to a real file OUTSIDE unit_dir. ---
    external = fake_env.tmp_path / "external-unit-copy.service"
    external_content = b"# lives outside unit_dir; must stay untouched\n"
    external.write_bytes(external_content)
    target.unlink()
    target.symlink_to(external)

    second = fake_env.run("--yes", "--no-doctor")
    assert second.returncode == 0, second.stdout + second.stderr

    assert not target.is_symlink(), "destination must be a plain file after reinstall"
    assert target.read_bytes() == canonical
    assert external.read_bytes() == external_content, (
        "the symlink's target was written through — it must be untouched"
    )
    bak_candidates = [
        p for p in unit_dir.iterdir() if p.name.startswith("mailpi-web.service.bak.")
    ]
    assert len(bak_candidates) == 1, f"expected exactly one backup, got {bak_candidates}"
    assert bak_candidates[0].read_bytes() == external_content

    # --- Case 2: a DANGLING symlink (its target doesn't exist at all). ---
    target.unlink()
    target.symlink_to(unit_dir / "does-not-exist")

    third = fake_env.run("--yes", "--no-doctor")
    assert third.returncode == 0, third.stdout + third.stderr

    assert not target.is_symlink(), "dangling symlink must be replaced with a plain file"
    assert target.read_bytes() == canonical


def test_same_second_unit_backups_use_distinct_suffixes(fake_env):
    """R2-S2(b) / M6 regression: two reinstalls that each modify
    mailpi-web.service and land in the SAME wall-clock second must produce
    two distinct backups (.bak.<ts> then .bak.<ts>.1) — neither may clobber
    the other. `date +%s` is pinned to a fixed value via a shim (placed on
    fake_env.bin, which precedes the real `date` on PATH) so the collision
    is deterministic rather than racing the real clock."""
    first = fake_env.run("--yes", "--no-doctor")
    assert first.returncode == 0, first.stdout + first.stderr

    unit_dir = fake_env.unit_dir()
    target = unit_dir / "mailpi-web.service"
    canonical = (REPO / "systemd" / "mailpi-web.service").read_bytes()

    date_shim = """#!/bin/bash
echo "$0 $*" >> "$HOME/calls.log"
echo 1700000000
"""
    date_path = fake_env.bin / "date"
    date_path.write_text(date_shim)
    date_path.chmod(date_path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

    content_a = b"# corrupted A\n"
    target.write_bytes(content_a)
    second = fake_env.run("--yes", "--no-doctor")
    assert second.returncode == 0, second.stdout + second.stderr

    bak_first = unit_dir / "mailpi-web.service.bak.1700000000"
    assert bak_first.exists(), "expected a .bak.1700000000 after the first corruption"
    assert bak_first.read_bytes() == content_a
    assert target.read_bytes() == canonical

    content_b = b"# corrupted B, a different payload\n"
    target.write_bytes(content_b)
    third = fake_env.run("--yes", "--no-doctor")
    assert third.returncode == 0, third.stdout + third.stderr

    bak_second = unit_dir / "mailpi-web.service.bak.1700000000.1"
    assert bak_second.exists(), "a same-second collision must fall back to a .N suffix"
    assert bak_second.read_bytes() == content_b
    # Neither backup clobbered the other.
    assert bak_first.read_bytes() == content_a
    assert target.read_bytes() == canonical
