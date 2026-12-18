"""The generated himalaya config must not save a copy of sent mail: Gmail's
SMTP already files it in [Gmail]/Sent Mail, so himalaya's copy is a duplicate."""
import tomllib

from mailpi import mbsync


def test_send_save_copy_disabled_for_real_and_alias(fresh_db, monkeypatch):
    monkeypatch.setattr(mbsync.secrets, "retrieve", lambda *a, **k: None)
    real = {
        "name": "main", "email": "me@example.com", "display_name": "Me",
        "imap_host": "imap.gmail.com", "imap_port": 993,
        "smtp_host": "smtp.gmail.com", "smtp_port": 465,
        "is_default": True, "alias_of": None,
    }
    alias = {
        "name": "alias", "email": "alias@example.com", "display_name": "Alias",
        "smtp_host": "smtp.gmail.com", "smtp_port": 465, "alias_of": "main",
    }
    cfg = tomllib.loads(mbsync.render_himalaya_config([real, alias]))
    for name in ("main", "alias"):
        send = cfg["accounts"][name]["message"]["send"]
        assert send["save-copy"] is False
        assert send["backend"]["type"] == "smtp"


def test_non_gmail_smtp_keeps_save_copy(fresh_db, monkeypatch):
    """Providers that don't file sent mail themselves keep himalaya's default
    save-copy, so a copy of each sent message is still kept."""
    monkeypatch.setattr(mbsync.secrets, "retrieve", lambda *a, **k: None)
    other = {
        "name": "work", "email": "me@example.org", "display_name": "Me",
        "imap_host": "imap.example.org", "imap_port": 993,
        "smtp_host": "smtp.example.org", "smtp_port": 465,
        "is_default": True, "alias_of": None,
    }
    cfg = tomllib.loads(mbsync.render_himalaya_config([other]))
    send = cfg["accounts"]["work"]["message"]["send"]
    assert "save-copy" not in send
    assert send["backend"]["type"] == "smtp"
