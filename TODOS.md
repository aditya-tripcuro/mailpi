# TODOS

## Infrastructure

### In-app lock for Docker installs

**What:** Give Docker installs the same unlock, lock and `423 locked` behavior as bare metal, using a privileged gate container (`/dev/fuse` + `SYS_ADMIN`, or LUKS through a host helper).

**Why:** Docker v1 ships with no in-app lock (eng-review R3). Docker users get only the protection of whatever disk encryption they set up on the host.

**Context:** The design doc is the gateway design doc (kept outside this repo); see R3 option B and the bare-metal design in R2 (gate + app units) and R8 (`mailpi-vaultd`). The shortcut is logged as decision `6cff111a-2de8-42b2-bea8-08783335296d`, and code marks the cut corners with `gstack-shortcut(dec-6cff111a-2de8-42b2-bea8-08783335296d)`. Pros: feature parity and one threat model. Cons: a privileged container, fragile mount propagation, about 3 days of human effort. Upgrade trigger: a Docker user asks for it, or rootless FUSE in containers becomes reliable.

**Effort:** L
**Priority:** P3
**Depends on:** Milestone 2 bare-metal gate and `mailpi-vaultd` shipped.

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
