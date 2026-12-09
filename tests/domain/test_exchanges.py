import logging
import zoneinfo
from datetime import date
from pathlib import Path

import pytest

from live.proof_tickers import PROOF, UNPROVEN
from stocker.domain import exchanges
from stocker.domain.exchanges import (
    OVERRIDE_FILE,
    Exchange,
    ExchangeTable,
    ExchangeTableError,
    ProviderSymbols,
    load_exchange_table,
)
from stocker.domain.minor_units import MINOR_UNITS, is_currency
from stocker.services.instruments import parse_canonical

LARGEST_25 = {
    *("XNYS", "XNAS", "XSHG", "XTKS", "XSHE", "XHKG", "XPAR", "XAMS", "XNSE", "XBOM", "XLON"),
    *("XSAU", "XTSE", "XETR", "XSWX", "XSTO", "XCSE", "XKRX", "XTAI", "XASX", "XJSE", "BVMF"),
    *("XMAD", "XSES", "XMIL"),
}
# Calendars exchange_calendars has for venues Yahoo does not list: derivatives,
# always-open, and some small markets.
NOT_ON_YAHOO = {
    *("24/5", "24/7", "us_futures", "CMES", "IEPA", "XCBF", "XEEE", "XEUR", "AIXK", "XBDA"),
    *("XBEL", "XBRA", "XCYS", "XKAR", "XLIM", "XLJU", "XLUX", "XMOS", "XZAG"),
    # Yahoo listed nothing on it when the proof ran (2026-11-18).
    "XPHS",
}
# A calendar the library has for an exchange in the table that the table does not follow.
# exchange_calendars 4.13.4 brought one for Dubai, and it ends on 2026-12-31. Dubai stays
# "opening hours unknown" in 0.1.0, as it was when the table was proved.
NOT_FOLLOWED_YET = {"XDFM"}

A_VALID_ENTRY = '[XZZZ]\nname = "Z"\ncountry = "ZZ"\ntimezone = "UTC"\ncurrency = "USD"\n'
ITS_SYMBOLS = A_VALID_ENTRY + "[XZZZ.symbols.yfinance]\n"


def exchange(mic: str, **symbols: ProviderSymbols) -> Exchange:
    return Exchange(
        mic=mic,
        name=f"Made-up exchange {mic}",
        country="ZZ",
        timezone="UTC",
        currency="USD",
        calendar=None,
        symbols=symbols,
    )


def test_the_25_largest_markets_are_in_the_table() -> None:
    assert {e.mic for e in load_exchange_table().all()} >= LARGEST_25


def test_the_25_largest_markets_are_proved_on_a_real_ticker() -> None:
    assert not LARGEST_25 & set(UNPROVEN)
    assert {parse_canonical(t.canonical)[0] for t in PROOF} >= LARGEST_25


def test_every_tier_of_the_us_over_the_counter_market_is_one_exchange() -> None:
    # Yahoo's code for each tier, as the proof found them on 2026-11-18.
    table = load_exchange_table()
    for code in ("PNK", "OQB", "OQX", "OID"):
        assert table.from_symbol("yfinance", "ZZZT", code) == ("OTCM", "ZZZT")


def test_every_calendar_yahoo_covers_has_an_exchange() -> None:
    import exchange_calendars

    wanted = set(exchange_calendars.get_calendar_names(include_aliases=False)) - NOT_ON_YAHOO
    table = load_exchange_table()
    assert wanted - NOT_FOLLOWED_YET <= {e.calendar for e in table.all()}
    # Each one left for later is an exchange in the table, with no calendar named.
    assert wanted >= NOT_FOLLOWED_YET
    for mic in NOT_FOLLOWED_YET:
        exchange = table.get(mic)
        assert exchange is not None and exchange.calendar is None, mic


def test_every_calendar_named_exists() -> None:
    import exchange_calendars

    known = set(exchange_calendars.get_calendar_names(include_aliases=True))
    for e in load_exchange_table().all():
        assert e.calendar is None or e.calendar in known, e.mic


def test_every_entry_is_valid() -> None:
    table = load_exchange_table().all()
    assert table
    for e in table:
        zoneinfo.ZoneInfo(e.timezone)
        assert is_currency(e.currency) and e.currency not in MINOR_UNITS, e.mic
        assert e.name and e.country, e.mic
        assert e.symbols, e.mic
        for symbols in e.symbols.values():
            assert "{ticker}" in symbols.format, e.mic


