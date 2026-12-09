"""A price as every page shows it: the stock's own currency first, the display currency
beside it, where it came from and when, and the source's credit when it asks for one.

Every symbol here is made up, and every price was typed in for the test.
"""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal as D
from fractions import Fraction

import pytest
import time_machine

from stocker.datalayer import DataLayer
from stocker.db.models import Instrument
from stocker.domain.errors import ProviderUnavailable
from stocker.domain.gains import Rate
from stocker.domain.types import Quote
from stocker.providers.fake import FakeProvider
from stocker.providers.registry import Credit
from stocker.services.alert_eval import SplitToday
from stocker.web.prices import NoPrice, PriceView, converted_places, price_view, price_views

# A Friday. Frankfurt closed at 17:35 its time, which is 16:35 UTC.
TRADED = datetime(2026, 1, 2, 16, 35, tzinfo=UTC)
LATER_THAT_DAY = datetime(2026, 1, 2, 17, 0, tzinfo=UTC)
NEXT_DAY = datetime(2026, 1, 3, 9, 0, tzinfo=UTC)

AddStock = Callable[..., Instrument]


async def one(data: DataLayer, instrument: Instrument, display: str) -> PriceView | NoPrice:
    return (await price_views(data, [instrument], display, locale="en_GB"))[instrument.id]


async def priced(data: DataLayer, instrument: Instrument, display: str) -> PriceView:
    found = await one(data, instrument, display)
    assert isinstance(found, PriceView)
    return found


@pytest.fixture
def zzzv(add_stock: AddStock, fake_provider: FakeProvider) -> Instrument:
    """A made-up share on Xetra: 69.36 euros, 68.84 at the close before."""
    fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR", as_of=TRADED, prev_close=D("68.84"))
    fake_provider.set_rate("EUR", "GBP", D("0.838"))
    return add_stock("ZZZV.DE", "Made-up Wagen AG", currency="EUR", mic="XETR")


@pytest.fixture
def zzzp(add_stock: AddStock, fake_provider: FakeProvider) -> Instrument:
    """A made-up London share quoted in pence: 74.2p, 73.4p at the close before."""
    fake_provider.set_quote("ZZZP.L", D("74.2"), "GBp", as_of=TRADED, prev_close=D("73.4"))
    return add_stock("ZZZP.L", "Made-up Pence plc", currency="GBP", scale=100, mic="XLON")


# --- both currencies -----------------------------------------------------------------------


async def test_a_price_in_both_currencies_with_its_source_and_time(
    data: DataLayer, zzzv: Instrument
) -> None:
    with time_machine.travel(LATER_THAT_DAY, tick=False):
        p = await priced(data, zzzv, "GBP")
    # 69.36 x 0.838 = 58.12368
    assert (p.own, p.converted, p.same_money) == ("€69.36", "£58.12", False)
    assert p.converted_note is None
    assert p.change is not None
    # 0.52 / 68.84 = 0.7554%
    assert (p.change.direction, p.change.money.text, p.change.percent) == ("up", "€0.52", "0.76%")
    assert p.source_line == "at 17:35 CET, from Fake"
    assert p.credit is None
    assert p.extended is None


async def test_in_the_stocks_own_currency_there_is_no_second_price(
    data: DataLayer, zzzv: Instrument, fake_provider: FakeProvider
) -> None:
    p = await priced(data, zzzv, "EUR")
    assert (p.own, p.converted, p.same_money, p.converted_note) == ("€69.36", None, False, None)
    # And no rate was asked for.
    assert not [call for call in fake_provider.calls if call[0] == "get_rates"]


