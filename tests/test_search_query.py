"""Unit tests for the search query grammar (mailpi.search.parse_query)."""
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


def test_bad_date_ignored():
    _, filters = search.parse_query("x after:not-a-date")
    assert filters["after_ts"] is None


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