def test_exchanges_are_listed_by_mic() -> None:
    mics = [e.mic for e in load_exchange_table().all()]
    assert mics == sorted(mics)
    assert len(mics) == len(set(mics))


def test_every_exchange_can_be_written_for_every_provider_in_the_table() -> None:
    table = load_exchange_table()
    providers = {provider for e in table.all() for provider in e.symbols}
    for e in table.all():
        assert set(e.symbols) == providers, e.mic
        for provider in providers:
            symbol = table.to_symbol(provider, e.mic, "ZZZT")
            assert symbol is not None and "ZZZT" in symbol


def test_symbols_round_trip() -> None:
    t = load_exchange_table()
    assert t.to_symbol("yfinance", "XTKS", "7203") == "7203.T"
    assert t.from_symbol("yfinance", "7203.T", "JPX") == ("XTKS", "7203")
    assert t.from_symbol("yfinance", "BRK-B", "NYQ") == ("XNYS", "BRK.B")
    assert t.to_symbol("yfinance", "XNYS", "BRK.B") == "BRK-B"
    # No class separator there.
    assert t.from_symbol("yfinance", "NOVO-B.CO", "CPH") == ("XCSE", "NOVO-B")
    assert t.to_symbol("yfinance", "XCSE", "NOVO-B") == "NOVO-B.CO"


def test_exchange_code_outranks_the_suffix_and_no_code_falls_back_to_it() -> None:
    t = load_exchange_table()
    assert t.from_symbol("yfinance", "VOD.L", None) == ("XLON", "VOD")
    # No suffix and no code: never guessed.
    assert t.from_symbol("yfinance", "AAPL", None) is None
    assert t.from_symbol("yfinance", "AAPL", "NMS") == ("XNAS", "AAPL")
    assert t.from_symbol("yfinance", "ZZZ.QQ", "???") is None
    # An unknown code is no better than none.
    assert t.from_symbol("yfinance", "VOD.L", "???") == ("XLON", "VOD")


def test_a_further_suffix_is_read_but_never_written() -> None:
    t = load_exchange_table()
    assert t.from_symbol("yfinance", "ZZZT.IL", "IOB") == ("XLON", "ZZZT")
    assert t.from_symbol("yfinance", "ZZZT.IL", None) == ("XLON", "ZZZT")
    assert t.to_symbol("yfinance", "XLON", "ZZZT") == "ZZZT.L"


def test_a_provider_without_exchange_codes_is_read_by_suffix() -> None:
    t = load_exchange_table()
    assert t.to_symbol("finnhub", "XLON", "ZZZT") == "ZZZT.L"
    assert t.from_symbol("finnhub", "ZZZT.L", None) == ("XLON", "ZZZT")
    # No class separator for this provider.
    assert t.to_symbol("finnhub", "XNYS", "BRK.B") == "BRK.B"


def test_what_the_table_does_not_know_is_none() -> None:
    t = load_exchange_table()
    assert t.get("XZZZ") is None
    assert t.to_symbol("yfinance", "XZZZ", "ZZZT") is None
    assert t.to_symbol("nobody", "XLON", "ZZZT") is None
    assert t.from_symbol("nobody", "ZZZT.L", "LSE") is None
    # A suffix with nothing before it is not a ticker.
    assert t.from_symbol("yfinance", ".L", None) is None


def test_a_symbol_that_does_not_fit_the_exchange_its_code_names_is_not_guessed() -> None:
    table = ExchangeTable(
        [
            exchange("XAAA", p=ProviderSymbols(format="{ticker}.AA", exchange_codes=("AAA",))),
            exchange("XBBB", p=ProviderSymbols(format="{ticker}.BB", exchange_codes=("BBB",))),
        ]
    )
    assert table.from_symbol("p", "ZZZT.AA", "AAA") == ("XAAA", "ZZZT")
    assert table.from_symbol("p", "ZZZT.BB", "AAA") is None
    assert table.from_symbol("p", "ZZZT", "AAA") is None


