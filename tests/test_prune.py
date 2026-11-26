"""bin/mailpi-prune: a malformed header must not abort the run."""

import importlib.machinery
import importlib.util
from pathlib import Path

BIN = Path(__file__).resolve().parent.parent / "bin" / "mailpi-prune"


def _load_prune(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MAILPI_DATA_DIR", str(tmp_path / "data"))
    loader = importlib.machinery.SourceFileLoader("mailpi_prune_under_test", str(BIN))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    mod.MAILDIR_ROOT = tmp_path / "Mail"
    return mod


def _write(cur: Path, name: str, raw: bytes) -> Path:
    cur.mkdir(parents=True, exist_ok=True)
    p = cur / name
    p.write_bytes(raw)
    return p


OLD = b"Date: Mon, 1 Jan 2018 00:00:00 +0000\r\n"


def test_malformed_from_does_not_abort_and_others_still_pruned(monkeypatch, tmp_path):
    prune = _load_prune(monkeypatch, tmp_path)
    cur = tmp_path / "Mail" / "acct" / "INBOX" / "cur"
    # Encoded CR/LF inside the display name: policy.default raises on access.
    bad_bank_stmt = _write(cur, "1", OLD +
        b"From: =?utf-8?q?Axis=0D=0ABank?= <cc@axisbank.com>\r\n"
        b"Subject: Your credit card statement\r\n\r\nbody\r\n")
    bad_other = _write(cur, "2", OLD +
        b"From: =?utf-8?q?Shop=0D=0ANews?= <news@shop.example>\r\n"
        b"Subject: sale\r\n\r\nbody\r\n")
    plain_old = _write(cur, "3", OLD +
        b"From: a@example.com\r\nSubject: hi\r\n\r\nbody\r\n")

    assert prune.main([]) == 0

    assert bad_bank_stmt.exists()        # raw-header fallback still sees a bank statement
    assert not bad_other.exists()        # malformed but not a bank: pruned normally
    assert not plain_old.exists()


def test_unclassifiable_message_is_kept(monkeypatch, tmp_path):
    prune = _load_prune(monkeypatch, tmp_path)
    cur = tmp_path / "Mail" / "acct" / "INBOX" / "cur"
    f = _write(cur, "1", OLD + b"From: a@example.com\r\n\r\nbody\r\n")

    def boom(_msg):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(prune, "_is_preserved_statement", boom)
    assert prune.main([]) == 0
    assert f.exists()
