"""Holdings and gains, worked out from what is stored each time they are read.

The provider is a ``FakeProvider`` under a made-up id. Every symbol, price, rate and
split is made up, but for the dates and ratios of the two real splits of the golden
cases, which are public facts.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

import money_data
import pytest
from golden_dashboard import GoldenIds, store_golden_dashboard
from money_data import NOW, TODAY
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from stored_data import MAIN, Breakable, ManualClock, wired

from stocker.config import Settings
from stocker.db.models import (
    CorporateAction,
    FxRateRow,
    Instrument,
    Portfolio,
    PriceBar,
    PriceSeries,
    Setting,
    Transaction,
)
from stocker.domain.dividend_maths import GainParts
from stocker.domain.errors import ProviderUnavailable
from stocker.domain.exact import divide, maths
from stocker.domain.gains import Amount, Gain, Rate, Realised
from stocker.domain.types import FxRate
from stocker.services import user_settings
from stocker.services.corporate_actions import CorporateActionsService
from stocker.services.dividends import DividendService, DividendTotal, add_manual, ignore
from stocker.services.fx import FxService
from stocker.services.history import HistoryService
from stocker.services.holdings import (
    DayChange,
    Holding,
    HoldingsService,
    MissingRate,
    Summary,
    cost_and_shares,
    day_change_of,
    figures_missing,
)
from stocker.services.portfolios import PortfolioError, set_cost_method
from stocker.services.quotes import QuoteService

D = Decimal


class NoRates(Breakable):
    """A fake whose exchange rates alone cannot be asked for: its prices still can."""

    id = MAIN
    display_name = "Made Up Main"
    rates_down = False

    async def get_rates(self, base: str, quotes: list[str]) -> list[FxRate]:
        if self.rates_down:
            self.calls.append(("get_rates", (base, *quotes)))
            raise ProviderUnavailable("down")
        return await super().get_rates(base, quotes)

    async def get_historical(self, base: str, quote: str, on: date) -> FxRate:
        if self.rates_down:
            self.calls.append(("get_historical", (base, quote, on)))
            raise ProviderUnavailable("down")
        return await super().get_historical(base, quote, on)


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def fake(clock: ManualClock) -> NoRates:
    return NoRates(clock)


@pytest.fixture
def holdings(
    session_factory: sessionmaker[Session], settings: Settings, clock: ManualClock, fake: NoRates
) -> HoldingsService:
    router, registry = wired(settings, clock, [fake])
    quotes = QuoteService(router, session_factory, registry, settings, clock)
    fx = FxService(router, session_factory, settings, clock)
    history = HistoryService(router, session_factory, registry, settings, clock)
    actions = CorporateActionsService(router, session_factory, history, clock)
    dividends = DividendService(session_factory, actions, history, fx, clock)
    return HoldingsService(session_factory, quotes, fx, dividends, clock)


def a5(session: Session, portfolio: Portfolio, share: Instrument) -> None:
    """The trades of golden case A5: two buys, then two sells, the second with fees."""
    money_data.trade(session, portfolio, share, "buy", date(2024, 1, 10), 10, 10)
    money_data.trade(session, portfolio, share, "buy", date(2024, 2, 10), 10, 20)
    money_data.trade(session, portfolio, share, "sell", date(2024, 3, 10), 5, 30)
    money_data.trade(session, portfolio, share, "sell", date(2024, 4, 10), 10, 40, fees=D("10"))


def everything_stored(session_factory: sessionmaker[Session]) -> list[object]:
    """What a summary must leave as it found it: trades, portfolios, settings, daily rates."""
    with session_factory() as session:
        trades = [
            (row.id, row.side, row.trade_date, row.quantity, row.price, row.fees, row.paid_total)
            for row in session.scalars(select(Transaction).order_by(Transaction.id))
        ]
        portfolios = [
            (row.id, row.name, row.cost_method) for row in session.scalars(select(Portfolio))
        ]
        settings = [(row.key, row.value) for row in session.scalars(select(Setting))]
        splits = [
            (row.instrument_id, row.ex_date, row.status)
            for row in session.scalars(select(CorporateAction))
        ]
        return [trades, portfolios, settings, splits]


# --- the golden cases, through the database and the services ------------------------------


async def test_the_three_currency_holding_end_to_end(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    # Golden case B5: priced in yen, paid for in pounds, shown in dollars.
    with session_factory.begin() as session:
        p = money_data.portfolio(session)
        share = money_data.instrument(session, currency="JPY")
        money_data.trade(
            session,
            p,
            share,
            "buy",
            date(2024, 3, 1),
            100,
            2000,
            fees=D("500"),
            paid_currency="GBP",
            paid_total=D("1105.00"),
        )
        share_id, portfolio_id = share.id, p.id
    fake.set_quote("ZZZT", D("2500"), "JPY")
    fake.set_historical_rate("JPY", "USD", date(2024, 3, 1), D("0.0070"))
    fake.set_rate("JPY", "USD", D("0.0065"))
    fake.set_rate("JPY", "GBP", D("0.0052"))

    summary = await holdings.summary("USD")
    (h,) = summary.holdings
    assert (h.portfolio_id, h.instrument_id, h.quote_currency, h.method) == (
        portfolio_id,
        share_id,
        "JPY",
        "fifo",
    )
    assert h.cost_in_quote is not None and h.gain is not None
    assert (h.quantity, h.cost_in_quote.value, h.gain.value, h.gain.cost, h.gain.cost_at_live) == (
        D("100"),
        D("200500"),
        D("1625"),
        D("1403.5"),
        D("1303.25"),
    )
    assert (h.gain.total, h.gain.price, h.gain.fx, h.gain.estimated) == (
        D("221.5"),
        D("321.75"),
        D("-100.25"),
        True,
    )
    assert h.cost_price == D("2005") and h.cost_in_quote.currency == "JPY"
    assert h.quote is not None and (h.quote.price, h.quote.source) == (D("2500"), MAIN)
    assert h.live_rate == Rate(D("0.0065"), fake._today())
    assert h.realised is None and not h.sold and h.problems == () and h.missing_rates == ()
    assert (summary.display, summary.gain, summary.left_out) == ("USD", h.gain, ())
    assert summary.realised == Realised.zero("USD")
    assert not h.gain.provisional

    in_pounds = await holdings.summary("GBP")
    # What was really paid: no historical rate comes into it.
    assert in_pounds.gain.cost == D("1105") and not in_pounds.gain.estimated
    assert in_pounds.gain.fx == D("-62.4")
    in_yen = await holdings.summary("JPY")
    assert in_yen.gain.fx == 0 and in_yen.holdings[0].live_rate is None
    assert in_yen.left_out == ()


async def test_changing_the_method_recalculates_and_stores_nothing(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        p = money_data.portfolio(session)
        a5(session, p, money_data.instrument(session))
        portfolio_id = p.id
    fake.set_quote("ZZZT", D("50"))
    before = everything_stored(session_factory)

    (first,) = (await holdings.summary("USD")).holdings
    assert first.method == "fifo" and first.sold
    assert first.realised is not None and first.cost_in_quote is not None
    assert (first.realised.gain, first.cost_in_quote.value) == (D("340"), D("100"))
    assert (first.quantity, first.cost_price) == (D("5"), D("20"))
    assert everything_stored(session_factory) == before

    with session_factory.begin() as session:
        set_cost_method(session, portfolio_id, "average")
    (second,) = (await holdings.summary("USD")).holdings
    assert second.method == "average"
    assert second.realised is not None and second.cost_in_quote is not None
    assert (second.realised.gain, second.cost_in_quote.value) == (D("315"), D("75"))
    assert (second.quantity, second.cost_price) == (D("5"), D("15"))
    # Nothing changed but the method.
    after = everything_stored(session_factory)
    assert after[0] == before[0] and after[2:] == before[2:]
    assert after[1] == [(portfolio_id, "Broker A", "average")]


async def test_all_portfolios_is_the_sum_of_each_by_its_own_method(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        # Stored in this order, and shown in the order of their names.
        average = money_data.portfolio(session, "Broker B", "average")
        fifo = money_data.portfolio(session, "Broker A", "fifo")
        share = money_data.instrument(session)
        a5(session, fifo, share)
        a5(session, average, share)
        fifo_id, average_id = fifo.id, average.id
    fake.set_quote("ZZZT", D("50"))

    everything = await holdings.summary("USD")
    one, other = await holdings.summary("USD", fifo_id), await holdings.summary("USD", average_id)
    assert [(h.portfolio_id, h.method) for h in everything.holdings] == [
        (fifo_id, "fifo"),
        (average_id, "average"),
    ]
    assert everything.realised.gain == D("340") + D("315")
    assert everything.gain == one.gain + other.gain
    assert everything.realised == one.realised + other.realised
    assert everything.holdings == one.holdings + other.holdings
    with maths():
        assert everything.gain.total == (D("250") - D("100")) + (D("250") - D("75"))


async def test_a_portfolio_that_is_not_there_is_refused(holdings: HoldingsService) -> None:
    with pytest.raises(PortfolioError):
        await holdings.summary("USD", 99)
    with pytest.raises(ValueError):
        await holdings.summary("GBp")


async def test_with_no_trades_there_is_nothing_and_nobody_is_asked(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        money_data.portfolio(session)
        money_data.instrument(session)
    assert await holdings.summary("GBP") == Summary(
        "GBP",
        (),
        Gain.zero("GBP"),
        Realised.zero("GBP"),
        (),
        dividends=DividendTotal("GBP", D(0), False, False, 0, ()),
        parts=GainParts(D(0), D(0), D(0), D(0), False),
        realised_with_dividends=D(0),
    )
    assert fake.calls == []


# --- splits ------------------------------------------------------------------------------


async def test_a_split_stored_after_the_buy_changes_the_count_and_not_the_cost(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    # Golden case A1: twenty bought, then five for one and three for one.
    with session_factory.begin() as session:
        share = money_data.instrument(session)
        money_data.trade(
            session, money_data.portfolio(session), share, "buy", date(2016, 3, 1), 20, 200
        )
    fake.set_quote("ZZZT", D("20"))
    (before,) = (await holdings.summary("USD")).holdings
    assert before.cost_in_quote is not None
    assert (before.quantity, before.cost_in_quote.value) == (D("20"), D("4000"))

    with session_factory.begin() as session:
        (share,) = session.scalars(select(Instrument))
        money_data.stored_split(session, share, date(2020, 8, 31), 1, 5)
        money_data.stored_split(session, share, date(2022, 8, 25), 1, 3)
    (after,) = (await holdings.summary("USD")).holdings
    assert after.cost_in_quote is not None and after.gain is not None
    assert (after.quantity, after.cost_in_quote.value) == (D("300"), D("4000"))
    with maths():
        assert after.cost_price == (D("4000") / D("300")).quantize(D(1).scaleb(-30))
    assert (after.gain.value, after.gain.cost) == (D("6000"), D("4000"))


@pytest.mark.parametrize("prev_close", ["200", "100"])
async def test_on_the_day_of_a_split_todays_change_is_measured_across_the_split(
    holdings: HoldingsService,
    session_factory: sessionmaker[Session],
    fake: NoRates,
    prev_close: str,
) -> None:
    # T14-c5: ten bought at 200, two for one today. The source's previous close is 200,
    # as shares were counted yesterday, or 100 already: either way a price of 101 is 1 up
    # on each of twenty shares.
    with session_factory.begin() as session:
        share = money_data.instrument(session)
        money_data.trade(
            session, money_data.portfolio(session), share, "buy", date(2026, 3, 1), 10, 200
        )
        money_data.stored_split(session, share, TODAY, 1, 2)
    fake.set_quote("ZZZT", D("101"), prev_close=D(prev_close))
    s = await holdings.summary("USD")
    (held,) = s.holdings
    assert held.split_today is not None and held.split_today.factor == Fraction(1, 2)
    assert (held.quantity, held.day_change) == (D("20"), D("20"))
    assert s.day_change == DayChange("USD", amount=D("20"), before=D("2000"))


@pytest.mark.parametrize("ratio_to", [2, 3])
@pytest.mark.parametrize("on_the_old_basis", [True, False])
@pytest.mark.parametrize(("price", "changed"), [("102", "2"), ("60", "-40"), ("50", "-50")])
async def test_on_a_split_day_a_large_real_move_keeps_its_sign_and_its_size_in_money(
    holdings: HoldingsService,
    session_factory: sessionmaker[Session],
    fake: NoRates,
    ratio_to: int,
    on_the_old_basis: bool,
    price: str,
    changed: str,
) -> None:
    # G3 review M2: ten bought, a split today, and yesterday's close stored as 100 for a
    # share of today. Each share of today moved by ``changed``, whichever basis the
    # source's previous close is on.
    with session_factory.begin() as session:
        share = money_data.instrument(session)
        money_data.trade(
            session, money_data.portfolio(session), share, "buy", date(2026, 3, 1), 10, 200
        )
        money_data.stored_split(session, share, TODAY, 1, ratio_to)
        yesterday = TODAY - timedelta(days=1)
        session.add(
            PriceSeries(
                instrument_id=share.id,
                interval="1d",
                adjusted_through=yesterday,
                provider=MAIN,
                fetched_at=NOW,
            )
        )
        session.add(
            PriceBar(
                instrument_id=share.id,
                interval="1d",
                ts=datetime(yesterday.year, yesterday.month, yesterday.day, tzinfo=UTC),
                open=D(100 * ratio_to),
                high=D(100 * ratio_to),
                low=D(100 * ratio_to),
                close=D(100 * ratio_to),
                volume=None,
            )
        )
    fake.set_quote("ZZZT", D(price), prev_close=D(100 * ratio_to if on_the_old_basis else 100))
    s = await holdings.summary("USD")
    (held,) = s.holdings
    shares = 10 * ratio_to
    assert (held.quantity, held.day_change) == (D(shares), D(changed) * shares)
    assert s.day_change is not None
    assert s.day_change.percent == divide(D(changed), D(100))


async def test_a_split_of_another_day_leaves_todays_change_as_the_source_has_it(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        share = money_data.instrument(session)
        money_data.trade(
            session, money_data.portfolio(session), share, "buy", date(2026, 3, 1), 10, 200
        )
        money_data.stored_split(session, share, date(2026, 3, 11), 1, 2)
    fake.set_quote("ZZZT", D("101"), prev_close=D("200"))
    (held,) = (await holdings.summary("USD")).holdings
    assert (held.split_today, held.day_change) == (None, D("-1980"))


async def test_an_ignored_split_is_not_applied(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        share = money_data.instrument(session)
        money_data.trade(
            session, money_data.portfolio(session), share, "buy", date(2016, 3, 1), 20, 200
        )
        money_data.stored_split(session, share, date(2020, 8, 31), 1, 5, status="ignored")
        money_data.stored_split(session, share, date(2022, 8, 25), 1, 3, status="manual")
    fake.set_quote("ZZZT", D("20"))
    (h,) = (await holdings.summary("USD")).holdings
    assert h.quantity == D("60") and h.problems == ()


async def test_an_oversold_holding_is_left_out_and_named(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        share = money_data.instrument(session)
        p = money_data.portfolio(session)
        money_data.trade(session, p, share, "buy", date(2024, 1, 10), 10, 100)
        split = money_data.stored_split(session, share, date(2024, 2, 1), 1, 2)
        money_data.trade(session, p, share, "sell", date(2024, 3, 1), 20, 60)
        session.flush()
        # The split the sell counted on is now to be ignored: ten are held, twenty sold.
        split.status = "ignored"
    fake.set_quote("ZZZT", D("70"))

    summary = await holdings.summary("USD")
    (h,) = summary.holdings
    assert summary.left_out == (h,)
    assert summary.left_out[0].problems == ("oversold",) and summary.holdings[0].gain is None
    assert (h.quantity, h.cost_in_quote, h.cost_price, h.realised) == (D(0), None, None, None)
    assert h.quote is None and h.live_rate is None
    assert summary.gain == Gain.zero("USD") and summary.realised == Realised.zero("USD")
    # Nothing is known to be held, so no price was asked for.
    assert not any(name == "get_quotes" for name, _ in fake.calls)


async def test_shares_all_sold_have_a_realised_figure_and_no_gain(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        share = money_data.instrument(session)
        p = money_data.portfolio(session)
        money_data.trade(session, p, share, "buy", date(2024, 1, 10), 10, 100)
        money_data.trade(session, p, share, "sell", date(2024, 3, 1), 10, 130, fees=D("5"))
    fake.set_quote("ZZZT", D("70"))
    summary = await holdings.summary("USD")
    (h,) = summary.holdings
    assert (h.quantity, h.gain, h.cost_in_quote, h.cost_price) == (D(0), None, None, None)
    assert h.quote is None and h.problems == () and h.sold
    assert h.realised == Realised("USD", proceeds=D("1295"), cost=D("1000"))
    assert summary.realised == h.realised and summary.gain == Gain.zero("USD")
    assert summary.left_out == ()
    # Nothing is held, so no price was asked for.
    assert fake.calls == []


# --- what cannot be worked out -----------------------------------------------------------


def two_holdings(session_factory: sessionmaker[Session], fake: NoRates) -> tuple[int, int]:
    """One share in dollars and one in Swiss francs, each bought once. Returns their ids."""
    with session_factory.begin() as session:
        p = money_data.portfolio(session)
        first = money_data.instrument(session, ticker="ZZZA")
        second = money_data.instrument(session, currency="CHF", ticker="ZZZB")
        money_data.trade(session, p, first, "buy", date(2024, 1, 10), 10, 100)
        money_data.trade(session, p, second, "buy", date(2024, 1, 10), 10, 100)
        ids = first.id, second.id
    fake.set_quote("ZZZA", D("150"))
    fake.set_quote("ZZZB", D("150"), "CHF")
    return ids


async def test_a_holding_with_no_rate_is_left_out_of_the_total_and_named(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    first_id, second_id = two_holdings(session_factory, fake)
    # Francs to dollars is carried by nobody; dollars to francs is, and is not turned round.
    fake.set_rate("USD", "CHF", D("0.9"))
    fake.set_historical_rate("USD", "CHF", date(2024, 1, 10), D("0.9"))

    summary = await holdings.summary("USD")
    first_alone = Gain("USD", value=D("1500"), cost=D("1000"), cost_at_live=D("1000"))
    assert [h.instrument_id for h in summary.holdings] == [first_id, second_id]
    assert [h.instrument_id for h in summary.left_out] == [second_id]
    left = summary.left_out[0]
    assert left.problems == ("no_rate",) and left.gain is None
    assert left.missing_rates == (MissingRate("CHF", "USD", None, "none"),)
    # What needs no rate still stands.
    assert left.cost_in_quote is not None and left.quote is not None
    assert (left.quantity, left.cost_in_quote.value, left.cost_price) == (
        D("10"),
        D("1000"),
        D("100"),
    )
    assert left.quote.price == D("150") and left.live_rate is None
    # Not short by a zero, and not raised.
    assert summary.gain == first_alone
    assert ("get_rates", ("USD", "CHF")) not in fake.calls

    # With the current rate but none for the day of the trade, the cost is what is missing.
    fake.set_rate("CHF", "USD", D("1.1"))
    again = await holdings.summary("USD")
    assert again.left_out[0].problems == ("no_rate",) and again.left_out[0].gain is None
    assert again.left_out[0].missing_rates == (
        MissingRate("CHF", "USD", date(2024, 1, 10), "none"),
    )
    assert again.left_out[0].live_rate == Rate(D("1.1"), fake._today())
    assert again.gain == first_alone


async def test_a_rate_source_that_is_down_reads_as_later(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    _first_id, second_id = two_holdings(session_factory, fake)
    fake.set_rate("CHF", "USD", D("1.1"))
    fake.set_historical_rate("CHF", "USD", date(2024, 1, 10), D("1.2"))
    fake.rates_down = True

    summary = await holdings.summary("USD")
    (left,) = summary.left_out
    assert left.instrument_id == second_id and left.problems == ("rate_later",)
    assert left.gain is None and left.quote is not None
    assert left.missing_rates == (MissingRate("CHF", "USD", None, "later"),)
    assert summary.gain.value == D("1500")

    # Asked again when the source answers, it is all there: nothing was kept as "none".
    fake.rates_down = False
    summary = await holdings.summary("USD")
    assert summary.left_out == ()
    with maths():
        assert summary.gain.value == D("1500") + D("1500") * D("1.1")
        assert summary.gain.cost == D("1000") + D("1000") * D("1.2")


async def test_what_was_sold_can_be_left_out_while_what_is_held_is_counted(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        p = money_data.portfolio(session)
        share = money_data.instrument(session, currency="CHF")
        # Paid for in dollars, so its cost in dollars needs no rate. The sell does.
        money_data.trade(
            session,
            p,
            share,
            "buy",
            date(2024, 1, 10),
            10,
            100,
            paid_currency="USD",
            paid_total=D("1200"),
        )
        money_data.trade(session, p, share, "sell", date(2024, 3, 1), 4, 150)
    fake.set_quote("ZZZT", D("150"), "CHF")
    fake.set_rate("CHF", "USD", D("1.1"))

    summary = await holdings.summary("USD")
    (h,) = summary.holdings
    assert h.gain is not None and h.realised is None and h.sold
    assert h.problems == ("no_rate",)
    assert h.missing_rates == (MissingRate("CHF", "USD", date(2024, 3, 1), "none"),)
    assert summary.left_out == (h,)
    # The gain on what is held is in the total; the sold part is not, and is not a zero.
    assert summary.gain == h.gain and summary.realised == Realised.zero("USD")
    with maths():
        assert (h.gain.value, h.gain.cost) == (D("6") * D("150") * D("1.1"), D("720"))


async def test_fees_that_need_a_rate_there_is_none_for_leave_the_cost_out(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        share = money_data.instrument(session)
        # Fees in pounds, and neither a total nor a rate to say what they came to in dollars.
        money_data.trade(
            session,
            money_data.portfolio(session),
            share,
            "buy",
            date(2024, 2, 1),
            10,
            100,
            fees=D("5"),
            fee_currency="GBP",
            paid_currency="GBP",
        )
    fake.set_quote("ZZZT", D("120"))
    summary = await holdings.summary("USD")
    (h,) = summary.holdings
    assert (h.cost_in_quote, h.cost_price, h.gain) == (None, None, None)
    assert h.quantity == D("10") and h.quote is not None
    assert h.problems == ("no_rate",)
    assert h.missing_rates == (MissingRate("GBP", "USD", date(2024, 2, 1), "none"),)
    assert summary.left_out == (h,) and summary.gain == Gain.zero("USD")

    fake.set_historical_rate("GBP", "USD", date(2024, 2, 1), D("1.25"))
    (h,) = (await holdings.summary("USD")).holdings
    assert h.cost_in_quote is not None and h.gain is not None and h.problems == ()
    assert (h.cost_in_quote.value, h.cost_in_quote.estimated, h.gain.cost) == (
        D("1006.25"),
        True,
        D("1006.25"),
    )


async def test_a_holding_with_a_problem_is_always_missing_a_figure(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    # Pre-flight ruling 83. Fees that need a rate no source has, in the currency paid in,
    # in the stock's own and in a third; a sale of some; and every rate source down. The
    # gain goes through the same rates as the cost in the stock's own currency, so a
    # problem never leaves both gains standing, and the page never says a holding is
    # left out of a gain it is in.
    with session_factory.begin() as session:
        share = money_data.instrument(session)
        mine = money_data.portfolio(session)
        money_data.trade(
            session,
            mine,
            share,
            "buy",
            date(2024, 2, 1),
            10,
            100,
            fees=D("5"),
            fee_currency="GBP",
            paid_currency="GBP",
        )
        money_data.trade(session, mine, share, "sell", date(2024, 3, 1), 4, 110)
    fake.set_quote("ZZZT", D("120"))
    fake.set_rate("USD", "GBP", D("0.8"))
    fake.set_rate("USD", "EUR", D("0.9"))
    seen = 0
    for down in (False, True):
        fake.rates_down = down
        for display in ("USD", "GBP", "EUR"):
            summary = await holdings.summary(display)
            for holding in summary.left_out:
                assert holding.problems
                assert figures_missing(holding) != (False, False), (display, down)
                seen += 1
    assert seen == 6


async def test_a_trade_dated_today_is_provisional_and_nothing_is_stored(
    holdings: HoldingsService,
    session_factory: sessionmaker[Session],
    session: Session,
    fake: NoRates,
) -> None:
    with session_factory.begin() as writing:
        share = money_data.instrument(writing, currency="EUR")
        money_data.trade(writing, money_data.portfolio(writing), share, "buy", TODAY, 10, 100)
    fake.set_quote("ZZZT", D("110"), "EUR")
    fake.set_rate("EUR", "USD", D("1.10"))
    fake.set_historical_rate("EUR", "USD", TODAY, D("1.08"))

    summary = await holdings.summary("USD")
    assert summary.gain.provisional and summary.gain.estimated
    assert summary.holdings[0].gain == summary.gain and summary.left_out == ()
    assert summary.gain.cost == D("1080")
    assert session.scalars(select(FxRateRow).where(FxRateRow.kind == "daily")).all() == []


async def test_a_holding_with_no_price_keeps_its_cost_and_is_left_out_of_the_gain(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        p = money_data.portfolio(session)
        share = money_data.instrument(session)
        a5(session, p, share)
    # No quote was ever set: the provider does not know the symbol.
    summary = await holdings.summary("USD")
    (h,) = summary.holdings
    assert h.problems == ("no_price",) and h.gain is None and h.quote is None
    assert h.cost_in_quote is not None and h.realised is not None
    assert (h.quantity, h.cost_in_quote.value, h.cost_price) == (D("5"), D("100"), D("20"))
    assert h.realised.gain == D("340")
    assert summary.left_out == (h,) and summary.gain == Gain.zero("USD")
    # What was sold needs no price, and is counted.
    assert summary.realised == h.realised


async def test_a_price_in_another_currency_is_not_used(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        share = money_data.instrument(session)
        money_data.trade(
            session, money_data.portfolio(session), share, "buy", date(2024, 1, 10), 10, 100
        )
    # The instrument is stored as priced in dollars.
    fake.set_quote("ZZZT", D("150"), "EUR")
    summary = await holdings.summary("USD")
    (h,) = summary.holdings
    assert h.problems == ("currency_mismatch",) and h.gain is None
    # The quote is kept, so that what came can be named.
    assert h.quote is not None and h.quote.currency == "EUR"
    assert h.cost_in_quote is not None and h.cost_in_quote.value == D("1000")
    assert summary.left_out == (h,) and summary.gain == Gain.zero("USD")


async def test_prices_are_asked_for_once_for_all_holdings(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        p, q = money_data.portfolio(session), money_data.portfolio(session, "Broker B")
        for ticker in ("ZZZA", "ZZZB", "ZZZC"):
            share = money_data.instrument(session, ticker=ticker)
            money_data.trade(session, p, share, "buy", date(2024, 1, 10), 10, 100)
            # The same share in two portfolios is one price.
            money_data.trade(session, q, share, "buy", date(2024, 1, 11), 1, 100)
            fake.set_quote(ticker, D("150"))
    summary = await holdings.summary("USD")
    assert len(summary.holdings) == 6 and summary.left_out == ()
    assert [h.quote.price for h in summary.holdings if h.quote is not None] == [D("150")] * 6
    asked = [args for name, args in fake.calls if name == "get_quotes"]
    assert len(asked) == 1 and sorted(asked[0]) == ["ZZZA", "ZZZB", "ZZZC"]  # type: ignore[type-var]


# --- dividends ---------------------------------------------------------------------------


def a_dividend(
    session: Session,
    portfolio: Portfolio,
    share: Instrument,
    received: str,
    ex_date: date = date(2024, 5, 20),
    currency: str = "GBP",
) -> int:
    """A dividend the user typed: ``received`` of ``currency``, for twenty shares."""
    return add_manual(
        session,
        portfolio_id=portfolio.id,
        instrument_id=share.id,
        ex_date=ex_date,
        currency=currency,
        per_share=D(received) / 20,
        shares_held=D("20"),
        received_total=D(received),
        now=NOW,
    ).id


def b1(session: Session, fake: NoRates) -> tuple[Portfolio, Instrument]:
    """Golden case B1: twenty at 50 euros for 860 pounds, now 60 euros at 0.90."""
    p = money_data.portfolio(session)
    share = money_data.instrument(session, currency="EUR")
    money_data.trade(
        session,
        p,
        share,
        "buy",
        date(2024, 1, 10),
        20,
        50,
        paid_currency="GBP",
        paid_total=D("860.00"),
    )
    fake.set_quote("ZZZT", D("60"), "EUR")
    fake.set_rate("EUR", "GBP", D("0.90"))
    return p, share


async def test_dividends_are_beside_the_gain_until_the_setting_counts_them(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    # Golden case C4 on B1: a gain of 220, of which 180 from the price and 40 from the
    # rate, and 21.93 of dividends.
    with session_factory.begin() as session:
        a_dividend(session, *b1(session, fake), "21.93")
    off = await holdings.summary("GBP")
    assert (off.parts.total, off.parts.dividends, off.parts.counted) == (
        D("220"),
        D("21.93"),
        False,
    )
    assert off.parts.total == off.gain.total
    assert off.dividends == DividendTotal("GBP", D("21.93"), False, False, 0, ())
    assert off.realised_with_dividends == 0
    (held,) = off.holdings
    assert (held.dividends, held.dividends_estimated, held.dividends_provisional) == (
        D("21.93"),
        False,
        False,
    )

    on = await holdings.summary("GBP", count_dividends=True)
    with maths():
        assert on.parts.total == D("241.93") == on.parts.price + on.parts.fx + on.parts.dividends
    assert (on.parts.price, on.parts.fx, on.parts.dividends, on.parts.counted) == (
        D("180"),
        D("40"),
        D("21.93"),
        True,
    )
    # The gain itself is the same either way.
    assert on.gain == off.gain and on.dividends == off.dividends and on.holdings == off.holdings


async def test_the_setting_is_off_until_it_is_switched_on(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        a_dividend(session, *b1(session, fake), "21.93")
    assert not (await holdings.summary("GBP")).parts.counted
    with session_factory.begin() as session:
        user_settings.set_count_dividends_in_gains(session, True)
    counted = await holdings.summary("GBP")
    assert counted.parts.counted and counted.parts.total == D("241.93")
    # Asked for one way or the other, the setting is not consulted.
    assert (await holdings.summary("GBP", count_dividends=False)).parts.total == D("220")
    with session_factory.begin() as session:
        user_settings.set_count_dividends_in_gains(session, False)
    assert (await holdings.summary("GBP")).parts.total == D("220")
    assert (await holdings.summary("GBP", count_dividends=True)).parts.counted


async def test_dividends_of_shares_all_sold_join_the_sold_figure_when_counted(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        p, held = b1(session, fake)
        a_dividend(session, p, held, "21.93")
        # Ten bought at 10 pounds and sold at 12: a gain of 20, and 5.50 of dividends.
        gone = money_data.instrument(session, currency="GBP", ticker="ZZZU")
        money_data.trade(session, p, gone, "buy", date(2024, 2, 1), 10, 10)
        money_data.trade(session, p, gone, "sell", date(2024, 7, 1), 10, 12)
        a_dividend(session, p, gone, "5.50")
        # A dividend of something there is no trade in at all is not lost either.
        never = money_data.instrument(session, currency="GBP", ticker="ZZZN")
        a_dividend(session, p, never, "1.00")

    off = await holdings.summary("GBP")
    assert off.dividends.amount == D("28.43")
    assert (off.parts.dividends, off.parts.total) == (D("21.93"), D("220"))
    assert off.realised.gain == D("20") == off.realised_with_dividends
    assert [h.dividends for h in off.holdings] == [D("21.93"), D("5.50")]

    on = await holdings.summary("GBP", count_dividends=True)
    # Each dividend is counted once: with what is held, or with what was sold.
    assert (on.parts.dividends, on.parts.total) == (D("21.93"), D("241.93"))
    assert (on.realised.gain, on.realised_with_dividends) == (D("20"), D("26.50"))
    assert on.dividends.amount == D("28.43")
    with maths():
        assert on.parts.dividends + (on.realised_with_dividends - on.realised.gain) == D("28.43")


async def test_a_holding_left_out_of_the_gain_keeps_its_dividends_out_of_it_too(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        p, share = b1(session, fake)
        a_dividend(session, p, share, "21.93")
        unpriced = money_data.instrument(session, currency="GBP", ticker="ZZZU")
        money_data.trade(session, p, unpriced, "buy", date(2024, 2, 1), 10, 10)
        a_dividend(session, p, unpriced, "5.50")
    on = await holdings.summary("GBP", count_dividends=True)
    assert [h.problems for h in on.holdings] == [(), ("no_price",)]
    # Still held, so not with what was sold; no gain, so not in the gain.
    assert (on.parts.dividends, on.parts.total) == (D("21.93"), D("241.93"))
    assert on.realised_with_dividends == 0 and on.dividends.amount == D("27.43")
    assert on.holdings[1].dividends == D("5.50")


async def test_dividends_of_a_sold_holding_that_is_left_out_stay_out_of_the_sold_figure(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        p, _held = b1(session, fake)
        # Sold, in dollars, and nobody has the rates of its days: no gain is worked out.
        gone = money_data.instrument(session, currency="USD", ticker="ZZZU")
        money_data.trade(session, p, gone, "buy", date(2024, 2, 1), 10, 10)
        money_data.trade(session, p, gone, "sell", date(2024, 7, 1), 10, 12)
        a_dividend(session, p, gone, "5.50")
        # A dividend of something there is no trade in has no holding to be left out.
        never = money_data.instrument(session, currency="GBP", ticker="ZZZN")
        a_dividend(session, p, never, "1.00")
    on = await holdings.summary("GBP", count_dividends=True)
    sold = on.holdings[1]
    assert sold.quantity == 0 and sold.realised is None and sold.problems == ("no_rate",)
    assert sold.dividends == D("5.50")
    # Its dividends are received, and are in neither gain.
    assert on.dividends.amount == D("6.50")
    assert (on.realised.gain, on.realised_with_dividends) == (D("0"), D("1.00"))
    assert on.parts.dividends == 0 and on.parts.total == on.gain.total


async def test_dividends_never_change_what_a_holding_is_worth(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        b1(session, fake)
    before = await holdings.summary("GBP", count_dividends=True)
    with session_factory.begin() as session:
        p, share = (
            session.scalars(select(Portfolio)).one(),
            session.scalars(select(Instrument)).one(),
        )
        a_dividend(session, p, share, "21.93")
    stored = everything_stored(session_factory)
    after = await holdings.summary("GBP", count_dividends=True)
    assert after.gain == before.gain and after.gain.value == D("1080")
    (was,), (now,) = before.holdings, after.holdings
    assert (now.gain, now.cost_in_quote, now.cost_price, now.quantity) == (
        was.gain,
        was.cost_in_quote,
        was.cost_price,
        was.quantity,
    )
    assert (before.parts.total, after.parts.total) == (D("220"), D("241.93"))
    assert everything_stored(session_factory) == stored


async def test_dividends_in_another_currency_are_estimated_and_those_without_a_rate_named(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        p, share = b1(session, fake)
        a_dividend(session, p, share, "10.00", date(2024, 5, 20), "USD")
        no_rate = a_dividend(session, p, share, "9.00", date(2024, 8, 19), "CHF")
        ignored = a_dividend(session, p, share, "8.00", date(2024, 11, 18), "GBP")
        ignore(session, ignored, now=NOW)
        portfolio_id = p.id
    fake.set_historical_rate("USD", "GBP", date(2024, 5, 20), D("0.80"))
    summary = await holdings.summary("GBP", count_dividends=True)
    assert summary.dividends == DividendTotal(
        "GBP", D("8.000"), True, False, 0, ((no_rate, "no_rate"),)
    )
    (held,) = summary.holdings
    assert (held.dividends, held.dividends_estimated) == (D("8"), True)
    assert summary.parts.total == D("228")
    # A dividend that is left out does not make the holding one that is.
    assert held.problems == () and summary.left_out == ()

    one = await holdings.summary("GBP", portfolio_id)
    assert one.dividends == summary.dividends


def test_a_holding_is_plain_data() -> None:
    held = Holding(
        portfolio_id=1,
        instrument_id=2,
        quote_currency="USD",
        method="fifo",
        quantity=D(0),
        cost_in_quote=None,
        cost_price=None,
        quote=None,
        live_rate=None,
        gain=None,
        realised=None,
        problems=(),
    )
    assert (held.sold, held.missing_rates) == (False, ())
    assert (held.value, held.value_in_quote, held.day_change) == (None, None, None)
    assert held.paid_currencies == ()


# --- a holding's value on its own, and what its price did today ---------------------------


def golden(
    session_factory: sessionmaker[Session], fake: NoRates, *, usd: bool = False
) -> GoldenIds:
    with session_factory.begin() as session:
        return store_golden_dashboard(session, fake, provider=MAIN, usd=usd)


def held(summary: Summary, instrument_id: int) -> Holding:
    (one,) = [h for h in summary.holdings if h.instrument_id == instrument_id]
    return one


async def test_the_golden_dashboard_in_pounds(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    ids = golden(session_factory, fake)

    s = await holdings.summary("GBP")
    assert [(h.portfolio_id, h.instrument_id) for h in s.holdings] == [
        (ids.a, ids.zzze),
        (ids.a, ids.zzzj),
        (ids.b, ids.zzzu),
    ]
    assert (s.gain.value, s.gain.cost, s.gain.cost_at_live) == (
        D("3280"),
        D("2770"),
        D("2697.2875"),
    )
    assert (s.gain.total, s.gain.price, s.gain.fx) == (D("510"), D("582.7125"), D("-72.7125"))
    assert (s.gain.estimated, s.gain.provisional, s.left_out) == (False, False, ())
    assert s.day_change == DayChange("GBP", amount=D("20.60"), before=D("3259.40"))
    assert s.day_change is not None and s.day_change.provisional is False
    assert s.day_change.percent == divide(D("20.60"), D("3259.40"))
    assert s.day_change_left_out == ()
    assert [(h.value, h.value_in_quote, h.day_change) for h in s.holdings] == [
        (Amount(D("1080"), "GBP"), D("1200"), D("10.80")),
        (Amount(D("1300"), "GBP"), D("250000"), D("-5.20")),
        (Amount(D("900"), "GBP"), D("1200"), D("15.00")),
    ]

    a = await holdings.summary("GBP", ids.a)
    assert a.day_change is not None
    assert (a.gain.total, a.day_change.amount, a.day_change.before) == (
        D("415"),
        D("5.60"),
        D("2374.40"),
    )
    b = await holdings.summary("GBP", ids.b)
    assert b.day_change is not None
    assert (b.gain.total, b.day_change.amount, b.day_change.before) == (
        D("95"),
        D("15.00"),
        D("885"),
    )


async def test_one_instrument_can_be_asked_for_alone(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    ids = golden(session_factory, fake)
    with session_factory.begin() as session:
        # The euro share again, in the other portfolio, and a dividend of the yen share.
        money_data.trade(
            session,
            session.get_one(Portfolio, ids.b),
            session.get_one(Instrument, ids.zzze),
            "buy",
            date(2024, 1, 10),
            10,
            50,
        )
        add_manual(
            session,
            portfolio_id=ids.a,
            instrument_id=ids.zzzj,
            ex_date=date(2025, 6, 2),
            currency="GBP",
            per_share=D("0.1"),
            shares_held=D("100"),
            received_total=D("10"),
            now=NOW,
        )
    fake.set_historical_rate("EUR", "GBP", date(2024, 1, 10), D("0.86"))
    fake.calls.clear()

    s = await holdings.summary("GBP", instrument_id=ids.zzze)
    assert [(h.portfolio_id, h.instrument_id) for h in s.holdings] == [
        (ids.a, ids.zzze),
        (ids.b, ids.zzze),
    ]
    # Nothing of the other two is worked out or asked for: no price, no rate, no dividend.
    assert [call for call in fake.calls if call[0] == "get_quotes"] == [("get_quotes", ("ZZZE",))]
    assert not any("JPY" in call[1] or "USD" in call[1] for call in fake.calls)
    assert s.dividends.amount == 0
    everything = await holdings.summary("GBP")
    assert list(s.holdings) == [h for h in everything.holdings if h.instrument_id == ids.zzze]
    assert s.gain == s.holdings[0].gain + s.holdings[1].gain
    assert s.day_change == day_change_of(s.holdings, "GBP")

    one = await holdings.summary("GBP", ids.b, instrument_id=ids.zzze)
    assert [(h.portfolio_id, h.instrument_id) for h in one.holdings] == [(ids.b, ids.zzze)]
    # A stock nobody has traded is nothing held, and nobody is asked anything.
    fake.calls.clear()
    nothing = await holdings.summary("GBP", instrument_id=ids.zzze + 1000)
    assert (nothing.holdings, nothing.day_change, fake.calls) == ((), None, [])


async def test_a_summary_without_prices_has_the_same_cost_and_asks_for_none(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    ids = golden(session_factory, fake)
    priced = await holdings.summary("EUR", instrument_id=ids.zzze)
    fake.calls.clear()

    unpriced = await holdings.summary("EUR", instrument_id=ids.zzze, priced=False)

    assert not any(name == "get_quotes" for name, _ in fake.calls)
    assert [h.quote for h in unpriced.holdings] == [None] * len(unpriced.holdings)
    assert [(h.quantity, h.cost_in_quote, h.cost_price) for h in unpriced.holdings] == [
        (h.quantity, h.cost_in_quote, h.cost_price) for h in priced.holdings
    ]
    assert cost_and_shares(unpriced.holdings) == cost_and_shares(priced.holdings) is not None


async def test_the_golden_dashboard_in_dollars_is_estimated(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    ids = golden(session_factory, fake, usd=True)

    s = await holdings.summary("USD")
    assert (
        s.gain.value,
        s.gain.cost,
        s.gain.total,
        s.gain.price,
        s.gain.fx,
        s.gain.estimated,
    ) == (D("4325"), D("3509.75"), D("815.25"), D("765.5"), D("49.75"), True)
    assert s.left_out == ()
    # The dollar share is exact in dollars; the other two went through a trade date's rate.
    assert [h.gain is not None and h.gain.estimated for h in s.holdings] == [True, True, False]
    # What each is worth now is never estimated: only the current rate is in it.
    assert [h.value for h in s.holdings] == [
        Amount(D("1500"), "USD"),
        Amount(D("1625"), "USD"),
        Amount(D("1200"), "USD"),
    ]
    # 20 x 0.60 x 1.25, 100 x -10 x 0.0065 and 10 x 2.
    assert [h.day_change for h in s.holdings] == [D("15"), D("-6.5"), D("20")]
    assert s.day_change == DayChange("USD", amount=D("28.5"), before=D("4296.5"))
    assert held(s, ids.zzzu).value_in_quote == D("1200")


async def test_a_holding_with_no_previous_close_is_left_out_of_today_and_named(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    ids = golden(session_factory, fake)
    fake.set_quote("ZZZU", D("120"), "USD", prev_close=None)

    s = await holdings.summary("GBP")
    assert s.day_change is not None
    assert (s.day_change.amount, s.day_change.before) == (D("5.60"), D("2374.40"))
    assert [h.instrument_id for h in s.day_change_left_out] == [ids.zzzu]
    left = held(s, ids.zzzu)
    assert (left.day_change, left.value, left.problems) == (None, Amount(D("900"), "GBP"), ())
    # It is still in everything else.
    assert (s.gain.value, s.gain.total, s.left_out) == (D("3280"), D("510"), ())


@pytest.mark.parametrize("close", ["0", "-118"])
async def test_a_previous_close_of_nothing_or_less_is_none(
    holdings: HoldingsService,
    session_factory: sessionmaker[Session],
    fake: NoRates,
    close: str,
) -> None:
    ids = golden(session_factory, fake)
    fake.set_quote("ZZZU", D("120"), "USD", prev_close=D(close))

    s = await holdings.summary("GBP")
    assert s.day_change is not None
    assert (s.day_change.amount, s.day_change.before) == (D("5.60"), D("2374.40"))
    assert [h.instrument_id for h in s.day_change_left_out] == [ids.zzzu]
    assert held(s, ids.zzzu).day_change is None


async def test_a_holding_with_a_current_rate_and_no_historical_one_has_its_value_alone(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    ids = golden(session_factory, fake)
    # Everything the three need in dollars, but for euros to dollars on the day of the buy.
    fake.set_rate("EUR", "USD", D("1.25"))
    fake.set_rate("JPY", "USD", D("0.0065"))
    fake.set_historical_rate("JPY", "USD", date(2024, 3, 1), D("0.0070"))

    s = await holdings.summary("USD")
    h = held(s, ids.zzze)
    assert h.value == Amount(D("1500"), "USD") and h.gain is None and h.problems == ("no_rate",)
    assert h.missing_rates == (MissingRate("EUR", "USD", date(2024, 1, 10), "none"),)
    assert (h.value_in_quote, h.day_change) == (D("1200"), D("15"))
    # 1625 + 1200: the total is unchanged, and still does not cover it.
    assert h in s.left_out and s.gain.value == D("2825")
    # Not in the gain, so not in today's change, and not named as missing from it either:
    # ``left_out`` already names it.
    assert s.day_change == DayChange("USD", amount=D("13.5"), before=D("2811.5"))
    assert s.day_change_left_out == ()


async def test_without_the_current_rate_there_is_no_value_and_no_day_change(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    ids = golden(session_factory, fake)

    # Nobody carries euros or yen to dollars.
    s = await holdings.summary("USD")
    for instrument_id in (ids.zzze, ids.zzzj):
        h = held(s, instrument_id)
        assert (h.value, h.day_change, h.gain, h.problems) == (None, None, None, ("no_rate",))
        # One problem, named once.
        assert len(h.missing_rates) == 1 and h.missing_rates[0].on is None
    # What needs no rate is still there.
    assert held(s, ids.zzze).value_in_quote == D("1200")
    assert s.day_change == DayChange("USD", amount=D("20"), before=D("1180"))


async def test_value_and_gain_value_are_the_same_number(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    # Eighteen places in the count and the price, and a rate that divides nothing evenly.
    with session_factory.begin() as session:
        p = money_data.portfolio(session, "Elsewhere")
        share = money_data.instrument(session, currency="EUR")
        money_data.trade(
            session,
            p,
            share,
            "buy",
            date(2024, 1, 10),
            D("1.000000000000000001"),
            D("1000.000000000000000001"),
        )
        money_data.trade(session, p, share, "sell", date(2024, 2, 10), D("0.3"), 1100)
    fake.set_quote("ZZZT", D("1234.567890123456789"), "EUR", prev_close=D("1200.1"))
    fake.set_rate("EUR", "USD", D("1.0912345"))
    fake.set_historical_rate("EUR", "USD", date(2024, 1, 10), D("1.0787878"))
    fake.set_historical_rate("EUR", "USD", date(2024, 2, 10), D("1.0787878"))

    (h,) = (await holdings.summary("USD")).holdings
    assert h.gain is not None and h.value is not None and h.problems == ()
    assert h.value.value == h.gain.value
    assert h.value == Amount(h.gain.value, "USD")
    # The golden three too.
    golden(session_factory, fake, usd=True)
    for h in (await holdings.summary("USD")).holdings:
        assert h.gain is not None and h.value is not None
        assert h.value.value == h.gain.value


async def test_no_day_change_at_all_is_none_not_zero(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    ids = golden(session_factory, fake)
    fake.set_quote("ZZZE", D("60"), "EUR")
    fake.set_quote("ZZZJ", D("2500"), "JPY")
    fake.set_quote("ZZZU", D("120"), "USD")

    s = await holdings.summary("GBP")
    assert s.day_change is None
    assert [h.instrument_id for h in s.day_change_left_out] == [ids.zzze, ids.zzzj, ids.zzzu]
    assert [h.day_change for h in s.holdings] == [None, None, None]
    assert s.gain.value == D("3280")


async def test_with_nothing_held_today_has_nothing_and_names_nobody(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        p = money_data.portfolio(session)
        share = money_data.instrument(session)
        money_data.trade(session, p, share, "buy", date(2024, 1, 10), 10, 10)
        money_data.trade(session, p, share, "sell", date(2024, 2, 10), 10, 20)

    s = await holdings.summary("USD")
    (h,) = s.holdings
    assert (h.value, h.value_in_quote, h.day_change, h.paid_currencies) == (None, None, None, ())
    assert (s.day_change, s.day_change_left_out) == (None, ())


async def test_a_holding_with_no_price_has_no_value_and_is_not_named_twice(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        p = money_data.portfolio(session)
        share = money_data.instrument(session)
        money_data.trade(session, p, share, "buy", date(2024, 1, 10), 10, 10)
    # A price in a currency the share is not stored in is no price.
    fake.set_quote("ZZZT", D("12"), "EUR", prev_close=D("11"))

    s = await holdings.summary("USD")
    (h,) = s.holdings
    assert h.problems == ("currency_mismatch",)
    assert (h.value, h.value_in_quote, h.day_change) == (None, None, None)
    assert h.paid_currencies == ("USD",)
    assert (s.day_change, s.day_change_left_out) == (None, ())


async def test_paid_currencies_are_those_of_the_lots_still_held(
    holdings: HoldingsService, session_factory: sessionmaker[Session], fake: NoRates
) -> None:
    with session_factory.begin() as session:
        fifo = money_data.portfolio(session, "Broker A", "fifo")
        average = money_data.portfolio(session, "Broker B", "average")
        share = money_data.instrument(session, currency="EUR")
        for p in (fifo, average):
            # Paid for in pounds, then in euros, then twice in dollars; the oldest is sold.
            money_data.trade(
                session,
                p,
                share,
                "buy",
                date(2024, 1, 10),
                10,
                50,
                paid_currency="GBP",
                paid_total=D("430"),
            )
            money_data.trade(session, p, share, "buy", date(2024, 2, 10), 10, 50)
            for day in (date(2024, 3, 10), date(2024, 3, 11)):
                money_data.trade(
                    session,
                    p,
                    share,
                    "buy",
                    day,
                    10,
                    50,
                    paid_currency="USD",
                    paid_total=D("550"),
                )
            money_data.trade(session, p, share, "sell", date(2024, 4, 10), 10, 60)
        fifo_id, average_id = fifo.id, average.id
    fake.set_quote("ZZZT", D("60"), "EUR")

    s = await holdings.summary("EUR")
    by_portfolio = {h.portfolio_id: h.paid_currencies for h in s.holdings}
    # First in, first out sold the lot paid for in pounds. Average cost took a quarter of each.
    assert by_portfolio == {fifo_id: ("EUR", "USD"), average_id: ("EUR", "GBP", "USD")}


def test_a_days_change_as_a_fraction_of_what_it_was_worth_before() -> None:
    assert DayChange("GBP", amount=D("5.60"), before=D("2374.40")).percent == divide(
        D("5.60"), D("2374.40")
    )
    assert DayChange("GBP", amount=D("-10"), before=D("40")).percent == D("-0.25")
    assert DayChange("GBP", amount=D("10"), before=D("0")).percent is None
    assert DayChange("GBP", amount=D("10"), before=D("0")).provisional is False


def test_a_summary_built_without_todays_change_has_none() -> None:
    empty = Summary(
        "USD",
        (),
        Gain.zero("USD"),
        Realised.zero("USD"),
        (),
        dividends=DividendTotal("USD", D(0), False, False, 0, ()),
        parts=GainParts(D(0), D(0), D(0), D(0), False),
        realised_with_dividends=D(0),
    )
    assert (empty.day_change, empty.day_change_left_out) == (None, ())