def test_a_suffix_two_exchanges_share_decides_nothing() -> None:
    table = ExchangeTable(
        [
            exchange("XAAA", p=ProviderSymbols(format="{ticker}.AA", exchange_codes=("AAA",))),
            exchange("XBBB", p=ProviderSymbols(format="{ticker}.AA", exchange_codes=("BBB",))),
        ]
    )
    assert table.from_symbol("p", "ZZZT.AA", None) is None
    assert table.from_symbol("p", "ZZZT.AA", "BBB") == ("XBBB", "ZZZT")


def test_the_longest_suffix_that_fits_is_the_one_meant() -> None:
    table = ExchangeTable(
        [
            exchange("XAAA", p=ProviderSymbols(format="{ticker}.A")),
            exchange("XBBB", p=ProviderSymbols(format="{ticker}.B.A")),
        ]
    )
    assert table.from_symbol("p", "ZZZT.B.A", None) == ("XBBB", "ZZZT")
    assert table.from_symbol("p", "ZZZT.A", None) == ("XAAA", "ZZZT")


def test_the_same_code_may_mean_different_exchanges_to_different_providers() -> None:
    table = ExchangeTable(
        [
            exchange("XAAA", p=ProviderSymbols(format="{ticker}.AA", exchange_codes=("ONE",))),
            exchange("XBBB", q=ProviderSymbols(format="{ticker}.BB", exchange_codes=("ONE",))),
        ]
    )
    assert table.from_symbol("p", "ZZZT.AA", "ONE") == ("XAAA", "ZZZT")
    assert table.from_symbol("q", "ZZZT.BB", "ONE") == ("XBBB", "ZZZT")


def test_user_file_adds_and_replaces(tmp_path: Path) -> None:
    (tmp_path / OVERRIDE_FILE).write_text(
        ITS_SYMBOLS
        + 'format = "{ticker}.ZZ"\nexchange_codes = ["ZZZ"]\n'
        + '[XLON]\nname = "London, renamed"\ncountry = "GB"\ntimezone = "Europe/London"\n'
        + 'currency = "GBP"\n'
    )
    bundled = load_exchange_table()
    table = load_exchange_table(tmp_path)

    added = table.get("XZZZ")
    assert added is not None and added.calendar is None
    assert table.from_symbol("yfinance", "ZZZT.ZZ", "ZZZ") == ("XZZZ", "ZZZT")
    # The entry is replaced: what the user's entry leaves out is gone.
    replaced = table.get("XLON")
    assert replaced is not None
    assert (replaced.name, replaced.calendar, dict(replaced.symbols)) == (
        "London, renamed",
        None,
        {},
    )
    assert table.to_symbol("yfinance", "XLON", "ZZZT") is None
    # The rest is untouched.
    assert [e.mic for e in table.all()] == sorted([*(e.mic for e in bundled.all()), "XZZZ"])
    for e in bundled.all():
        if e.mic != "XLON":
            assert table.get(e.mic) == e


