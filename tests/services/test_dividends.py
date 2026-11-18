"""Dividends: the estimate for each portfolio, the check of its unit, and what was received.

The provider is a ``FakeProvider`` under a made-up id. Every symbol, price, rate and
dividend is made up, but for the dates and ratios of the two real splits of the golden
cases, which are public facts.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import money_data
import pytest
from money_data import LOCALE, NOW, TODAY
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from stored_data import MAIN, SHORT, Breakable, ManualClock, bar, named, series, wired

from stocker.config import Settings
from stocker.db.models import CorporateAction, DividendEntry, Instrument, Portfolio
from stocker.domain.errors import ProviderUnavailable
from stocker.domain.exchanges import load_exchange_table
from stocker.providers.router import InstrumentRef
from stocker.services.corporate_actions import CorporateActionsService
from stocker.services.dividends import (
    CLOSE_REACH,
    DividendError,
    DividendService,
    DividendTotal,
    RefreshResult,
    add_manual,
    confirm,
    delete_manual,
    entries,
    ignore,
    restore,
)
from stocker.services.fx import FxService
from stocker.services.history import HistoryService
from stocker.services.instruments import instrument_refs
from stocker.services.trades import delete_trade, edit_trade

D = Decimal
# A Monday, ten days before the clock's noon of 12 March 2026.
EX = date(2026, 3, 2)
TESLA = ((date(2020, 8, 31), 1, 5), (date(2022, 8, 25), 1, 3))
ONE_DAY = timedelta(days=1)


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def fake(clock: ManualClock) -> Breakable:
    return named(MAIN, clock)


@pytest.fixture
def dividends(
    session_factory: sessionmaker[Session], settings: Settings, clock: ManualClock, fake: Breakable
) -> DividendService:
    router, registry = wired(settings, clock, [fake])
    history = HistoryService(router, session_factory, registry, settings, clock)
    actions = CorporateActionsService(router, session_factory, history, clock)
    fx = FxService(router, session_factory, settings, clock)
    return DividendService(
        session_factory,
        actions,
        history,
        fx,
        clock,
        exchanges=load_exchange_table(settings.data_dir),
    )


class Stored:
    """A share, and the portfolio that trades it."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        currency: str = "USD",
        mic: str | None = None,
        name: str = "Broker A",
        ticker: str = "ZZZT",
    ) -> None:
        self.session_factory = session_factory
        with session_factory.begin() as session:
            self.portfolio_id = money_data.portfolio(session, name).id
            share = money_data.instrument(session, currency=currency, mic=mic, ticker=ticker)
            self.instrument_id = share.id
            self.ref: InstrumentRef = instrument_refs(session, [share.id])[share.id]

    def trade(
        self, side: str, day: date, quantity: int, price: int = 10, portfolio_id: int | None = None
    ) -> int:
        with self.session_factory.begin() as session:
            portfolio = session.get_one(Portfolio, portfolio_id or self.portfolio_id)
            share = session.get_one(Instrument, self.instrument_id)
            return money_data.trade(session, portfolio, share, side, day, quantity, price).id  # type: ignore[arg-type]

    def another_portfolio(self, name: str = "Broker B") -> int:
        with self.session_factory.begin() as session:
            return money_data.portfolio(session, name).id

    def dividend(self, ex_date: date, amount: str, currency: str = "USD") -> None:
        """A stored dividend, as a sync stores one."""
        with self.session_factory.begin() as session:
            session.add(
                CorporateAction(
                    instrument_id=self.instrument_id,
                    type="dividend",
                    ex_date=ex_date,
                    amount=D(amount),
                    currency=currency,
                    source=MAIN,
                    status="applied",
                    detected_at=NOW,
                )
            )

    def split(self, ex_date: date, ratio_from: int, ratio_to: int, source: str = MAIN) -> None:
        with self.session_factory.begin() as session:
            share = session.get_one(Instrument, self.instrument_id)
            row = money_data.stored_split(session, share, ex_date, ratio_from, ratio_to)
            if source != MAIN:
                row.source = source
                row.status = "manual"

    def entries(self) -> list[DividendEntry]:
        with self.session_factory() as session:
            return entries(session)

    def entry(self) -> DividendEntry:
        (entry,) = self.entries()
        return entry


@pytest.fixture
def stored(session_factory: sessionmaker[Session]) -> Stored:
    return Stored(session_factory)


def midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def closes(fake: Breakable, *bars: tuple[date, str], through: date = TODAY) -> None:
    """Make the provider's daily history these closes, adjusted through ``through``."""
    fake.set_history(
        "ZZZT",
        series([bar(midnight(day), close) for day, close in bars], adjusted_through=through),
    )


# --- the estimate ------------------------------------------------------------------------


async def test_an_estimated_entry_for_each_dividend_held_on_its_ex_date(
    dividends: DividendService, stored: Stored
) -> None:
    # Golden case C1 through the database: twenty bought in 2016, five for one in 2020,
    # and a dividend of 0.10 a share as paid on 15 January 2021.
    stored.trade("buy", date(2016, 3, 1), 20, 200)
    for ex_date, ratio_from, ratio_to in TESLA:
        stored.split(ex_date, ratio_from, ratio_to)
    stored.dividend(date(2021, 1, 15), "0.10")

    assert await dividends.refresh(stored.ref) == RefreshResult(
        created=1, updated=0, removed=0, flagged=0
    )
    entry = stored.entry()
    assert (
        entry.shares_held,
        entry.gross_total,
        entry.received_total,
        entry.status,
        entry.source,
        entry.pay_date,
    ) == (D("100"), D("10.00"), D("10.00"), "estimated", "auto", None)
    assert (entry.portfolio_id, entry.instrument_id, entry.ex_date) == (
        stored.portfolio_id,
        stored.instrument_id,
        date(2021, 1, 15),
    )
    assert (entry.currency, entry.per_share, entry.received_currency, entry.tax_withheld) == (
        "USD",
        D("0.10"),
        "USD",
        D(0),
    )
    assert entry.created_at == NOW and entry.updated_at == NOW
    # Nothing a count of shares was worked out to is stored longer than it is.
    with stored.session_factory() as session:
        written = session.execute(
            select(DividendEntry.shares_held, DividendEntry.gross_total)
        ).one()
        assert [str(value) for value in written] == ["100", "10"]


