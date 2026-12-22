"""Unit tests for the search query grammar (mailpi.search.parse_query)."""
import pytest

from mailpi import search


def test_bare_terms_become_quoted_and():
    match, filters = search.parse_query("invoice payment")
    assert match == '"invoice" "payment"'
    assert filters == {"account": None, "folder": None, "after_ts": None, "before_ts": None}


def test_field_prefixes_map_to_fts_columns():
    match, _ = search.parse_query("from:amazon subject:receipt to:me body:refund")
    assert 'from_text:"amazon"' in match
    assert 'subject:"receipt"' in match
    assert 'to_text:"me"' in match
    assert 'body:"refund"' in match


def test_meta_filters_pulled_out_of_match():
    match, filters = search.parse_query("hello account:Work folder:INBOX")
    # account/folder are SQL filters, not FTS terms
    assert "account" not in match and "folder" not in match
    assert match == '"hello"'
    assert filters["account"] == "Work"
    assert filters["folder"] == "INBOX"


def test_date_filters_parse_to_epoch():
    _, filters = search.parse_query("x after:2026-05-01 before:2026-06-01")
    assert filters["after_ts"] is not None
    assert filters["before_ts"] is not None
    # before: is exclusive end (start-of-next-day) → strictly greater than after
    assert filters["before_ts"] > filters["after_ts"]


def test_since_until_aliases():
    _, f1 = search.parse_query("x since:2026-05-01")
    _, f2 = search.parse_query("x after:2026-05-01")
    assert f1["after_ts"] == f2["after_ts"]


def test_quoted_phrase_kept_together():
    match, _ = search.parse_query('"flight booking" refund')
    assert '"flight booking"' in match
    assert '"refund"' in match


def test_prefix_star_preserved():
    match, _ = search.parse_query("refund*")
    assert match == '"refund"*'


def test_field_with_quoted_value():
    match, _ = search.parse_query('subject:"flight booking"')
    assert match == 'subject:"flight booking"'


def test_double_quote_in_term_is_escaped():
    match, _ = search.parse_query('hi"there')
    # embedded quote doubled so the FTS string stays valid
    assert '""' in match


def test_bad_date_raises_not_silently_dropped():
    """An invalid filter value must fail loud (QueryFilterError) — the old
    silent-drop behavior made unfiltered newest-N look like "no new mail"
    (observed 2026-10-22)."""
    with pytest.raises(search.QueryFilterError):
        search.parse_query("x after:not-a-date")
    with pytest.raises(search.QueryFilterError):
        search.parse_query("x since:xyz")


def test_relative_windows_resolve_against_now():
    now = 1_800_000_000
    match, filters = search.parse_query("x since:1h", now=now)
    assert filters["after_ts"] == now - 3600
    _, filters = search.parse_query("x since:30m", now=now)
    assert filters["after_ts"] == now - 1800
    _, filters = search.parse_query("x since:1h30m", now=now)
    assert filters["after_ts"] == now - 5400
    _, filters = search.parse_query("x before:1h", now=now)
    # before: must NOT add the calendar +1 day to a relative bound
    assert filters["before_ts"] == now - 3600
    _, filters = search.parse_query("x after:2h until:30m", now=now)
    assert filters["after_ts"] == now - 7200
    assert filters["before_ts"] == now - 1800


def test_relative_window_unit_combinations_and_errors():
    now = 1_800_000_000
    _, filters = search.parse_query("x since:90s", now=now)
    assert filters["after_ts"] == now - 90
    _, filters = search.parse_query("x since:2d", now=now)
    assert filters["after_ts"] == now - 2 * 86400
    with pytest.raises(search.QueryFilterError):
        search.parse_query("x since:0m", now=now)
    with pytest.raises(search.QueryFilterError):
        search.parse_query("x since:2026-13-40", now=now)


def test_boolean_operators_pass_through():
    match, _ = search.parse_query("invoice OR refund AND paid NOT spam")
    assert match == '"invoice" OR "refund" AND "paid" NOT "spam"'


def test_quoted_operator_is_literal_term():
    # A quoted "OR" is a search term, not the boolean operator.
    match, _ = search.parse_query('refund "OR" test')
    assert match == '"refund" "OR" "test"'


def test_lowercase_or_is_a_term_not_operator():
    # FTS5 operators must be uppercase; lowercase "or" is a literal term.
    match, _ = search.parse_query("refund or test")
    assert match == '"refund" "or" "test"'


def test_empty_query_yields_empty_match():
    match, filters = search.parse_query("")
    assert match == ""
    assert all(v is None for v in filters.values())


def test_empty_window_values_raise():
    """A supplied-but-empty window is a caller error — never a silent
    no-filter (filters_applied would lie)."""
    with pytest.raises(search.QueryFilterError):
        search.parse_query('x since:""')
    with pytest.raises(search.QueryFilterError):
        search.search_messages("x", after="   ")
    with pytest.raises(search.QueryFilterError):
        search.search_messages("x", before="")
    # None still means "not supplied" — the normal path.
    _, filters = search.parse_query("x since:1h")
    assert filters["after_ts"] is not None


