# Security Policy

Mailpi is pre-1.0 software. This document describes which versions receive
security fixes, how to report a vulnerability, what is considered in scope,
and the hardening measures already built into the default deployment.

## Supported versions

Mailpi is pre-1.0 and does not yet maintain parallel release branches.
Security fixes are applied to the latest `main` only. There is no LTS or
backport policy at this stage — users are expected to track `main` (or the
latest tagged release once tagging begins) to receive fixes.

| Version        | Supported          |
| -------------- | ------------------ |
| `main` (latest)| Yes                |
| anything older | No                 |

## Reporting a vulnerability

Please do **not** open a public GitHub issue for security vulnerabilities —
issues are public by default and would disclose the problem before a fix is
available.

Instead, use one of these two channels:

1. **Email**: send details to **security@tripcuro.com**. Include a
   description of the issue, steps to reproduce (or a proof of concept if
   you have one), the affected component/file, and the impact as you
   understand it. PGP is not currently offered; if you need it, say so in
   your initial email and we'll arrange an alternative.
2. **GitHub Private Vulnerability Reporting**: use the "Report a
   vulnerability" button under the repository's Security tab. This opens a
   private advisory thread visible only to maintainers until a fix is
   coordinated.

Either channel works — use whichever is more convenient. We do not require
you to use both.

### What to expect

- **Acknowledgment within 7 days** of your report, including an initial
  assessment of severity and whether it's accepted as a valid issue.
- **Coordinated disclosure within 90 days** of the initial report. We aim to
  ship a fix (or a documented mitigation) and publish an advisory within
  that window. If a fix needs more time, we'll tell you why and give a
  revised estimate rather than go silent.
- Credit in the advisory/changelog if you want it; anonymous reporting is
  also fine, just say so.

We do not currently run a paid bug bounty program.

## Scope

**In scope** — these are the areas we actively want hardened and where
reports are most valuable:

- Authentication, CSRF, and token handling: the UI session cookie flow,
  the double-submit CSRF protection (`X-Mailpi-CSRF` / `csrf_token`),
  bearer-token scopes and rate limiting, and the bootstrap-token lifecycle.
- The webhook egress SSRF gate: anything that lets a webhook subscriber
  cause the server to make a request it shouldn't (bypassing the
  link-local/metadata-range block, DNS-rebinding past the A/AAAA resolve
  check, etc.).
- The mail-HTML sanitizer: any bypass of the bleach allowlist that lets
  rendered mail execute script, load disallowed remote content past the
  per-sender trust/block policy, or otherwise escape the sandboxed render.

**Out of scope** — things we already know about and are not asking for
reports on:

- An attacker who already has root access or arbitrary code execution on
  the Pi itself. As the README's threat model states: secrets-at-rest
  encryption "protects against leaked backups, copied secret dirs, and
  stolen SD images — **not** against an attacker with root or code
  execution on the Pi (the key lives there too)." If you have that level of
  access, you already have everything; no report is needed.
- Pre-authentication version/fingerprint disclosure on `/api/health` and
  `/sw.js`. This is **by design** (tracked as H6) — these endpoints
  intentionally return minimal build/version information before login so
  operators can health-check a loopback-only, Tailscale-fronted instance
  without a round trip through auth. It is not treated as a vulnerability.
- Denial of service against a self-hosted, single-operator instance that
  requires existing network access to the Tailscale-gated loopback bind
  (i.e., you'd already need to be on the tailnet or have a valid session).

If you're not sure whether something is in scope, report it anyway — we'd
rather triage a false positive than miss a real issue.

## Hardening already in place

Mailpi ships with several defaults meant to shrink the attack surface of a
self-hosted single-user deployment:

- **Network exposure**: the application binds to loopback only; the only
  way to reach it over the network is through Tailscale Serve, which
  terminates TLS and authenticates the tailnet device. There is no direct
  public listener.
- **Bootstrap tokens**: the one-time bootstrap token (when present) is
  written to disk with `0600` permissions, is single-use, and expires after
  24 hours. It is never written to logs.
- **Session cookies**: HttpOnly, `Secure`, `SameSite=Lax`, with a bounded
  lifetime, backed by bcrypt password hashing and per-IP rate limiting on
  login attempts.
- **API tokens**: stored as SHA-256 at rest (never plaintext), scoped to
  read/write, individually rate-limited, and optionally time-bound.
- **Secrets at rest**: mail passwords, the LLM API key, and webhook
  signing/encryption secrets are Fernet-encrypted with a key derived via
  HKDF from a local `secret.key` file.

See `README.md` for the full security-model write-up and `AGENTS.md` for
contributor-facing conventions.
