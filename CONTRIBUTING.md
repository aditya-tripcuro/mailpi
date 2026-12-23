# Contributing to Mailpi

Read [AGENTS.md](AGENTS.md) first — conventions, architecture notes, and
gotchas live there; this file won't duplicate them.

## Dev setup

```bash
uv sync                                 # install deps into .venv
uv run pytest                           # run the test suite
uv run python -c "import mailpi.main"   # fast import smoke test
```

Tests must run against temp dirs only (`tests/conftest.py`'s `MAILPI_DATA_DIR`
fixture) — never against a live data directory.

## Before opening a PR

- Tests pass locally (`uv run pytest`) and are written against temp dirs, not
  a live install.
- Any DB schema change is an additive `_migrate_*` helper in `mailpi/db.py`
  (see `AGENTS.md`'s Conventions section) — no destructive migrations.
- No secrets, tokens, or credentials in logs, error messages, or test
  fixtures.
- Follow the existing conventions in `AGENTS.md` (paths via `mailpi.config`,
  subprocess arg-lists only, HTML escaping, etc.) rather than introducing new
  patterns.

## License

By submitting a contribution, you agree it is licensed under the
[Apache License, Version 2.0](LICENSE), the same license that covers this
project.