async def test_a_fall_points_down(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZF", D("9.50"), "EUR", prev_close=D("10"))
    p = await priced(data, add_stock("ZZZF"), "EUR")
    assert p.change is not None
    assert (p.change.direction, p.change.money.text, p.change.percent) == ("down", "€0.50", "5%")


# --- a share quoted in a smaller unit ------------------------------------------------------


async def test_a_share_quoted_in_pence_is_priced_in_pence_with_pounds_beside_it(
    data: DataLayer, zzzp: Instrument
) -> None:
    p = await priced(data, zzzp, "GBP")
    assert (p.own, p.converted, p.same_money) == ("74.2p", "£0.742", True)
    assert p.converted_note is None
    assert p.change is not None
    # 0.008 / 0.734 = 1.0899%
    assert (p.change.direction, p.change.money.text, p.change.percent) == ("up", "0.8p", "1.09%")


async def test_a_pence_share_in_another_display_currency_is_converted_from_pounds(
    data: DataLayer, zzzp: Instrument, fake_provider: FakeProvider
) -> None:
    fake_provider.set_rate("GBP", "USD", D("1.27"))
    p = await priced(data, zzzp, "USD")
    # 0.742 x 1.27 = 0.94234
    assert (p.own, p.converted, p.same_money) == ("74.2p", "US$0.9423", False)


async def test_a_london_share_quoted_in_pounds_is_not_put_in_pence(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZL.L", D("11.24"), "GBP")
    p = await priced(data, add_stock("ZZZL.L", currency="GBP", scale=1, mic="XLON"), "GBP")
    assert (p.own, p.converted, p.same_money) == ("£11.24", None, False)


async def test_the_pounds_beside_pence_keep_every_digit_and_no_more(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    # 80p is 0.80 pounds, and 0.125p a share is 0.00125 pounds.
    fake_provider.set_quote("ZZZA.L", D("80.00"), "GBp")
    fake_provider.set_quote("ZZZB.L", D("0.125"), "GBp")
    whole = await priced(data, add_stock("ZZZA.L", currency="GBP", scale=100), "GBP")
    small = await priced(data, add_stock("ZZZB.L", currency="GBP", scale=100), "GBP")
    assert (whole.own, whole.converted) == ("80p", "£0.80")
    assert (small.own, small.converted) == ("0.125p", "£0.00125")


# --- the rate ------------------------------------------------------------------------------


async def test_no_rate_leaves_the_second_price_out_and_says_so(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZN", D("12.50"), "CHF")
    p = await priced(data, add_stock("ZZZN", currency="CHF"), "GBP")
    assert (p.own, p.converted, p.same_money) == ("CHF12.50", None, False)
    assert p.converted_note == "no exchange rate to GBP just now"


async def test_a_daily_rate_says_which_day_it_is_from(
    data: DataLayer, zzzv: Instrument, fake_provider: FakeProvider
) -> None:
    fake_provider.set_rate("EUR", "GBP", D("0.838"), rate_date=date(2026, 11, 17), live=False)
    with time_machine.travel(datetime(2026, 11, 18, 12, 0, tzinfo=UTC), tick=False):
        p = await priced(data, zzzv, "GBP")
    assert (p.converted, p.converted_note) == ("£58.12", "at the rate of 17 Nov 2026")


async def test_a_price_below_one_keeps_its_digits_in_both_currencies(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZC-USD", D("0.00012345"), "USD")
    fake_provider.set_rate("USD", "GBP", D("0.79"))
    coin = add_stock("ZZZC-USD", "Made-up Coin", currency="USD", kind="crypto")
    p = await priced(data, coin, "GBP")
    # 0.00012345 x 0.79 = 0.0000975255
    assert (p.own, p.converted) == ("US$0.00012345", "£0.00009753")


@pytest.mark.parametrize(
    ("value", "currency", "places"),
    [
        ("58.12368", "GBP", 2),
        ("1", "GBP", 2),
        ("1234.5", "JPY", 0),
        ("0.94234", "USD", 4),
        ("0.0000975255", "GBP", 8),
        ("0.5", "JPY", 4),
        ("0", "GBP", 2),
        ("-0.94234", "USD", 4),
        ("0.0000000000000000001234", "USD", 18),
    ],
)
def test_a_converted_price_below_one_has_four_digits_that_say_something(
    value: str, currency: str, places: int
) -> None:
    assert converted_places(D(value), currency) == places


# --- the day's change ----------------------------------------------------------------------


async def test_without_a_previous_close_there_is_no_change(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZW", D("5"), "EUR")
    assert (await priced(data, add_stock("ZZZW"), "EUR")).change is None


async def test_a_change_too_small_for_the_currencys_decimals_is_still_a_change(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZS.L", D("74.6"), "GBp", prev_close=D("74.2"))
    p = await priced(data, add_stock("ZZZS.L", currency="GBP", scale=100), "GBP")
    assert p.change is not None
    assert (p.change.direction, p.change.money.text) == ("up", "0.4p")


# --- where it came from, and when ----------------------------------------------------------


async def test_a_closed_market_says_at_close_and_an_open_one_does_not(
    data: DataLayer, zzzv: Instrument, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR", as_of=TRADED, market_state="closed")
    fake_provider.set_quote("ZZZO.DE", D("10"), "EUR", as_of=TRADED, market_state="regular")
    trading = add_stock("ZZZO.DE", mic="XETR")
    with time_machine.travel(LATER_THAT_DAY, tick=False):
        closed = await priced(data, zzzv, "EUR")
        regular = await priced(data, trading, "EUR")
    assert closed.source_line == "at close 17:35 CET, from Fake"
    assert regular.source_line == "at 17:35 CET, from Fake"


async def test_a_price_of_another_day_says_which_day(data: DataLayer, zzzv: Instrument) -> None:
    with time_machine.travel(NEXT_DAY, tick=False):
        p = await priced(data, zzzv, "EUR")
    assert p.source_line == "at 2 Jan 2026, 17:35 CET, from Fake"


async def test_a_stock_with_no_exchange_has_its_time_in_utc(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZU", D("5"), "EUR", as_of=TRADED)
    with time_machine.travel(LATER_THAT_DAY, tick=False):
        p = await priced(data, add_stock("ZZZU"), "EUR")
    assert p.source_line == "at 16:35 UTC, from Fake"


async def test_a_zone_the_locale_has_no_short_name_for_is_named_by_its_exchange(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    # British English has no short name for New York's time: "Eastern Standard Time".
    closed = datetime(2026, 1, 2, 21, 0, tzinfo=UTC)
    fake_provider.set_quote("ZZZY", D("410"), "USD", as_of=closed, market_state="closed")
    new_york = add_stock("ZZZY", currency="USD", mic="XNYS")
    with time_machine.travel(datetime(2026, 1, 2, 22, 0, tzinfo=UTC), tick=False):
        that_day = await priced(data, new_york, "USD")
    with time_machine.travel(NEXT_DAY.replace(hour=15), tick=False):
        next_day = await priced(data, new_york, "USD")
    assert that_day.source_line == "at close 16:00 New York time, from Fake"
    assert next_day.source_line == "at close 2 Jan 2026, 16:00 New York time, from Fake"


async def test_a_price_before_the_open_is_shown_beside_the_close(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    closed = datetime(2026, 1, 2, 21, 0, tzinfo=UTC)
    early = datetime(2026, 1, 5, 13, 5, tzinfo=UTC)
    fake_provider.set_quote(
        "ZZZX",
        D("410"),
        "USD",
        as_of=closed,
        market_state="pre",
        extended_price=D("412.10"),
        extended_as_of=early,
        extended_session="pre",
    )
    fake_provider.set_quote(
        "ZZZQ",
        D("410"),
        "USD",
        as_of=closed,
        market_state="post",
        extended_price=D("409.5"),
        extended_as_of=datetime(2026, 1, 2, 22, 30, tzinfo=UTC),
        extended_session="post",
    )
    before = await priced(data, add_stock("ZZZX", currency="USD"), "USD")
    after = await priced(data, add_stock("ZZZQ", currency="USD"), "USD")
    assert before.own == "US$410.00"
    assert before.extended == "Before the open: US$412.10 at 13:05"
    assert after.extended == "After the close: US$409.50 at 22:30"


async def test_a_price_from_outside_regular_hours_is_in_pence_for_a_pence_share(
    data: DataLayer, zzzp: Instrument, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote(
        "ZZZP.L",
        D("74.2"),
        "GBp",
        as_of=TRADED,
        extended_price=D("75.1"),
        extended_as_of=datetime(2026, 1, 2, 17, 10, tzinfo=UTC),
        extended_session="post",
    )
    assert (await priced(data, zzzp, "GBP")).extended == "After the close: 75.1p at 17:10"


async def test_a_source_that_asks_for_a_credit_gets_it_with_the_price(
    data: DataLayer, zzzv: Instrument, monkeypatch: pytest.MonkeyPatch
) -> None:
    credit = Credit("Prices by Made-up Data", "https://made-up.example/", "beside_prices")
    spec = replace(data.registry.get("fake"), credit=credit)
    monkeypatch.setattr(data.registry, "get", lambda provider_id: spec)
    assert (await priced(data, zzzv, "EUR")).credit == credit


async def test_a_credit_for_the_settings_page_is_not_put_beside_a_price(
    data: DataLayer, zzzv: Instrument, monkeypatch: pytest.MonkeyPatch
) -> None:
    credit = Credit("Rates by Made-up Data", "https://made-up.example/", "settings")
    spec = replace(data.registry.get("fake"), credit=credit)
    monkeypatch.setattr(data.registry, "get", lambda provider_id: spec)
    assert (await priced(data, zzzv, "EUR")).credit is None


# --- no price ------------------------------------------------------------------------------


async def test_a_quote_in_another_currency_is_not_shown_as_the_price(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZM", D("5"), "USD")
    found = await one(data, add_stock("ZZZM", currency="EUR"), "GBP")
    assert found == NoPrice("Its price came in USD and not in EUR, so it is not shown.")


async def test_a_price_that_cannot_be_had_is_said_and_never_a_zero(
    data: DataLayer, zzzv: Instrument, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    unknown = add_stock("ZZZK")
    fake_provider.fail("ZZZV.DE", ProviderUnavailable("made-up"))
    found = await price_views(data, [zzzv, unknown], "GBP", locale="en_GB")
    assert found == {
        zzzv.id: NoPrice("No price could be had for it just now."),
        unknown.id: NoPrice("No price could be had for it just now."),
    }


# --- what is asked of the source -----------------------------------------------------------


async def test_many_prices_are_one_request_and_each_rate_is_asked_for_once(
    data: DataLayer, zzzv: Instrument, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZW.DE", D("5"), "EUR")
    other = add_stock("ZZZW.DE")
    found = await price_views(data, [zzzv, other], "GBP", locale="en_GB")
    assert set(found) == {zzzv.id, other.id}
    asked = [call[0] for call in fake_provider.calls]
    assert (asked.count("get_quotes"), asked.count("get_rates")) == (1, 1)


async def test_no_instruments_ask_nobody(data: DataLayer, fake_provider: FakeProvider) -> None:
    assert await price_views(data, [], "GBP", locale="en_GB") == {}
    assert fake_provider.calls == []


def _quote(**changes: object) -> Quote:
    fields: dict[str, object] = {
        "instrument_id": 1,
        "price": D("69.36"),
        "currency": "EUR",
        "prev_close": D("68.84"),
        "as_of": TRADED,
        "market_state": "closed",
        "source": "fake",
    }
    return Quote.model_validate({**fields, **changes})


async def test_a_price_is_built_from_a_quote_and_a_rate_in_hand_and_asks_nobody(
    data: DataLayer, zzzv: Instrument, fake_provider: FakeProvider
) -> None:
    # As a holding carries them: the quote it was valued at, and the rate of that moment.
    rate = Rate(D("0.5"), date(2026, 1, 2))
    with time_machine.travel(LATER_THAT_DAY, tick=False):
        p = price_view(_quote(), zzzv, "GBP", rate, data=data, locale="en_GB")
    assert isinstance(p, PriceView)
    assert (p.own, p.converted, p.converted_note) == ("€69.36", "£34.68", None)
    assert p.source_line == "at close 17:35 CET, from Fake"
    assert fake_provider.calls == []


def test_on_the_day_of_a_split_the_change_is_measured_across_the_split(
    data: DataLayer, zzzv: Instrument
) -> None:
    # T14-c5: two for one, and the price is half the previous close: the value is unchanged.
    half = SplitToday(Fraction(1, 2))

    def change(prev_close: str, split_today: SplitToday | None) -> tuple[str, str, str | None]:
        quote = _quote(price=D("100"), prev_close=D(prev_close))
        p = price_view(quote, zzzv, "EUR", None, data=data, locale="en_GB", split_today=split_today)
        assert isinstance(p, PriceView) and p.change is not None
        return p.change.direction, p.change.money.text, p.change.percent

    # The source's previous close is still counted in the old shares.
    assert change("200", half) == ("flat", "€0.00", "0%")
    assert change("196", half) == ("up", "€2.00", "2.04%")
    # It is counted in the new shares already: nothing is scaled twice.
    assert change("98", half) == ("up", "€2.00", "2.04%")
    # On any other day the previous close is as the source gives it.
    assert change("200", None) == ("down", "€100.00", "50%")

    # G3 review M2: with yesterday's close stored (166 for a share of today) a real fall
    # of about 40% is a fall, on either basis; without it, it would read as a rise.
    stored = SplitToday(
        Fraction(1, 2), close_before=D("166"), began=datetime(2026, 1, 1, 23, 0, tzinfo=UTC)
    )
    assert change("332", stored) == ("down", "€66.00", "39.76%")
    assert change("166", stored) == ("down", "€66.00", "39.76%")
    assert change("166", half) == ("up", "€17.00", "20.48%")


def test_a_holding_with_no_quote_or_no_rate_says_so(data: DataLayer, zzzv: Instrument) -> None:
    assert price_view(None, zzzv, "GBP", None, data=data, locale="en_GB") == NoPrice(
        "No price could be had for it just now."
    )
    no_rate = price_view(_quote(), zzzv, "GBP", None, data=data, locale="en_GB")
    assert isinstance(no_rate, PriceView)
    assert (no_rate.converted, no_rate.converted_note) == (
        None,
        "no exchange rate to GBP just now",
    )
    daily = Rate(D("0.5"), date(2026, 1, 1), live=False)
    stale = price_view(_quote(), zzzv, "GBP", daily, data=data, locale="en_GB")
    assert isinstance(stale, PriceView)
    assert stale.converted_note == "at the rate of 1 Jan 2026"