async def test_no_entry_for_a_dividend_before_the_buy_or_after_the_last_sale(
    dividends: DividendService, stored: Stored
) -> None:
    stored.trade("buy", date(2024, 3, 1), 10)
    stored.trade("sell", date(2024, 9, 2), 10, 12)
    stored.dividend(date(2024, 2, 1), "0.10")
    # A buy on the ex-date is too late for it.
    stored.dividend(date(2024, 3, 1), "0.10")
    stored.dividend(date(2024, 6, 3), "0.10")
    # A sell on the ex-date does not lose it.
    stored.dividend(date(2024, 9, 2), "0.10")
    stored.dividend(date(2024, 12, 2), "0.10")

    assert (await dividends.refresh(stored.ref)).created == 2
    assert [entry.ex_date for entry in stored.entries()] == [date(2024, 6, 3), date(2024, 9, 2)]


async def test_each_portfolio_gets_its_own_entry_for_its_own_shares(
    dividends: DividendService, stored: Stored
) -> None:
    other = stored.another_portfolio()
    empty = stored.another_portfolio("Broker C")
    stored.trade("buy", date(2024, 3, 1), 10)
    stored.trade("buy", date(2024, 3, 1), 4, portfolio_id=other)
    stored.dividend(date(2024, 6, 3), "0.25")
    stored.dividend(date(2024, 9, 2), "0.25")

    # One portfolio alone, when it is named.
    assert (await dividends.refresh(stored.ref, other)).created == 2
    assert {entry.portfolio_id for entry in stored.entries()} == {other}
    assert (await dividends.refresh(stored.ref)).created == 2
    # By ex-date, then portfolio.
    assert [
        (e.ex_date.month, e.portfolio_id, e.shares_held, e.gross_total) for e in stored.entries()
    ] == [
        (6, stored.portfolio_id, D("10"), D("2.50")),
        (6, other, D("4"), D("1.00")),
        (9, stored.portfolio_id, D("10"), D("2.50")),
        (9, other, D("4"), D("1.00")),
    ]
    with stored.session_factory() as session:
        assert len(entries(session, other)) == 2 and entries(session, empty) == []
        assert len(entries(session, instrument_id=stored.instrument_id)) == 4
        assert entries(session, instrument_id=stored.instrument_id + 1) == []


async def test_a_dividend_in_another_currency_keeps_its_currency(
    dividends: DividendService, session_factory: sessionmaker[Session]
) -> None:
    # Listed in pounds, paying in dollars.
    stored = Stored(session_factory, currency="GBP")
    stored.trade("buy", date(2024, 3, 1), 10)
    stored.dividend(date(2024, 6, 3), "0.30", "USD")
    await dividends.refresh(stored.ref)
    entry = stored.entry()
    assert (entry.currency, entry.received_currency, entry.received_total) == (
        "USD",
        "USD",
        D("3.00"),
    )


async def test_a_refresh_twice_changes_nothing(dividends: DividendService, stored: Stored) -> None:
    stored.trade("buy", date(2024, 3, 1), 10)
    stored.dividend(date(2024, 6, 3), "0.10")
    assert (await dividends.refresh(stored.ref)).created == 1
    before = stored.entry()
    assert await dividends.refresh(stored.ref) == RefreshResult(
        created=0, updated=0, removed=0, flagged=0
    )
    after = stored.entry()
    assert (after.id, after.shares_held, after.received_total, after.updated_at) == (
        before.id,
        before.shares_held,
        before.received_total,
        before.updated_at,
    )


async def test_an_edited_trade_moves_the_estimate_and_not_a_confirmed_entry(
    dividends: DividendService, stored: Stored, clock: ManualClock
) -> None:
    bought = stored.trade("buy", date(2024, 3, 1), 20)
    stored.dividend(date(2024, 6, 3), "0.10")
    stored.dividend(date(2024, 9, 2), "0.50")
    await dividends.refresh(stored.ref)
    with stored.session_factory.begin() as session:
        second = entries(session)[1]
        confirm(session, second.id, received_total=D("8.50"), now=NOW)

    with stored.session_factory.begin() as session:
        portfolio = session.get_one(Portfolio, stored.portfolio_id)
        share = session.get_one(Instrument, stored.instrument_id)
        edit_trade(
            session,
            bought,
            money_data.new_trade(portfolio, share, "buy", date(2024, 3, 1), 30, 10),
            now=NOW,
            locale=LOCALE,
        )
    clock.advance(minutes=5)
    assert await dividends.refresh(stored.ref) == RefreshResult(
        created=0, updated=1, removed=0, flagged=0
    )
    assert [(e.shares_held, e.received_total, e.status) for e in stored.entries()] == [
        (D("30"), D("3.00"), "estimated"),
        (D("20"), D("8.50"), "confirmed"),
    ]
    first, confirmed = stored.entries()
    assert first.updated_at == clock.now() and first.created_at == NOW
    assert first.gross_total == D("3.00") and confirmed.gross_total == D("10.00")