def test_translate_query_drops_mixed_colon_tokens(monkeypatch):
    """`foo since:1h` must DROP, not narrow to a bare-text search for `foo`
    (the silent-token-drop failure mode from the plan review)."""
    from mailpi import himalaya

    assert himalaya.translate_query("foo since:1h") is himalaya.TRANSLATE_DROP
    assert himalaya.translate_query("from amazon since:1h") is himalaya.TRANSLATE_DROP
    # Pure free text still degrades to the broad OR (documented behavior).
    assert himalaya.translate_query("hello world") == (
        "subject hello or body hello or from hello or to hello")
    # Native himalaya space syntax passes through untouched.
    assert himalaya.translate_query("from amazon") == "from amazon"
    # Single-token colon shortcuts still translate.
    assert himalaya.translate_query("from:amazon") == "from amazon"


def test_bare_and_unknown_colon_filters_raise():
    """Trailing-colon and unknown colon-form filters must fail loud — never
    silently become literal FTS text (a search for '"1h"' reads as results,
    not as an error)."""
    for bad in ("x since:", "x after:", "x before:", "x until:",
                "x account:", "x folder:", "x from:", "x body:"):
        with pytest.raises(search.QueryFilterError):
            search.parse_query(bad)
    with pytest.raises(search.QueryFilterError):
        search.parse_query("x received:1h")     # unknown filter field
    with pytest.raises(search.QueryFilterError):
        search.parse_query("x account:\"\"")     # supplied but empty
    with pytest.raises(search.QueryFilterError):
        search.parse_query("x from:\"\"")
    # Quoting makes colon-ish text a literal term again.
    match, _ = search.parse_query('"https://example.com"')
    assert "example.com" in match


def test_prose_with_colons_stays_literal():
    """Round-3 balance: known filters with bad values fail loud, but ordinary
    prose containing colons ("Re: invoice", times, URLs) stays searchable."""
    match, filters = search.parse_query("Re: invoice")
    assert "invoice" in match
    assert filters["account"] is None
    match, _ = search.parse_query("meeting 14:30 tomorrow")
    assert "14:30" in match
    match, _ = search.parse_query('"https://example.com" refund')
    assert "example.com" in match
    # A window-shaped value on an unknown field is still rejected loudly.
    with pytest.raises(search.QueryFilterError):
        search.parse_query("received:1h")
    with pytest.raises(search.QueryFilterError):
        search.parse_query("created:2026-01-01")
    # Known filters keep their strictness.
    with pytest.raises(search.QueryFilterError):
        search.parse_query("since:")
    with pytest.raises(search.QueryFilterError):
        search.parse_query("from:")


def test_prose_colon_tokens_add_exactly_one_term():
    """Regression (review round 4): the unknown-colon branch must `continue` —
    without it each prose token also fell through to the bare-text branch,
    appending fragment terms ("14:30" AND "30")."""
    match, _ = search.parse_query("meeting 14:30 tomorrow")
    assert match == '"meeting" "14:30" "tomorrow"'
    match, _ = search.parse_query("https://example.com refund")
    assert match == '"https://example.com" "refund"'
    match, _ = search.parse_query('note:"hello world"')
    assert match == '"note:hello world"'


def test_compound_window_value_on_unknown_field_raises():
    with pytest.raises(search.QueryFilterError):
        search.parse_query("received:1h30m")
    with pytest.raises(search.QueryFilterError):
        search.parse_query("received:2d")


def test_rebuild_deletes_in_batches_and_reindexes(fresh_db, tmp_path, monkeypatch):
    """--rebuild must use bounded DELETEs (AGENTS.md batched-write rule), not
    one unbounded transaction."""
    import pytest as _pytest

    from tests.test_search_index import _mk, _write_eml

    root = tmp_path / "Mail"
    cur = root / "Work" / "INBOX" / "cur"
    for i in range(1, 4):
        p = _write_eml(cur, f"{i}.x{i}:2,S",
                       _mk(body=f"rebuild-batch-{i}", msgid=f"<rb{i}@x>"))
    monkeypatch.setattr("mailpi.accounts.list_real_account_names",
                        lambda: ["Work"])
    search.backfill()
    assert search.search_messages("rebuild-batch-1")["total"] == 1

    deleted: list[str] = []

    def counting_connect(*a, **kw):
        conn = real_connect(*a, **kw)
        conn.set_trace_callback(
            lambda stmt: deleted.append(stmt)
            if stmt.lstrip().upper().startswith("DELETE FROM MESSAGES") else None
        )
        return conn

    real_connect = fresh_db.connect
    monkeypatch.setattr(search.db, "connect", counting_connect)
    monkeypatch.setattr(search, "_REBUILD_BATCH", 2)
    search.backfill(rebuild=True)
    assert deleted, "expected batched DELETE statements"
    assert all("LIMIT" in d for d in deleted), deleted
    # After rebuild the rows are re-indexed by the backfill that follows.
    res = search.backfill()
    assert search.search_messages("rebuild-batch-2")["total"] == 1


def test_translate_query_prose_and_compound_pins():
    """Pin himalaya.translate_query on the round-4/5 balance: prose colons
    degrade to the broad fallback, window values on any field DROP."""
    from mailpi import himalaya

    assert himalaya.translate_query("Re: invoice") == (
        "subject invoice or body invoice or from invoice or to invoice")
    assert himalaya.translate_query("meeting received:1h30m") is himalaya.TRANSLATE_DROP
    assert himalaya.translate_query("foo since:") is himalaya.TRANSLATE_DROP


def test_translate_query_rejects_calendar_invalid_dates():
    from mailpi import himalaya

    assert himalaya.translate_query("after:2026-13-40") is himalaya.TRANSLATE_DROP
    assert himalaya.translate_query("after:2026-02-30") is himalaya.TRANSLATE_DROP
    assert himalaya.translate_query("after:2026-01-15") == "after 2026-01-15"
