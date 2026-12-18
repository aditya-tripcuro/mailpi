# TODOS

## Infrastructure

### In-app lock for Docker installs

**What:** Give Docker installs the same unlock, lock and `423 locked` behavior as bare metal, using a privileged gate container (`/dev/fuse` + `SYS_ADMIN`, or LUKS through a host helper).

**Why:** Docker v1 ships with no in-app lock (eng-review R3). Docker users get only the protection of whatever disk encryption they set up on the host.

**Context:** The design doc is the gateway design doc (kept outside this repo); see R3 option B and the bare-metal design in R2 (gate + app units) and R8 (`mailpi-vaultd`). The shortcut is logged as decision `6cff111a-2de8-42b2-bea8-08783335296d`, and code marks the cut corners with `gstack-shortcut(dec-6cff111a-2de8-42b2-bea8-08783335296d)`. Pros: feature parity and one threat model. Cons: a privileged container, fragile mount propagation, about 3 days of human effort. Upgrade trigger: a Docker user asks for it, or rootless FUSE in containers becomes reliable.

**Effort:** L
**Priority:** P3
**Depends on:** Milestone 2 bare-metal gate and `mailpi-vaultd` shipped.

## Auth

### Email as a second factor

**What:** Offer a code sent by email as a 2FA option next to the authenticator app and backup codes.

**Why:** The owner asked for it (CEO review 2, 2026-11-27). Some users have no authenticator app.

**Context:** Deferred in CEO-2 decision C2 (answer Q2). Sending mail needs SMTP credentials, which live inside the encrypted volume (D6), so no code can be sent while the box is locked. Workable version: email codes only for logins while unlocked; the authenticator or a backup code at unlock. The rejected alternative kept one sender's credentials outside the volume, which weakens D6.

**Effort:** S
**Priority:** P2
**Depends on:** CEO-2 C1 (passphrase + TOTP) shipped.

## Distribution

### Native Windows and macOS ports (no Linux VM)

**What:** Run natively on Windows and macOS and ship real desktop packages (.exe/.msi, .app/.dmg, AppImage), instead of the Linux core inside WSL2 (Windows) or a Lima VM (macOS).

**Why:** No hidden VM (about 1 GB) starting with the OS; installs feel like a normal desktop app.

**Context:** CEO-2 decision C3 (answer Q6, 2026-11-27): ship "Linux core on every OS" now, with this TODO for native ports. A native port must replace mbsync with built-in IMAP sync and the gocryptfs/LUKS volume with app-level or OS-native encryption, which reopens approved D6 (one owner-unlocked encrypted volume). It must keep the same lock semantics: 423 for everyone while locked (D4).

**Effort:** XL
**Priority:** P3
**Depends on:** The Linux-core installers shipped (curl/.deb, winget → WSL2, brew → Lima).

## Design

### Light theme and follow-system appearance

**What:** Add a light palette alongside the current dark one, plus a "follow system" setting, for the React UI and the gate pages.

**Why:** The new UI copies today's dark-only palette (design-review D11). Many open-source users expect a light mode, or for the UI to follow the OS or phone setting.

**Context:** DESIGN.md holds the tokens (`--bg`, `--fg`, `--muted`, `--accent`, `--error`, `--card`, `--border`), mapped 1:1 into the MUI theme, so this is mostly a second token set. Re-check every pair for ≥4.5:1 text contrast and the 8 account colors for ≥3:1 against the new background. Pros: meets open-source expectations. Cons: a second palette to verify on every screen.

**Effort:** M
**Priority:** P3
**Depends on:** DESIGN.md written and Track U theme in place.

## Integrations

### Serve grants as JMAP / read-only IMAP mailboxes

**What:** Serve each grant as a virtual mailbox over JMAP (or a read-only IMAP view), so Thunderbird, a phone or Bahikhata can open a scoped view with no custom client.

**Why:** "A mailbox for any tool" without writing a bespoke integration for each one.

**Context:** This was the office-hours second opinion's "coolest version", listed as Open Question 8 in the gateway design doc (kept outside this repo) (eng-review R14). Every view must enforce `grants.py` and `redact.py` exactly as the API and MCP do. Stalwart's JMAP is a useful reference. Pros: standard clients work. Cons: a large protocol surface and more to audit.

**Effort:** XL
**Priority:** P3
**Depends on:** 1b grants and redaction stable; R8 `mailpi-vaultd` and the milestone 2 gate shipped.

## Completed