async def test_a_restated_dividend_moves_the_estimate(
    dividends: DividendService, stored: Stored
) -> None:
    stored.trade("buy", date(2024, 3, 1), 10)
    stored.dividend(date(2024, 6, 3), "0.10")
    await dividends.refresh(stored.ref)
    with stored.session_factory.begin() as session:
        row = session.scalars(select(CorporateAction)).one()
        row.amount, row.currency = D("0.12"), "CAD"
    assert (await dividends.refresh(stored.ref)).updated == 1
    entry = stored.entry()
    assert (entry.per_share, entry.currency, entry.received_currency, entry.received_total) == (
        D("0.12"),
        "CAD",
        "CAD",
        D("1.20"),
    )


async def test_selling_before_the_ex_date_removes_the_estimate(
    dividends: DividendService, stored: Stored
) -> None:
    stored.trade("buy", date(2024, 3, 1), 10)
    stored.dividend(date(2024, 6, 3), "0.10")
    await dividends.refresh(stored.ref)
    stored.trade("sell", date(2024, 5, 1), 10, 12)
    assert await dividends.refresh(stored.ref, stored.portfolio_id) == RefreshResult(
        created=0, updated=0, removed=1, flagged=0
    )
    assert stored.entries() == []


async def test_an_estimate_goes_with_its_last_trade_and_with_its_dividend(
    dividends: DividendService, stored: Stored
) -> None:
    bought = stored.trade("buy", date(2024, 3, 1), 10)
    stored.dividend(date(2024, 6, 3), "0.10")
    stored.dividend(date(2024, 9, 2), "0.10")
    await dividends.refresh(stored.ref)
    # The second dividend is ignored: it is no longer one that applies.
    with stored.session_factory.begin() as session:
        session.scalars(
            select(CorporateAction).where(CorporateAction.ex_date == date(2024, 9, 2))
        ).one().status = "ignored"
    assert (await dividends.refresh(stored.ref)).removed == 1
    assert [entry.ex_date for entry in stored.entries()] == [date(2024, 6, 3)]

    # No trade is left, and no portfolio is named: the estimate still goes.
    with stored.session_factory.begin() as session:
        delete_trade(session, bought, locale=LOCALE)
    assert (await dividends.refresh(stored.ref)).removed == 1
    assert stored.entries() == []


async def test_an_ignored_entry_stays_ignored(dividends: DividendService, stored: Stored) -> None:
    stored.trade("buy", date(2024, 3, 1), 10)
    stored.dividend(date(2024, 6, 3), "0.10")
    await dividends.refresh(stored.ref)
    with stored.session_factory.begin() as session:
        ignored = ignore(session, stored.entry().id, now=NOW)
        assert ignored.status == "ignored"
    stored.trade("buy", date(2024, 4, 1), 5)
    assert await dividends.refresh(stored.ref) == RefreshResult(0, 0, 0, 0)
    entry = stored.entry()
    assert (entry.status, entry.shares_held, entry.received_total) == (
        "ignored",
        D("10"),
        D("1.00"),
    )
    assert (await dividends.received("USD")) == DividendTotal("USD", D(0), False, False, 0, ())

    # Not even when nothing was held any more, or the dividend is gone.
    stored.trade("sell", date(2024, 5, 1), 15, 12)
    with stored.session_factory.begin() as session:
        session.scalars(select(CorporateAction)).one().status = "ignored"
    assert await dividends.refresh(stored.ref) == RefreshResult(0, 0, 0, 0)
    assert stored.entry().status == "ignored"


async def test_a_restored_entry_is_an_estimate_again_and_follows_the_trades(
    dividends: DividendService, stored: Stored
) -> None:
    stored.trade("buy", date(2024, 3, 1), 10)
    stored.dividend(date(2024, 6, 3), "0.10")
    await dividends.refresh(stored.ref)
    entry_id = stored.entry().id
    with stored.session_factory.begin() as session:
        with pytest.raises(DividendError):
            restore(session, entry_id, now=NOW)
        confirm(session, entry_id, received_total=D("0.85"), now=NOW)
        ignore(session, entry_id, now=NOW)
        with pytest.raises(DividendError):
            ignore(session, entry_id, now=NOW)
        assert restore(session, entry_id, now=NOW).status == "estimated"
    assert (await dividends.refresh(stored.ref)).updated == 1
    assert stored.entry().received_total == D("1.00")


async def test_a_dividend_whose_ex_date_has_not_begun_has_no_entry_until_it_has(
    dividends: DividendService, stored: Stored, clock: ManualClock
) -> None:
    # The clock stands at noon, UTC, on 12 March 2026, and the share has no exchange.
    tomorrow = date(2026, 3, 13)
    stored.trade("buy", date(2026, 1, 5), 10)
    stored.dividend(tomorrow, "0.10")
    stored.dividend(date(2026, 3, 12), "0.20")
    # Today's has begun. Tomorrow's has not: the shares may yet be sold.
    assert await dividends.refresh(stored.ref) == RefreshResult(1, 0, 0, 0)
    assert [entry.ex_date for entry in stored.entries()] == [date(2026, 3, 12)]
    total = await dividends.received("USD")
    assert (total.amount, total.unconfirmed, total.left_out) == (D("2.00"), 1, ())
    # In another currency it is not left out for want of a rate either: it is not there.
    assert (await dividends.received("GBP")).left_out == ((stored.entry().id, "no_rate"),)

    clock.advance(days=0.5)
    assert await dividends.refresh(stored.ref) == RefreshResult(1, 0, 0, 0)
    assert [entry.ex_date for entry in stored.entries()] == [date(2026, 3, 12), tomorrow]
    assert (await dividends.received("USD")).amount == D("3.00")