def test_without_a_user_file_the_bundled_table_is_used(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert load_exchange_table(tmp_path).all() == load_exchange_table().all()
    assert not caplog.records


@pytest.mark.parametrize(
    "body,reason",
    [
        ("[XLON\n", "TOML"),
        (A_VALID_ENTRY.replace("UTC", "Mars/Phobos"), "Mars/Phobos"),
        (A_VALID_ENTRY.replace("USD", "GBp"), "GBp"),
        (A_VALID_ENTRY.replace("USD", "XQZ"), "XQZ"),
        (A_VALID_ENTRY.replace("XZZZ", "xzzz"), "xzzz"),
        (A_VALID_ENTRY.replace("XZZZ", "XZZZZ"), "XZZZZ"),
        (A_VALID_ENTRY.replace('name = "Z"\n', ""), "name"),
        (A_VALID_ENTRY.replace('"Z"', "7"), "name"),
        (A_VALID_ENTRY + 'calender = "XLON"\n', "calender"),
        (ITS_SYMBOLS + 'format = "ticker.ZZ"\n', "ticker.ZZ"),
        (ITS_SYMBOLS + 'format = "ZZ.{ticker}"\n', "ZZ.{ticker}"),
        (ITS_SYMBOLS + 'exchange_codes = ["ZZZ"]\n', "format"),
        (ITS_SYMBOLS + 'format = "{ticker}.ZZ"\nsuffixes = ".ZY"\n', "suffixes"),
        # A code the bundled table already gives to another exchange.
        (ITS_SYMBOLS + 'format = "{ticker}.ZZ"\nexchange_codes = ["LSE"]\n', "LSE"),
        (A_VALID_ENTRY + 'closed_yearly = ["01-06"]\n', "closed_yearly"),
        (A_VALID_ENTRY + '[XZZZ.closed_yearly]\n"6 Jan" = 2024\n', "6 Jan"),
        (A_VALID_ENTRY + '[XZZZ.closed_yearly]\n"02-30" = 2024\n', "02-30"),
        (A_VALID_ENTRY + '[XZZZ.closed_yearly]\n"01-06" = "2024"\n', "01-06"),
        (A_VALID_ENTRY + '[XZZZ.closed_yearly]\n"01-06" = true\n', "01-06"),
        (A_VALID_ENTRY + '[XZZZ.closed_yearly]\n"01-06" = 24\n', "01-06"),
        (A_VALID_ENTRY + 'closed = "2026-12-16"\n', "needs 'closed' as a list of dates"),
        (A_VALID_ENTRY + '[XZZZ.closed]\n"2026-12-16" = "a holiday"\n', "list of dates"),
        (A_VALID_ENTRY + 'closed = ["16 Dec 2026"]\n', "16 Dec 2026"),
        (A_VALID_ENTRY + 'closed = ["2026-02-30"]\n', "2026-02-30"),
        (A_VALID_ENTRY + 'closed = ["12-16"]\n', "write it as 2026-12-24"),
        (A_VALID_ENTRY + "closed = [20261216]\n", "20261216"),
        (A_VALID_ENTRY + "closed = [2026-12-16T10:00:00]\n", "is not a date"),
        # Written after a sub-table, TOML reads it as a key of that table.
        (
            A_VALID_ENTRY + '[XZZZ.closed_yearly]\n"01-06" = 2024\nclosed = ["2026-12-16"]\n',
            "[XZZZ.closed_yearly]: 'closed' must come before the entry's first [XZZZ. ...] table",
        ),
        (
            ITS_SYMBOLS + 'format = "{ticker}.ZZ"\nclosed = ["2026-12-16"]\n',
            "[XZZZ.symbols.yfinance]: 'closed' must come before the entry's first [XZZZ. ...]",
        ),
        ("XZZZ = 1\n", "XZZZ"),
    ],
)
def test_broken_user_file_is_reported_and_ignored(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, body: str, reason: str
) -> None:
    (tmp_path / "exchanges.toml").write_text(body)
    table = load_exchange_table(tmp_path)
    london = table.get("XLON")
    assert london is not None and london.name == "London Stock Exchange"
    assert table.get("XZZZ") is None
    assert table.all() == load_exchange_table().all()
    assert "exchanges.toml" in caplog.text and reason in caplog.text
    assert [r.levelno for r in caplog.records] == [logging.ERROR]


def test_a_user_file_that_cannot_be_read_is_reported_and_ignored(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "exchanges.toml").write_bytes(b"\xff\xfe not text")
    assert load_exchange_table(tmp_path).all() == load_exchange_table().all()
    assert [r.levelno for r in caplog.records] == [logging.ERROR]
    assert "exchanges.toml" in caplog.text


def test_a_broken_bundled_file_stops_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(exchanges, "_bundled_text", lambda: "[XLON\n")
    with pytest.raises(ExchangeTableError, match=r"exchanges\.toml"):
        load_exchange_table()


def test_two_exchanges_cannot_claim_one_code() -> None:
    with pytest.raises(ExchangeTableError, match="ONE") as raised:
        ExchangeTable(
            [
                exchange("XAAA", p=ProviderSymbols(format="{ticker}.AA", exchange_codes=("ONE",))),
                exchange("XBBB", p=ProviderSymbols(format="{ticker}.BB", exchange_codes=("ONE",))),
            ]
        )
    assert "XAAA" in str(raised.value) and "XBBB" in str(raised.value)


def test_two_entries_cannot_share_a_mic() -> None:
    with pytest.raises(ExchangeTableError, match="XAAA"):
        ExchangeTable([exchange("XAAA"), exchange("XAAA")])


def test_an_entry_cannot_be_changed_after_it_is_loaded() -> None:
    london = load_exchange_table().get("XLON")
    assert london is not None
    with pytest.raises(TypeError):
        london.symbols["yfinance"] = ProviderSymbols(format="{ticker}")  # type: ignore[index]


# --- the short name, for the row of markets -----------------------------------------------


def test_every_bundled_exchange_has_a_short_name_of_its_own() -> None:
    table = load_exchange_table().all()
    short_names = [e.short_name for e in table]
    assert all(isinstance(name, str) and name.strip() for name in short_names)
    assert len(set(short_names)) == len(table)
    by_mic = {e.mic: e.short_name for e in table}
    assert (by_mic["XNYS"], by_mic["XLON"], by_mic["XTKS"]) == ("New York", "London", "Tokyo")
    # Two exchanges in one city are told apart.
    assert (by_mic["XFRA"], by_mic["XETR"]) == ("Frankfurt", "Frankfurt (Xetra)")


def test_a_users_exchange_may_have_a_short_name_or_none(tmp_path: Path) -> None:
    (tmp_path / OVERRIDE_FILE).write_text(
        A_VALID_ENTRY
        + '[XLON]\nname = "London, renamed"\nshort_name = "The City"\ncountry = "GB"\n'
        + 'timezone = "Europe/London"\ncurrency = "GBP"\n'
    )
    table = load_exchange_table(tmp_path)
    added, replaced = table.get("XZZZ"), table.get("XLON")
    assert added is not None and added.short_name is None
    assert replaced is not None and replaced.short_name == "The City"


def test_a_short_name_that_is_empty_is_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / OVERRIDE_FILE).write_text(A_VALID_ENTRY + 'short_name = ""\n')
    with caplog.at_level(logging.ERROR, logger="stocker.domain.exchanges"):
        table = load_exchange_table(tmp_path)
    assert table.get("XZZZ") is None
    assert "needs 'short_name', as text that is not empty" in caplog.text


