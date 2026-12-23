#!/usr/bin/env bash
# install.sh — one-command installer for Mailpi by Tripcuro.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/tripcuro/mailpi/main/scripts/install.sh | bash
#   bash scripts/install.sh        # from an existing checkout
#
# Flags:
#   --dry-run    print every action prefixed "DRY-RUN:"; write nothing; exit 0
#                (read-only env/dep checks still run and may exit 2/3)
#   --yes        non-interactive: auto-accept the only optional action
#                (installing uv via its official user-level installer).
#                Required when stdin is not a tty (e.g. curl | bash).
#   --repo URL   clone source (default https://github.com/tripcuro/mailpi)
#   --branch N   clone branch (default main)
#   --no-doctor  skip the final mailpi-doctor acceptance run
#
# Exit codes: 0 success · 1 install/doctor failure · 2 missing dependency ·
#             3 unsupported environment · 4 conflict/refusal.
#
# Safety: never runs sudo; every filesystem write and every systemd/loginctl
# state change goes through run() below, which no-ops under --dry-run.
#
# B3 (truncation-proof): everything executable lives inside a function. The
# only top-level statements in this file are function/variable definitions
# and the final line, which must be exactly:  main "$@"
# A curl-piped download that gets cut off before that line therefore defines
# functions but calls nothing — a safe no-op.

set -euo pipefail

DRY_RUN=0
ASSUME_YES=0
REPO="https://github.com/tripcuro/mailpi"
BRANCH="main"
NO_DOCTOR=0

# run(): the single chokepoint for every filesystem write and every
# systemd/loginctl state change. Under --dry-run it prints and does nothing;
# otherwise it executes its arguments verbatim.
run() {
    if [ "${DRY_RUN}" -eq 1 ]; then
        echo "DRY-RUN: $*"
        return 0
    fi
    "$@"
}

