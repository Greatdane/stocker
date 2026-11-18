"""The list of real tickers the live proof runs on covers what it must.

Nothing here asks a provider anything: it checks the list against the exchange table.
"""

from live.proof_tickers import FURTHER_SPELLINGS, PARTLY_UNPROVEN, PROOF, REMOVED, UNPROVEN
from stocker.domain.exchanges import load_exchange_table
from stocker.domain.minor_units import MINOR_UNITS, is_currency
from stocker.services.instruments import parse_canonical

REQUIRED = (
    *("XNYS:BRK.B", "ARCX:SPY", "XLON:VOD", "XLON:VUSA", "XTKS:7203", "XHKG:0700"),
    *("FUND:VFIAX", "CRYPTO:BTC-USD", "CRYPTO:ETH-EUR", "INDEX:FTSE", "FX:GBPJPY", "XKUW:NBK"),
)


def test_every_exchange_in_the_table_has_a_proof_ticker_or_a_reason_for_none() -> None:
    proven = {parse_canonical(t.canonical)[0] for t in PROOF}
    in_the_table = {e.mic for e in load_exchange_table().all()}
    assert in_the_table <= proven | set(UNPROVEN)
    # An exchange is one or the other, and a reason is given only for one in the table.
    assert not proven & set(UNPROVEN)
    assert set(UNPROVEN) <= in_the_table
    assert all(reason.strip() for reason in UNPROVEN.values())
    # What is only partly proved is proved, and says which part is not.
    assert set(PARTLY_UNPROVEN) <= proven
    assert all(reason.strip() for reason in PARTLY_UNPROVEN.values())


def test_the_proof_covers_the_required_cases() -> None:
    by_id = {t.canonical: t for t in PROOF}
    assert len(by_id) == len(PROOF) >= 60
    assert len({t.yahoo for t in PROOF}) == len(PROOF)
    for required in REQUIRED:
        assert required in by_id
    assert by_id["XLON:VOD"].unit_scale == 100
    assert by_id["XLON:VUSA"].unit_scale == 1
    assert by_id["XKUW:NBK"].unit_scale == 1000
    assert {t.kind for t in PROOF} == {"share", "etf", "fund", "crypto", "index", "fx"}


def test_every_proof_ticker_names_a_major_currency_and_its_scale() -> None:
    scales = {major: scale for major, scale in MINOR_UNITS.values()}
    for t in PROOF:
        assert is_currency(t.currency) and t.currency not in MINOR_UNITS, t.canonical
        assert t.unit_scale in (1, scales.get(t.currency)), t.canonical


def test_proof_symbols_round_trip_through_the_table() -> None:
    table = load_exchange_table()
    for t in PROOF:
        venue, ticker = parse_canonical(t.canonical)
        if table.get(venue):
            assert table.to_symbol("yfinance", venue, ticker) == t.yahoo, t.canonical
            assert t.kind in ("share", "etf"), t.canonical


def test_further_spellings_are_read_but_never_written() -> None:
    table = load_exchange_table()
    for canonical, yahoo in FURTHER_SPELLINGS:
        venue, ticker = parse_canonical(canonical)
        assert table.from_symbol("yfinance", yahoo, None) == (venue, ticker)
        assert table.to_symbol("yfinance", venue, ticker) != yahoo


def test_an_exchange_that_was_removed_is_not_in_the_table_or_the_proof() -> None:
    in_the_table = {e.mic for e in load_exchange_table().all()}
    proven = {parse_canonical(t.canonical)[0] for t in PROOF}
    assert not set(REMOVED) & (in_the_table | proven)
    assert all(reason.strip() for reason in REMOVED.values())