# --- days closed every year, where the library's calendar does not have them ---------------


def test_bucharest_is_closed_on_6_and_7_january_from_2024_on() -> None:
    # Epiphany and St John the Baptist: Romanian public holidays since Law 52/2023, which
    # exchange_calendars 4.13.4 has as trading days.
    bucharest = load_exchange_table().get("XBSE")
    assert bucharest is not None
    assert dict(bucharest.closed_yearly) == {(1, 6): 2024, (1, 7): 2024}
    for year in (2024, 2027, 2040):
        assert bucharest.closed_every_year_on(date(year, 1, 6)), year
        assert bucharest.closed_every_year_on(date(year, 1, 7)), year
        assert not bucharest.closed_every_year_on(date(year, 1, 8)), year
    # Before the law they were trading days.
    assert not bucharest.closed_every_year_on(date(2023, 1, 6))
    assert not bucharest.closed_every_year_on(date(2023, 1, 7))


def test_no_other_bundled_exchange_has_a_day_closed_every_year() -> None:
    assert [e.mic for e in load_exchange_table().all() if e.closed_yearly] == ["XBSE"]


def test_a_users_entry_can_close_a_day_every_year(tmp_path: Path) -> None:
    (tmp_path / OVERRIDE_FILE).write_text(
        A_VALID_ENTRY + '[XZZZ.closed_yearly]\n"02-29" = 2026\n"12-24" = 2025\n'
    )
    added = load_exchange_table(tmp_path).get("XZZZ")
    assert added is not None
    assert added.closed_every_year_on(date(2025, 12, 24))
    assert not added.closed_every_year_on(date(2024, 12, 24))
    assert added.closed_every_year_on(date(2028, 2, 29))
    assert not added.closed_every_year_on(date(2028, 2, 28))


BUCHAREST_RENAMED = (
    '[XBSE]\nname = "Bucharest, renamed"\ncountry = "RO"\ntimezone = "Europe/Bucharest"\n'
    'currency = "RON"\ncalendar = "XBSE"\n'
)


def test_a_users_entry_that_names_no_closed_days_keeps_the_bundled_ones(tmp_path: Path) -> None:
    (tmp_path / OVERRIDE_FILE).write_text(BUCHAREST_RENAMED)
    renamed = load_exchange_table(tmp_path).get("XBSE")
    assert renamed is not None
    # Everything else the entry leaves out is gone, as for any exchange.
    assert (renamed.name, renamed.short_name, dict(renamed.symbols)) == (
        "Bucharest, renamed",
        None,
        {},
    )
    assert dict(renamed.closed_yearly) == {(1, 6): 2024, (1, 7): 2024}