banner() {
    cat <<'EOF'
 __  __       _ _       _
|  \/  | __ _(_) |_ __ (_)
| |\/| |/ _` | | | '_ \| |
| |  | | (_| | | | |_) | |
|_|  |_|\__,_|_|_| .__/|_|
                 |_|
Mailpi by Tripcuro
EOF
}

check_env() {
    if [ "${EUID}" -eq 0 ]; then
        echo "ERROR: do not run this installer as root — Mailpi data lives in a user home." >&2
        echo "Log in as the target (non-root) user and re-run." >&2
        exit 3
    fi

    if [ "$(uname -s)" != "Linux" ]; then
        echo "ERROR: Mailpi only supports Linux (found: $(uname -s))." >&2
        exit 3
    fi

    if ! systemctl --user show-environment >/dev/null 2>&1; then
        echo "ERROR: no usable user systemd session." >&2
        echo "Log in as the target user over ssh/console, not via \`sudo su\`." >&2
        exit 3
    fi
}

check_deps() {
    local missing=0

    if ! command -v git >/dev/null 2>&1; then
        echo "ERROR: 'git' is required. Install it, e.g.: sudo apt install git" >&2
        missing=1
    fi
    if ! command -v curl >/dev/null 2>&1; then
        echo "ERROR: 'curl' is required. Install it, e.g.: sudo apt install curl" >&2
        missing=1
    fi
    if ! command -v mbsync >/dev/null 2>&1; then
        echo "ERROR: 'mbsync' is required for IMAP sync." >&2
        echo "Install it: sudo apt install isync" >&2
        missing=1
    fi
    if [ "${missing}" -eq 1 ]; then
        exit 2
    fi

    if ! command -v himalaya >/dev/null 2>&1; then
        echo "WARN: 'himalaya' not found — sync and reading mail will work, but" >&2
        echo "      sending/flagging messages needs it. Install pointer:" >&2
        echo "      https://github.com/pimalaya/himalaya#installation" >&2
    fi

    ensure_uv
}

ensure_uv() {
    # M4: uv (whether already installed or installed below by the official
    # installer) commonly lives in ~/.local/bin, which a fresh non-interactive
    # shell (e.g. a freshly spawned systemd/ssh session) may not have on PATH.
    # Prepend it unconditionally so every subsequent `run uv ...` call in this
    # script (notably sync_deps) resolves, regardless of which branch below
    # is taken.
    case ":${PATH}:" in
        *":${HOME}/.local/bin:"*) ;;
        *) export PATH="${HOME}/.local/bin:${PATH}" ;;
    esac

    if command -v uv >/dev/null 2>&1; then
        _symlink_uv_if_needed
        return 0
    fi

    local installer_url="https://astral.sh/uv/install.sh"
    local installer_cmd="curl -LsSf ${installer_url} | sh"

    # H1: always print the exact command and its source URL before running it,
    # even under --yes.
    echo "Mailpi needs 'uv' (Python package/toolchain manager), which is not installed."
    echo "Source: ${installer_url}"
    echo "Command: ${installer_cmd}"

    local proceed=0
    if [ "${ASSUME_YES}" -eq 1 ]; then
        proceed=1
    elif [ -r /dev/tty ]; then
        local reply=""
        printf 'Install uv now? [y/N] ' > /dev/tty
        read -r reply < /dev/tty || reply=""
        case "${reply}" in
            y|Y|yes|YES) proceed=1 ;;
            *) proceed=0 ;;
        esac
    else
        echo "ERROR: no tty to confirm and --yes not given; re-run with --yes to" >&2
        echo "       auto-accept installing uv." >&2
        exit 2
    fi

    if [ "${proceed}" -ne 1 ]; then
        echo "ERROR: uv is required; declined to install it." >&2
        exit 2
    fi

    if [ "${DRY_RUN}" -eq 1 ]; then
        echo "DRY-RUN: ${installer_cmd}"
    else
        curl -LsSf "${installer_url}" | sh
    fi

    _symlink_uv_if_needed
}

_symlink_uv_if_needed() {
    local target="${HOME}/.local/bin/uv"
    # R3-S1: the unit's `ExecStart=%h/.local/bin/uv` needs an executable
    # FILE at this path, not merely a path that `[ -e ]` resolves. A
    # dangling symlink ([ -L ] true, [ -e ] false — its target was moved/
    # removed) must not short-circuit here, and neither must a directory or
    # a non-executable file left behind by something else: either would
    # make mailpi-web.service fail with 203/EXEC even though sync reported
    # success. Only an executable regular file (symlinks resolved) counts
    # as already usable.
    if [ -f "${target}" ] && [ -x "${target}" ]; then
        return 0
    fi
    if [ -L "${target}" ]; then
        # R4-N1: [ -L ] is true for ANY symlink at target, not just a
        # dangling one — including a symlink that resolves to a directory
        # or to a non-executable file. All of those are safe to drop here:
        # the [ -f ] && [ -x ] check above already resolves symlinks, so if
        # we got this far the symlink isn't already pointing at a usable
        # executable file, and relinking it below is always correct.
        run rm -f "${target}"
    elif [ -e "${target}" ]; then
        # Exists but is neither an executable file nor a symlink (e.g. a
        # directory, or a non-executable regular file) — unknown user
        # data. Do not clobber it; fail with a clear conflict error.
        echo "ERROR: ${target} exists but is not an executable file (and not a symlink) — refusing to overwrite. Remove or fix it, then re-run." >&2
        exit 4
    fi
    local resolved
    resolved="$(command -v uv 2>/dev/null || true)"
    if [ -n "${resolved}" ]; then
        run mkdir -p "${HOME}/.local/bin"
        run ln -s "${resolved}" "${target}"
    fi
}

resolve_source() {
    local install_dir="${HOME}/mailpi"
    local self_path=""
    local self_dir=""

    if [ -n "${BASH_SOURCE[0]:-}" ] && self_path="$(realpath "${BASH_SOURCE[0]}" 2>/dev/null)"; then
        self_dir="$(dirname "${self_path}")"
        self_dir="$(dirname "${self_dir}")"  # scripts/ -> repo root
    fi

    if [ -n "${self_dir}" ] && [ -f "${self_dir}/pyproject.toml" ] \
        && grep -q '^name = "mailpi"' "${self_dir}/pyproject.toml" 2>/dev/null; then
        local checkout_real install_real
        checkout_real="$(realpath "${self_dir}")"
        if [ -e "${install_dir}" ] || [ -L "${install_dir}" ]; then
            install_real="$(realpath "${install_dir}" 2>/dev/null || echo "${install_dir}")"
        else
            install_real=""
        fi

        if [ -n "${install_real}" ] && [ "${checkout_real}" = "${install_real}" ]; then
            echo "Using checkout at ${checkout_real} (already ${install_dir})."
            return 0
        elif ! { [ -e "${install_dir}" ] || [ -L "${install_dir}" ]; }; then
            run ln -s "${checkout_real}" "${install_dir}"
            return 0
        else
            echo "ERROR: ${install_dir} already exists and is not this checkout (${checkout_real})." >&2
            echo "Move or remove ${install_dir}, or symlink it to your checkout, and re-run." >&2
            exit 4
        fi
    fi

    # Curl-piped (or BASH_SOURCE unusable): reuse an existing mailpi checkout,
    # refuse a foreign directory, or clone fresh. Never `git pull` an existing
    # checkout.
    if [ -f "${install_dir}/pyproject.toml" ] \
        && grep -q '^name = "mailpi"' "${install_dir}/pyproject.toml" 2>/dev/null; then
        echo "Reusing existing checkout at ${install_dir}."
        return 0
    elif [ -e "${install_dir}" ] || [ -L "${install_dir}" ]; then
        echo "ERROR: ${install_dir} already exists and is not a Mailpi checkout." >&2
        echo "Move or remove it, or symlink it to a Mailpi checkout, and re-run." >&2
        exit 4
    else
        run git clone --branch "${BRANCH}" -- "${REPO}" "${install_dir}"
    fi
}

sync_deps() {
    run uv sync --project "${HOME}/mailpi"
}

install_units() {
    run mkdir -p "${HOME}/.config/systemd/user"

    local repo_units="${HOME}/mailpi/systemd"
    local dest_dir="${HOME}/.config/systemd/user"
    local unit
    for unit in \
        mailpi-index.service mailpi-index.timer \
        mailpi-maintenance.service mailpi-maintenance.timer \
        mailpi-prune.service mailpi-prune.timer \
        mailpi-web.service \
        mbsync.service mbsync.timer
    do
        local src="${repo_units}/${unit}"
        local dst="${dest_dir}/${unit}"
        if [ -f "${dst}" ] && cmp -s "${src}" "${dst}"; then
            echo "${unit}: up to date"
        elif [ -f "${dst}" ]; then
            # M6: find the first free .bak.<ts>[.N] name so a rerun within the
            # same second never clobbers a prior backup.
            local ts backup n
            ts="$(date +%s)"
            backup="${dst}.bak.${ts}"
            n=0
            while [ -e "${backup}" ] || [ -L "${backup}" ]; do
                n=$((n + 1))
                backup="${dst}.bak.${ts}.${n}"
            done
            run cp "${dst}" "${backup}"
            # M5: never write through a symlink — if dst is a symlink, drop
            # the link itself before copying the real file into place.
            if [ -L "${dst}" ]; then
                run rm -f "${dst}"
            fi
            run cp "${src}" "${dst}"
        else
            if [ -L "${dst}" ]; then
                run rm -f "${dst}"
            fi
            run cp "${src}" "${dst}"
        fi
    done

    run systemctl --user daemon-reload
}

enable_units() {
    run systemctl --user enable --now \
        mailpi-web.service mbsync.timer mailpi-prune.timer \
        mailpi-maintenance.timer mailpi-index.timer
    echo "Note: mbsync runs are harmless no-ops until the first account is added in the UI."
}

enable_linger() {
    local target_user="${USER:-$(id -un)}"
    if ! run loginctl enable-linger "${target_user}"; then
        echo "WARN: could not enable linger automatically (some polkit configs require auth)." >&2
        echo "      Run manually: loginctl enable-linger ${target_user}" >&2
    fi
}

wait_health() {
    # R2-S4: mailpi-web.service hardcodes Environment=MAILPI_WEB_PORT=9999
    # and does NOT inherit this installer shell's environment, so that
    # Environment= line — not any MAILPI_WEB_PORT the installer happens to
    # see — is the source of truth for the port the unit actually listens
    # on. Polling/printing an installer-shell env var here would silently
    # diverge from it on a fresh install.
    local port=9999
    local url="http://127.0.0.1:${port}/healthz"

    if [ "${DRY_RUN}" -eq 1 ]; then
        echo "DRY-RUN: poll ${url} until healthy"
        return 0
    fi

    local elapsed=0
    local budget=60
    local interval=2
    while [ "${elapsed}" -lt "${budget}" ]; do
        if curl -fsS "${url}" >/dev/null 2>&1; then
            echo "mailpi-web is healthy (${url})."
            return 0
        fi
        sleep "${interval}"
        elapsed=$((elapsed + interval))
    done

    echo "ERROR: mailpi-web did not become healthy within ${budget}s." >&2
    echo "Hint: journalctl --user -u mailpi-web -n 50" >&2
    exit 1
}

print_next_steps() {
    echo
    echo "==== Next steps ===="

    # R2-S4: same source-of-truth note as wait_health() above — the unit's
    # Environment=MAILPI_WEB_PORT=9999 governs, not this shell's env var.
    local port=9999
    local dnsname=""
    if command -v tailscale >/dev/null 2>&1; then
        dnsname="$(tailscale status --json 2>/dev/null | grep -o '"DNSName":[[:space:]]*"[^"]*"' | head -n1 | cut -d'"' -f4 || true)"
    fi

    if [ -n "${dnsname}" ]; then
        local magicdns="${dnsname%.}"
        echo "Expose Mailpi over your tailnet:"
        echo "  tailscale serve --bg --https=443 http://127.0.0.1:${port}"
        echo "Then open: https://${magicdns}/ui/setup"
    elif command -v tailscale >/dev/null 2>&1; then
        echo "Tailscale is installed but not logged in / has no DNSName yet (run 'tailscale up')."
        echo "Until then, use a loopback SSH tunnel from another machine:"
        echo "  ssh -L ${port}:127.0.0.1:${port} <pi>"
        echo "  then open: http://127.0.0.1:${port}/ui/setup"
    else
        echo "Tailscale not detected. Install it for remote/mobile access:"
        echo "  https://tailscale.com/download"
        echo "Until then, use a loopback SSH tunnel from another machine:"
        echo "  ssh -L ${port}:127.0.0.1:${port} <pi>"
        echo "  then open: http://127.0.0.1:${port}/ui/setup"
    fi

    echo
    echo "Bootstrap agent token (single-use, 24h) appears on first web start at:"
    echo "  ${HOME}/.local/share/mailpi/bootstrap-token"
    echo
    echo "Note: linger (enabled above) keeps user services running without a login session."
}

run_doctor() {
    if [ "${NO_DOCTOR}" -eq 1 ] || [ "${DRY_RUN}" -eq 1 ]; then
        return 0
    fi
    exec "${HOME}/mailpi/bin/mailpi-doctor"
}

_on_exit() {
    local rc=$?
    if [ "${rc}" -ne 0 ]; then
        echo "Install did not complete (exit ${rc}). Fix the issue and re-run — every step is idempotent." >&2
    fi
}

_parse_args() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --dry-run) DRY_RUN=1 ;;
            --yes) ASSUME_YES=1 ;;
            --repo)
                # R2-N1: reject a missing, empty, or flag-like next token
                # (e.g. `--repo --yes`, where --yes is swallowed as the
                # value and --repo silently clones the default REPO).
                if [ $# -lt 2 ] || [ -z "$2" ]; then
                    echo "ERROR: --repo requires a value" >&2
                    exit 1
                fi
                case "$2" in
                    -*)
                        echo "ERROR: --repo requires a value, got flag-like '$2'" >&2
                        exit 1
                        ;;
                esac
                shift
                REPO="$1"
                ;;
            --branch)
                if [ $# -lt 2 ] || [ -z "$2" ]; then
                    echo "ERROR: --branch requires a value" >&2
                    exit 1
                fi
                case "$2" in
                    -*)
                        echo "ERROR: --branch requires a value, got flag-like '$2'" >&2
                        exit 1
                        ;;
                esac
                shift
                BRANCH="$1"
                ;;
            --no-doctor) NO_DOCTOR=1 ;;
            *)
                echo "ERROR: unknown argument: $1" >&2
                echo "Usage: install.sh [--dry-run] [--yes] [--repo URL] [--branch NAME] [--no-doctor]" >&2
                exit 1
                ;;
        esac
        shift
    done
}

main() {
    _parse_args "$@"
    trap _on_exit EXIT

    banner
    check_env
    check_deps
    resolve_source
    sync_deps
    install_units
    enable_units
    enable_linger
    wait_health
    print_next_steps
    run_doctor
}

main "$@"
