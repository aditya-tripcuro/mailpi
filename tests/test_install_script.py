"""Behavioral tests for scripts/install.sh.

These never touch real systemd, real uv/git/mbsync, or the network: every
external binary the script calls is a recording shim on a throwaway PATH,
and HOME is a tmp dir. The dry-run test and the truncation test (B3) are the
real enforcement that the script never writes outside of its single `run()`
chokepoint and never executes anything past a truncated download.
"""
import os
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
    "cmp",
    "cp",
    "cut",
    "date",
    "dirname",
    "grep",
    "head",
    "ln",
    "mkdir",
    "realpath",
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


def test_dry_run_writes_nothing(fake_env):
    result = fake_env.run("--dry-run", "--yes")
    assert result.returncode == 0, result.stdout + result.stderr

    entries = {p.name for p in fake_env.home.iterdir()}
    assert entries == {"calls.log"}

    out = result.stdout
    assert "DRY-RUN:" in out
    assert "Mailpi by Tripcuro" in out
    assert "Next steps" in out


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