def test_a_users_entry_with_its_own_closed_days_replaces_the_bundled_ones(
    tmp_path: Path,
) -> None:
    (tmp_path / OVERRIDE_FILE).write_text(
        BUCHAREST_RENAMED + '[XBSE.closed_yearly]\n"01-24" = 2026\n'
    )
    own = load_exchange_table(tmp_path).get("XBSE")
    assert own is not None and dict(own.closed_yearly) == {(1, 24): 2026}


def test_a_users_entry_with_an_empty_table_of_closed_days_has_none(tmp_path: Path) -> None:
    (tmp_path / OVERRIDE_FILE).write_text(BUCHAREST_RENAMED + "[XBSE.closed_yearly]\n")
    reopened = load_exchange_table(tmp_path).get("XBSE")
    assert reopened is not None and dict(reopened.closed_yearly) == {}


def test_the_days_closed_every_year_cannot_be_changed_after_loading() -> None:
    bucharest = load_exchange_table().get("XBSE")
    assert bucharest is not None
    with pytest.raises(TypeError):
        bucharest.closed_yearly[(1, 8)] = 2024  # type: ignore[index]


# --- single days closed, where the library's calendar does not have them yet ----------------


def test_bangkok_and_bucharest_are_closed_on_the_days_their_exchanges_announced() -> None:
    # The SET's special holiday (its notice of 27 November 2026), and the two days the
    # BVB decided not to trade on. exchange_calendars 4.13.4 has all three as trading days.
    table = load_exchange_table()
    bangkok, bucharest = table.get("XBKK"), table.get("XBSE")
    assert bangkok is not None and bucharest is not None
    assert bangkok.closed == {date(2026, 12, 16)}
    assert bucharest.closed == {date(2026, 12, 24), date(2026, 12, 31)}
    assert {e.mic for e in table.all() if e.closed} == {"XBKK", "XBSE"}


def test_a_users_entry_can_close_single_days(tmp_path: Path) -> None:
    # A date in quotation marks, and one of TOML's own.
    (tmp_path / OVERRIDE_FILE).write_text(A_VALID_ENTRY + 'closed = ["2026-12-16", 2027-02-01]\n')
    added = load_exchange_table(tmp_path).get("XZZZ")
    assert added is not None and added.closed == {date(2026, 12, 16), date(2027, 2, 1)}


def test_a_users_entry_that_names_no_single_closed_days_keeps_the_bundled_ones(
    tmp_path: Path,
) -> None:
    (tmp_path / OVERRIDE_FILE).write_text(BUCHAREST_RENAMED)
    renamed = load_exchange_table(tmp_path).get("XBSE")
    assert renamed is not None and renamed.name == "Bucharest, renamed"
    assert renamed.closed == {date(2026, 12, 24), date(2026, 12, 31)}


def test_a_users_entry_with_its_own_single_closed_days_replaces_the_bundled_ones(
    tmp_path: Path,
) -> None:
    (tmp_path / OVERRIDE_FILE).write_text(BUCHAREST_RENAMED + 'closed = ["2026-12-23"]\n')
    own = load_exchange_table(tmp_path).get("XBSE")
    assert own is not None and own.closed == {date(2026, 12, 23)}
    # The days closed every year are another key, and are kept.
    assert dict(own.closed_yearly) == {(1, 6): 2024, (1, 7): 2024}


def test_a_users_entry_with_an_empty_list_of_closed_days_has_none(tmp_path: Path) -> None:
    (tmp_path / OVERRIDE_FILE).write_text(BUCHAREST_RENAMED + "closed = []\n")
    reopened = load_exchange_table(tmp_path).get("XBSE")
    assert reopened is not None and reopened.closed == frozenset()
    assert dict(reopened.closed_yearly) == {(1, 6): 2024, (1, 7): 2024}


def test_the_single_closed_days_cannot_be_changed_after_loading() -> None:
    bangkok = load_exchange_table().get("XBKK")
    assert bangkok is not None and isinstance(bangkok.closed, frozenset)
    built = Exchange("XZZZ", "Z", "ZZ", "UTC", "USD", None, closed={date(2026, 12, 16)})  # type: ignore[arg-type]
    assert isinstance(built.closed, frozenset)