async def test_an_estimate_for_an_ex_date_that_has_not_begun_is_removed(
    dividends: DividendService, stored: Stored
) -> None:
    stored.trade("buy", date(2026, 1, 5), 10)
    other = stored.another_portfolio()
    stored.trade("buy", date(2026, 1, 5), 10, portfolio_id=other)
    third = stored.another_portfolio("Broker C")
    stored.trade("buy", date(2026, 1, 5), 10, portfolio_id=third)
    tomorrow = date(2026, 3, 13)
    stored.dividend(tomorrow, "0.10")
    with stored.session_factory.begin() as session:
        for portfolio_id, status in (
            (stored.portfolio_id, "estimated"),
            (other, "confirmed"),
            (third, "ignored"),
        ):
            session.add(
                DividendEntry(
                    portfolio_id=portfolio_id,
                    instrument_id=stored.instrument_id,
                    ex_date=tomorrow,
                    currency="USD",
                    per_share=D("0.10"),
                    shares_held=D("10"),
                    gross_total=D("1"),
                    received_currency="USD",
                    received_total=D("1"),
                    source="auto",
                    status=status,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
    # What the user has said of one stands, whatever its date.
    assert await dividends.refresh(stored.ref) == RefreshResult(0, 0, 1, 0)
    assert [(entry.portfolio_id, entry.status) for entry in stored.entries()] == [
        (other, "confirmed"),
        (third, "ignored"),
    ]


async def test_an_ex_date_begins_when_it_begins_at_the_shares_exchange(
    dividends: DividendService, session_factory: sessionmaker[Session]
) -> None:
    # At noon UTC on 12 March it is one in the morning of the 13th in Auckland, and
    # eight in the morning of the 12th in New York.
    tomorrow = date(2026, 3, 13)
    auckland = Stored(session_factory, mic="XNZE")
    new_york = Stored(session_factory, mic="XNYS", name="Broker B", ticker="ZZZU")
    for stored in (auckland, new_york):
        stored.trade("buy", date(2026, 1, 5), 10)
        stored.dividend(tomorrow, "0.10")
    assert (await dividends.refresh(auckland.ref)).created == 1
    assert (await dividends.refresh(new_york.ref)).created == 0
    assert [entry.instrument_id for entry in auckland.entries()] == [auckland.instrument_id]


async def test_an_instrument_that_is_not_stored_is_refused(dividends: DividendService) -> None:
    with pytest.raises(ValueError):
        await dividends.refresh(InstrumentRef(0, "share", None, {MAIN: "ZZZT"}))


# --- the check of the unit ---------------------------------------------------------------


async def test_the_close_is_put_back_on_the_ex_dates_share_basis(
    dividends: DividendService, fake: Breakable, stored: Stored
) -> None:
    # Golden case C6: the stored close for 3 June 2019 is 13.00 in today's shares, after
    # five for one and three for one. As it traded it was 195, and 8.00 a share is 4.1%.
    # Read as it is stored, 8.00 would be 61.5% of it.
    stored.trade("buy", date(2016, 3, 1), 20, 200)
    for ex_date, ratio_from, ratio_to in TESLA:
        stored.split(ex_date, ratio_from, ratio_to)
    stored.dividend(date(2019, 6, 3), "8.00")
    closes(fake, (date(2019, 6, 3), "13.00"))
    assert (await dividends.refresh(stored.ref)).flagged == 0
    assert stored.entry().unit_check == "ok"


async def test_a_split_on_the_ex_date_itself_is_not_put_back(
    dividends: DividendService, fake: Breakable, stored: Stored
) -> None:
    # The last close is from before a ten for one that took effect on the ex-date. The
    # dividend is per share as shares were counted that day: after it. 2.00 on 3.90 is
    # over half, and on the 39.00 the old shares closed at it would have passed.
    stored.trade("buy", date(2026, 1, 5), 10)
    stored.split(EX, 1, 10)
    stored.dividend(EX, "2.00")
    closes(fake, (date(2026, 2, 27), "3.90"))
    await dividends.refresh(stored.ref)
    entry = stored.entry()
    assert (entry.shares_held, entry.unit_check) == (D("100"), "too_large")


async def test_a_dividend_stated_a_hundred_times_too_large_is_flagged_and_left_out(
    dividends: DividendService, fake: Breakable, session_factory: sessionmaker[Session]
) -> None:
    stored = Stored(session_factory, currency="GBP")
    stored.trade("buy", date(2026, 1, 5), 10)
    stored.dividend(EX, "2.00", "GBP")
    closes(fake, (EX, "2.50"))
    assert await dividends.refresh(stored.ref) == RefreshResult(
        created=1, updated=0, removed=0, flagged=1
    )
    entry = stored.entry()
    # It is made all the same, with what it would come to.
    assert (entry.unit_check, entry.status, entry.received_total) == (
        "too_large",
        "estimated",
        D("20.00"),
    )
    total = await dividends.received("GBP")
    assert total.amount == 0 and total.left_out == ((entry.id, "suspect"),)
    assert total.unconfirmed == 0
    # Still flagged, and counted as flagged, at the next refresh.
    assert await dividends.refresh(stored.ref) == RefreshResult(0, 0, 0, 1)


async def test_one_stated_too_small_is_flagged(
    dividends: DividendService, fake: Breakable, stored: Stored
) -> None:
    stored.trade("buy", date(2026, 1, 5), 10)
    stored.dividend(EX, "0.0002")
    closes(fake, (EX, "2.50"))
    assert (await dividends.refresh(stored.ref)).flagged == 1
    entry = stored.entry()
    assert entry.unit_check == "too_small"
    assert (await dividends.received("USD")).left_out == ((entry.id, "suspect"),)


async def test_the_check_is_made_once_for_a_dividend_and_not_for_each_portfolio(
    dividends: DividendService, fake: Breakable, stored: Stored
) -> None:
    other = stored.another_portfolio()
    stored.trade("buy", date(2026, 1, 5), 10)
    stored.trade("buy", date(2026, 1, 5), 4, portfolio_id=other)
    stored.dividend(EX, "2.00", "CAD")
    closes(fake, (EX, "2.50"))
    fake.set_historical_rate("CAD", "USD", EX, D("0.70"))
    assert (await dividends.refresh(stored.ref)).flagged == 2
    assert [entry.unit_check for entry in stored.entries()] == ["too_large", "too_large"]
    assert [name for name, _args in fake.calls] == ["get_history", "get_historical"]


async def test_a_dividend_in_another_currency_is_converted_before_it_is_checked(
    dividends: DividendService, fake: Breakable, session_factory: sessionmaker[Session]
) -> None:
    # Listed in pounds and closing at 2.50. 0.03 dollars at 0.80 is 0.024 pounds: under 1%.
    stored = Stored(session_factory, currency="GBP")
    stored.trade("buy", date(2026, 1, 5), 10)
    stored.dividend(EX, "0.03", "USD")
    # 200 yen would be eighty times the price if it were read as pounds; it is 1.00.
    stored.dividend(date(2026, 3, 3), "200", "JPY")
    # Nobody has a rate from Swiss francs to pounds.
    stored.dividend(date(2026, 3, 4), "0.03", "CHF")
    closes(fake, (EX, "2.50"), (date(2026, 3, 3), "2.50"), (date(2026, 3, 4), "2.50"))
    fake.set_historical_rate("USD", "GBP", EX, D("0.80"))
    fake.set_historical_rate("JPY", "GBP", date(2026, 3, 3), D("0.005"))

    assert await dividends.refresh(stored.ref) == RefreshResult(3, 0, 0, 0)
    in_dollars, in_yen, in_francs = stored.entries()
    assert (in_dollars.unit_check, in_yen.unit_check, in_francs.unit_check) == ("ok", "ok", None)
    asked = [args for name, args in fake.calls if name == "get_historical"]
    assert asked == [
        ("USD", "GBP", EX),
        ("JPY", "GBP", date(2026, 3, 3)),
        ("CHF", "GBP", date(2026, 3, 4)),
    ]
    # What could not be checked is counted.
    total = await dividends.received("CHF")
    assert total.amount == D("0.30") and total.unconfirmed == 1
    assert {reason for _id, reason in total.left_out} == {"no_rate"}


async def test_the_last_close_before_a_holiday_is_used(
    dividends: DividendService, fake: Breakable, stored: Stored
) -> None:
    stored.trade("buy", date(2026, 1, 5), 10)
    stored.dividend(EX, "2.00")
    later = date(2026, 3, 9)
    stored.dividend(later, "2.00")
    # No bar on the first ex-date. The one two days before it is its close. The later
    # one, which would let the amount pass, is the close of the later dividend alone.
    closes(fake, (date(2026, 2, 28), "2.50"), (later, "1000"))
    assert (await dividends.refresh(stored.ref)).flagged == 1
    assert [entry.unit_check for entry in stored.entries()] == ["too_large", "ok"]


async def test_a_close_too_long_before_the_ex_date_is_not_used(
    dividends: DividendService, fake: Breakable, stored: Stored
) -> None:
    stored.trade("buy", date(2026, 1, 5), 10)
    earlier = date(2026, 2, 20)
    stored.dividend(earlier, "2.00")
    stored.dividend(EX, "2.00")
    # Exactly as far before the first ex-date as a close is looked for, and a day
    # further than that before the second.
    closes(fake, (earlier - CLOSE_REACH, "2.50"), (EX - CLOSE_REACH - ONE_DAY, "2.50"))
    assert (await dividends.refresh(stored.ref)).flagged == 1
    assert [entry.unit_check for entry in stored.entries()] == ["too_large", None]


async def test_no_price_history_leaves_the_check_undone_and_the_entry_counted(
    dividends: DividendService, fake: Breakable, stored: Stored
) -> None:
    stored.trade("buy", date(2026, 1, 5), 10)
    stored.dividend(EX, "2.00")
    # The provider has no history for it at all.
    assert await dividends.refresh(stored.ref) == RefreshResult(1, 0, 0, 0)
    entry = stored.entry()
    assert entry.unit_check is None
    total = await dividends.received("USD")
    assert (total.amount, total.left_out, total.unconfirmed) == (D("20.00"), (), 1)


async def test_history_that_may_not_be_kept_leaves_the_check_undone(
    session_factory: sessionmaker[Session], settings: Settings, clock: ManualClock
) -> None:
    short = named(SHORT, clock)
    router, registry = wired(settings, clock, [short])
    history = HistoryService(router, session_factory, registry, settings, clock)
    service = DividendService(
        session_factory,
        CorporateActionsService(router, session_factory, history, clock),
        history,
        FxService(router, session_factory, settings, clock),
        clock,
    )
    with session_factory.begin() as session:
        portfolio = money_data.portfolio(session)
        share = money_data.instrument(session, provider=SHORT)
        money_data.trade(session, portfolio, share, "buy", date(2026, 1, 5), 10, 10)
        session.add(
            CorporateAction(
                instrument_id=share.id,
                type="dividend",
                ex_date=EX,
                amount=D("2.00"),
                currency="USD",
                source=SHORT,
                status="applied",
                detected_at=NOW,
            )
        )
        ref = instrument_refs(session, [share.id])[share.id]
    short.set_history(
        "ZZZT", series([bar(midnight(EX), "2.50")], adjusted_through=NOW.date(), source=SHORT)
    )
    assert await service.refresh(ref) == RefreshResult(1, 0, 0, 0)
    with session_factory() as session:
        assert entries(session)[0].unit_check is None


async def test_a_split_typed_by_hand_since_the_close_leaves_the_check_undone(
    dividends: DividendService, fake: Breakable, stored: Stored
) -> None:
    # The provider's bars know nothing of a split typed by hand, though it lies inside
    # what they are adjusted through: multiplying the close back by it would be out by
    # the ratio. So nothing is said, and the dividend is counted.
    stored.trade("buy", date(2026, 1, 5), 10)
    stored.dividend(EX, "2.00")
    stored.split(date(2026, 3, 5), 1, 10, source="manual")
    closes(fake, (EX, "2.50"))
    assert await dividends.refresh(stored.ref) == RefreshResult(1, 0, 0, 0)
    entry = stored.entry()
    assert entry.unit_check is None
    assert (await dividends.received("USD")).amount == D("20.00")


async def test_a_corrected_provider_split_leaves_the_unit_unchecked(
    dividends: DividendService, fake: Breakable, stored: Stored
) -> None:
    # The provider reported ten for one after the close and the user made it five for
    # one, or ignored it and restored it. The bars are adjusted by the provider's idea
    # of it, which is no longer the stored one: nothing says what basis the close is on.
    stored.trade("buy", date(2026, 1, 5), 10)
    stored.dividend(EX, "2.00")
    stored.split(date(2026, 3, 5), 1, 10)
    closes(fake, (EX, "2.50"))
    # As the provider reported it, the close is put back to 25.00, and 2.00 passes.
    await dividends.refresh(stored.ref)
    assert stored.entry().unit_check == "ok"

    with stored.session_factory.begin() as session:
        split = session.scalars(select(CorporateAction).filter_by(type="split")).one()
        split.ratio_to = 5
        split.status = "manual"
        assert split.source == MAIN
    await dividends.refresh(stored.ref)
    assert stored.entry().unit_check is None
    assert (await dividends.received("USD")).amount == D("20.00")


async def test_a_split_typed_by_hand_before_the_close_does_not_stop_the_check(
    dividends: DividendService, fake: Breakable, stored: Stored
) -> None:
    stored.trade("buy", date(2026, 1, 5), 10)
    stored.dividend(EX, "2.00")
    stored.split(date(2026, 2, 2), 1, 10, source="manual")
    closes(fake, (EX, "2.50"))
    assert (await dividends.refresh(stored.ref)).flagged == 1


async def test_a_rate_that_cannot_be_asked_for_keeps_what_the_check_said(
    dividends: DividendService, fake: Breakable, stored: Stored, clock: ManualClock
) -> None:
    # The ex-date was yesterday: its rate is not final, so it is asked for again.
    ex_date = date(2026, 3, 11)
    stored.trade("buy", date(2026, 1, 5), 10)
    stored.dividend(ex_date, "2.00", "CAD")
    closes(fake, (ex_date, "2.50"))
    fake.set_historical_rate("CAD", "USD", ex_date, D("0.70"))
    assert (await dividends.refresh(stored.ref)).flagged == 1

    clock.advance(minutes=30)
    fake.fail_all(ProviderUnavailable("down"))
    # Nothing new is known: an amount that was flagged is not let through for that.
    assert await dividends.refresh(stored.ref) == RefreshResult(0, 0, 0, 1)
    assert stored.entry().unit_check == "too_large"

    # A new amount is another matter: what was said of the old one says nothing of it.
    with stored.session_factory.begin() as session:
        session.scalars(select(CorporateAction)).one().amount = D("0.02")
    assert await dividends.refresh(stored.ref) == RefreshResult(0, 1, 0, 0)
    assert stored.entry().unit_check is None


async def test_confirming_a_flagged_entry_makes_it_count(
    dividends: DividendService, fake: Breakable, stored: Stored
) -> None:
    stored.trade("buy", date(2026, 1, 5), 10)
    stored.dividend(EX, "2.00")
    closes(fake, (EX, "2.50"))
    await dividends.refresh(stored.ref)
    entry_id = stored.entry().id
    with stored.session_factory.begin() as session:
        # As it stands: the user has looked.
        confirm(session, entry_id, received_total=D("20.00"), now=NOW)
    total = await dividends.received("USD")
    assert (total.amount, total.left_out, total.unconfirmed) == (D("20.00"), (), 0)
    # A refresh leaves it be, and no longer counts it as flagged.
    assert await dividends.refresh(stored.ref) == RefreshResult(0, 0, 0, 0)
    assert stored.entry().status == "confirmed"


# --- what was received -------------------------------------------------------------------


def a_confirmed_dividend(stored: Stored, pay_date: date | None = date(2024, 6, 10)) -> int:
    with stored.session_factory.begin() as session:
        return add_manual(
            session,
            portfolio_id=stored.portfolio_id,
            instrument_id=stored.instrument_id,
            ex_date=date(2024, 5, 20),
            currency="GBP",
            per_share=D("1.29"),
            shares_held=D("20"),
            received_total=D("21.93"),
            tax_withheld=D("3.87"),
            pay_date=pay_date,
            now=NOW,
        ).id


async def test_received_in_the_currency_received_is_exact_and_in_another_is_estimated(
    dividends: DividendService, fake: Breakable, stored: Stored
) -> None:
    # Golden case C3: 21.93 pounds received, paid on 10 June 2024, when a pound was 1.30 dollars.
    a_confirmed_dividend(stored)
    fake.set_historical_rate("GBP", "USD", date(2024, 6, 10), D("1.30"))
    assert await dividends.received("GBP") == DividendTotal(
        display="GBP",
        amount=D("21.93"),
        estimated=False,
        provisional=False,
        unconfirmed=0,
        left_out=(),
    )
    assert fake.calls == []
    in_dollars = await dividends.received("USD")
    assert (in_dollars.amount, in_dollars.estimated, in_dollars.provisional) == (
        D("28.509"),
        True,
        False,
    )
    assert [args for name, args in fake.calls if name == "get_historical"] == [
        ("GBP", "USD", date(2024, 6, 10))
    ]


async def test_without_a_pay_date_the_ex_dates_rate_is_used(
    dividends: DividendService, fake: Breakable, stored: Stored
) -> None:
    a_confirmed_dividend(stored, pay_date=None)
    fake.set_historical_rate("GBP", "USD", date(2024, 5, 20), D("1.20"))
    fake.set_historical_rate("GBP", "USD", date(2024, 6, 10), D("1.30"))
    assert (await dividends.received("USD")).amount == D("26.316")


async def test_a_rate_that_is_not_final_makes_the_total_provisional(
    dividends: DividendService, fake: Breakable, stored: Stored, clock: ManualClock
) -> None:
    today = clock.now().date()
    with stored.session_factory.begin() as session:
        add_manual(
            session,
            portfolio_id=stored.portfolio_id,
            instrument_id=stored.instrument_id,
            ex_date=today,
            currency="GBP",
            per_share=D("1"),
            shares_held=D("10"),
            received_total=D("10"),
            now=NOW,
        )
    fake.set_historical_rate("GBP", "USD", today, D("1.25"))
    total = await dividends.received("USD")
    assert (total.amount, total.estimated, total.provisional) == (D("12.5"), True, True)


async def test_a_dividend_with_no_rate_is_left_out_and_named(
    dividends: DividendService, fake: Breakable, stored: Stored
) -> None:
    entry_id = a_confirmed_dividend(stored)
    with stored.session_factory.begin() as session:
        in_dollars = add_manual(
            session,
            portfolio_id=stored.portfolio_id,
            instrument_id=stored.instrument_id,
            ex_date=date(2024, 8, 19),
            currency="USD",
            per_share=D("0.5"),
            shares_held=D("20"),
            received_total=D("10"),
            now=NOW,
        ).id
    # Nobody has a rate from pounds to dollars for that day.
    total = await dividends.received("USD")
    assert (total.amount, total.estimated) == (D("10"), False)
    assert total.left_out == ((entry_id, "no_rate"),)

    # And when nobody can be asked, that is said instead.
    fake.fail_all(ProviderUnavailable("down"))
    assert (await dividends.received("USD")).left_out == ((entry_id, "rate_later"),)
    fake.fail_all(None)
    assert (await dividends.received("EUR")).left_out == (
        (entry_id, "no_rate"),
        (in_dollars, "no_rate"),
    )
    with pytest.raises(ValueError):
        await dividends.received("GBp")


async def test_received_can_be_for_one_portfolio_or_one_instrument(
    dividends: DividendService, stored: Stored
) -> None:
    other = stored.another_portfolio()
    stored.trade("buy", date(2024, 3, 1), 10)
    stored.trade("buy", date(2024, 3, 1), 4, portfolio_id=other)
    stored.dividend(date(2024, 6, 3), "0.25")
    await dividends.refresh(stored.ref)
    assert (await dividends.received("USD")).amount == D("3.50")
    assert (await dividends.received("USD", other)).amount == D("1.00")
    assert (await dividends.received("USD", instrument_id=stored.instrument_id)).unconfirmed == 2
    assert (await dividends.received("USD", instrument_id=stored.instrument_id + 1)).amount == 0
    each = await dividends.breakdown("USD")
    assert {pair: amount.value for pair, amount in each.by_holding.items()} == {
        (stored.portfolio_id, stored.instrument_id): D("2.50"),
        (other, stored.instrument_id): D("1.00"),
    }
    assert each.total == await dividends.received("USD")


# --- what the user says ------------------------------------------------------------------


def refused(session: Session, entry_id: int, **given: object) -> str:
    with pytest.raises(DividendError) as error:
        confirm(session, entry_id, now=NOW, **given)  # type: ignore[arg-type]
    assert error.value.message == str(error.value) and error.value.message
    return error.value.field


async def test_confirm_sets_what_was_received_and_keeps_the_rest(
    dividends: DividendService, stored: Stored, clock: ManualClock
) -> None:
    stored.trade("buy", date(2024, 3, 1), 10)
    stored.dividend(date(2024, 6, 3), "0.10")
    await dividends.refresh(stored.ref)
    entry_id = stored.entry().id
    later = clock.now().replace(hour=13)
    with stored.session_factory.begin() as session:
        confirmed = confirm(
            session,
            entry_id,
            received_total=D("0.68"),
            received_currency="GBP",
            tax_withheld=D("0.15"),
            pay_date=date(2024, 6, 17),
            now=later,
        )
        assert confirmed.status == "confirmed"
    entry = stored.entry()
    assert (
        entry.received_total,
        entry.received_currency,
        entry.tax_withheld,
        entry.pay_date,
        entry.updated_at,
    ) == (D("0.68"), "GBP", D("0.15"), date(2024, 6, 17), later)
    # What it was worked out from stays.
    assert (
        entry.currency,
        entry.per_share,
        entry.shares_held,
        entry.gross_total,
        entry.source,
    ) == (
        "USD",
        D("0.10"),
        D("10"),
        D("1.00"),
        "auto",
    )
    with stored.session_factory.begin() as session:
        confirm(session, entry_id, received_total=D("0.70"), now=later)
    entry = stored.entry()
    assert (entry.received_total, entry.received_currency, entry.tax_withheld, entry.pay_date) == (
        D("0.70"),
        "GBP",
        D("0.15"),
        date(2024, 6, 17),
    )


def test_confirm_refuses_what_cannot_be_right(session_factory: sessionmaker[Session]) -> None:
    stored = Stored(session_factory)
    entry_id = a_confirmed_dividend(stored)
    with session_factory.begin() as session:
        assert refused(session, entry_id, received_total=D("-0.01")) == "received_total"
        assert refused(session, entry_id, received_total=D("1." + "1" * 19)) == "received_total"
        assert refused(session, entry_id, received_total=D("NaN")) == "received_total"
        assert refused(session, entry_id, received_total=D("1E+18")) == "received_total"
        # Pence are not a currency money is received in here.
        assert (
            refused(session, entry_id, received_total=D("5"), received_currency="GBX")
            == "received_currency"
        )
        assert (
            refused(session, entry_id, received_total=D("5"), received_currency="gbp")
            == "received_currency"
        )
        assert refused(session, entry_id, received_total=D("5"), tax_withheld=D("-1")) == (
            "tax_withheld"
        )
        # The ex-date is 20 May 2024.
        assert (
            refused(session, entry_id, received_total=D("5"), pay_date=date(2024, 5, 19))
            == "pay_date"
        )
        assert refused(session, entry_id + 1, received_total=D("5")) == "id"
        # Nothing was changed by any of them. Nothing at all was received is not refused.
        unchanged = entries(session)[0]
        assert (unchanged.received_total, unchanged.pay_date) == (D("21.93"), date(2024, 6, 10))
        confirm(session, entry_id, received_total=D("0"), pay_date=date(2024, 5, 20), now=NOW)


def test_a_manual_entry_is_confirmed_from_the_start_and_only_it_can_be_deleted(
    session_factory: sessionmaker[Session],
) -> None:
    stored = Stored(session_factory)
    entry_id = a_confirmed_dividend(stored)
    entry = stored.entry()
    assert (entry.source, entry.status, entry.unit_check) == ("manual", "confirmed", None)
    assert (entry.gross_total, entry.received_currency, entry.tax_withheld, entry.pay_date) == (
        D("25.80"),
        "GBP",
        D("3.87"),
        date(2024, 6, 10),
    )

    def add(session: Session, **changed: object) -> str:
        given: dict[str, object] = {
            "portfolio_id": stored.portfolio_id,
            "instrument_id": stored.instrument_id,
            "ex_date": date(2024, 8, 19),
            "currency": "GBP",
            "per_share": D("1"),
            "shares_held": D("20"),
            "received_total": D("20"),
        }
        with pytest.raises(DividendError) as error:
            add_manual(session, now=NOW, **{**given, **changed})  # type: ignore[arg-type]
        return error.value.field

    with session_factory.begin() as session:
        # One is there for that day already: that one is corrected.
        assert add(session, ex_date=date(2024, 5, 20)) == "ex_date"
        assert add(session, ex_date=date(2026, 3, 14)) == "ex_date"
        assert add(session, portfolio_id=99) == "portfolio_id"
        assert add(session, instrument_id=99) == "instrument_id"
        index = money_data.instrument(session, kind="index", ticker="ZZZI")
        assert add(session, instrument_id=index.id) == "instrument_id"
        assert add(session, currency="GBX") == "currency"
        assert add(session, received_currency="GBX") == "received_currency"
        assert add(session, per_share=D("-1")) == "per_share"
        assert add(session, shares_held=D("0")) == "shares_held"
        assert add(session, received_total=D("-1")) == "received_total"
        assert add(session, tax_withheld=D("-1")) == "tax_withheld"
        assert add(session, pay_date=date(2024, 8, 18)) == "pay_date"
        assert len(entries(session)) == 1

        # Ignored and brought back, it is what the user said it was.
        ignore(session, entry_id, now=NOW)
        assert restore(session, entry_id, now=NOW).status == "confirmed"

    stored.trade("buy", date(2024, 3, 1), 10)
    stored.dividend(date(2024, 9, 2), "0.10", "GBP")
    with session_factory.begin() as session:
        session.add(
            DividendEntry(
                portfolio_id=stored.portfolio_id,
                instrument_id=stored.instrument_id,
                ex_date=date(2024, 9, 2),
                currency="GBP",
                per_share=D("0.10"),
                shares_held=D("10"),
                gross_total=D("1"),
                received_currency="GBP",
                received_total=D("1"),
                source="auto",
                status="estimated",
                created_at=NOW,
                updated_at=NOW,
            )
        )
    with session_factory.begin() as session:
        manual, auto = entries(session)
        with pytest.raises(DividendError) as error:
            delete_manual(session, auto.id)
        assert error.value.field == "id"
        delete_manual(session, manual.id)
        with pytest.raises(DividendError):
            delete_manual(session, manual.id)
        assert [entry.id for entry in entries(session)] == [auto.id]


async def test_a_refresh_never_touches_a_manual_entry(
    dividends: DividendService, stored: Stored
) -> None:
    # The provider's dividend for the day of one typed by hand makes no second entry.
    entry_id = a_confirmed_dividend(stored)
    stored.trade("buy", date(2024, 3, 1), 10)
    stored.dividend(date(2024, 5, 20), "0.10", "GBP")
    assert await dividends.refresh(stored.ref) == RefreshResult(0, 0, 0, 0)
    entry = stored.entry()
    assert (entry.id, entry.source, entry.shares_held, entry.received_total) == (
        entry_id,
        "manual",
        D("20"),
        D("21.93"),
    )
