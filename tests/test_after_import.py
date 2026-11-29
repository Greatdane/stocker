"""What follows trades brought in at once: done once a stock, and failing nothing.

Every symbol, price and rate is made up.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import money_data
import pytest
from money_data import LOCALE, NOW, new_trade
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker import after_trade
from stocker.after_trade import RATES_AT_ONCE, Followed, after_import
from stocker.config import Settings
from stocker.datalayer import DataLayer, build_data_layer
from stocker.db.models import Alert, FxRateRow, Instrument, Portfolio
from stocker.domain.errors import ProviderUnavailable
from stocker.domain.lots import CostMethod
from stocker.services import alerts, user_settings
from stocker.services.alerts import NewAlert
from stocker.services.trades import NewTrade, add_trades, trades_of

D = Decimal
JAN = date(2026, 1, 5)
FEB = date(2026, 2, 2)
MAR = date(2026, 3, 2)


class FixedClock:
    def now(self) -> datetime:
        return NOW


@pytest.fixture
async def data(
    settings: Settings, session_factory: sessionmaker[Session]
) -> AsyncIterator[DataLayer]:
    layer = build_data_layer(settings, FixedClock(), session_factory)
    yield layer
    await layer.aclose()


def share(data: DataLayer, ticker: str, currency: str) -> Instrument:
    assert data.fake is not None
    data.fake.set_quote(ticker, D("65"), currency)
    with data.session_factory.begin() as session:
        stored = money_data.instrument(session, currency=currency, ticker=ticker, provider="fake")
        session.expunge(stored)
        return stored


def broker(data: DataLayer, name: str = "Broker A", method: CostMethod = "fifo") -> Portfolio:
    with data.session_factory.begin() as session:
        stored = money_data.portfolio(session, name, method)
        session.expunge(stored)
        return stored


def h12(p: Portfolio, zzze: Instrument) -> list[NewTrade]:
    return [
        new_trade(p, zzze, "buy", JAN, 20, 50),
        new_trade(p, zzze, "buy", FEB, 20, 70),
        new_trade(p, zzze, "sell", MAR, 10, 80),
    ]


def bring_in(data: DataLayer, news: Sequence[NewTrade]) -> None:
    with data.session_factory.begin() as session:
        add_trades(session, news, now=NOW, locale=LOCALE)


def show_in(data: DataLayer, currency: str) -> None:
    with data.session_factory.begin() as session:
        user_settings.set_display_currency(session, currency)


def every_column(data: DataLayer) -> list[dict[str, Any]]:
    with data.session_factory() as session:
        return [
            {column.name: getattr(alert, column.name) for column in Alert.__table__.columns}
            for alert in session.scalars(select(Alert).order_by(Alert.id))
        ]


class Counted:
    """Counts what ``after_import`` asks of the services, by the stock it asks it for."""

    def __init__(self, data: DataLayer, monkeypatch: pytest.MonkeyPatch) -> None:
        self.dividends: list[int] = []
        self.targets: list[int | None] = []
        dividends, targets = data.dividends.refresh, data.follow_targets.refresh

        async def dividends_refresh(ref: Any, portfolio_id: int | None = None) -> Any:
            assert portfolio_id is None
            self.dividends.append(ref.instrument_id)
            return await dividends(ref, portfolio_id)

        async def targets_refresh(instrument_id: int | None = None) -> int:
            self.targets.append(instrument_id)
            return await targets(instrument_id)

        monkeypatch.setattr(data.dividends, "refresh", dividends_refresh)
        monkeypatch.setattr(data.follow_targets, "refresh", targets_refresh)


async def test_what_follows_is_once_a_stock(
    data: DataLayer, monkeypatch: pytest.MonkeyPatch
) -> None:
    # H16. Shown in US dollars: ZZZE's three days ask for a rate each, ZZZU's for none.
    assert data.fake is not None
    zzze, zzzu, p = share(data, "ZZZE", "EUR"), share(data, "ZZZU", "USD"), broker(data)
    for day in (JAN, FEB, MAR):
        data.fake.set_historical_rate("EUR", "USD", day, D("1.1"))
    counted = Counted(data, monkeypatch)

    bring_in(data, h12(p, zzze))
    assert await after_import(data, [zzze.id, zzze.id, zzze.id]) == Followed(
        dividends=1, targets=1, rates=3
    )
    assert (counted.dividends, counted.targets) == ([zzze.id], [zzze.id])

    bring_in(
        data,
        [
            new_trade(p, zzze, "buy", FEB, 1, 70),
            new_trade(p, zzzu, "buy", JAN, 5, 10),
            new_trade(p, zzze, "sell", MAR, 1, 80),
            new_trade(p, zzzu, "buy", FEB, 5, 10),
            new_trade(p, zzzu, "sell", MAR, 5, 10),
        ],
    )
    assert await after_import(data, {zzze.id, zzzu.id}) == Followed(dividends=2, targets=2, rates=3)
    assert counted.dividends == [zzze.id, *sorted([zzze.id, zzzu.id])]
    assert counted.targets == counted.dividends
    # No split is fetched here: whoever judged the trades fetched them first.
    assert "get_splits" not in [method for method, _ in data.fake.calls]


async def test_nothing_brought_in_is_followed_by_nothing(data: DataLayer) -> None:
    assert data.fake is not None
    assert await after_import(data, []) == Followed(dividends=0, targets=0, rates=0)
    assert data.fake.calls == []


@pytest.mark.parametrize(("method", "target"), [("fifo", "76"), ("average", "72")])
async def test_a_followed_alert_moves_to_the_cost_brought_in_and_is_not_armed_by_it(
    data: DataLayer, method: CostMethod, target: str
) -> None:
    # H13. FIFO: 1,900 / 30 x 1.20 = 76. Average: 60 x 1.20 = 72.
    zzze, p = share(data, "ZZZE", "EUR"), broker(data, method=method)
    with data.session_factory.begin() as session:
        alert_id = alerts.create_alert(
            session,
            NewAlert(
                instrument_id=zzze.id,
                kind="pct_cost",
                direction="rises_to",
                threshold=D("1"),
                follow_pct=D("20"),
                after_fire="keep",
            ),
            NOW,
        ).id
    # Nothing is held: it waits for a cost. And it has fired, and waits for the price
    # to move back.
    assert await data.follow_targets.refresh(zzze.id) == 1
    with data.session_factory.begin() as session:
        session.get_one(Alert, alert_id).armed = False
    (before,) = every_column(data)
    assert (before["target_known"], before["armed"], before["status"]) == (False, False, "active")

    bring_in(data, h12(p, zzze))
    # Storing the trades wrote no alert.
    assert every_column(data) == [before]

    followed = await after_import(data, [zzze.id], rates=False)
    assert followed == Followed(dividends=1, targets=1, rates=0)
    (after,) = every_column(data)
    assert (after["threshold"], after["target_known"]) == (D(target), True)
    # Nothing but the target it follows has changed: it is not armed by an import.
    changed = {name for name in after if after[name] != before[name]}
    assert changed <= {"threshold", "original_threshold", "target_known", "target_typed_at"}
    assert (after["armed"], after["status"]) == (False, "active")


async def test_rates_are_asked_for_once_a_day_and_never_more_than_four_together(
    data: DataLayer, monkeypatch: pytest.MonkeyPatch
) -> None:
    # H17: US dollars to pounds on 5 January and on 2 February, each once.
    assert data.fake is not None
    zzzu, p = share(data, "ZZZU", "USD"), broker(data)
    data.fake.set_historical_rate("USD", "GBP", JAN, D("0.8"))
    data.fake.set_historical_rate("USD", "GBP", FEB, D("0.79"))
    bring_in(
        data,
        [
            new_trade(p, zzzu, "buy", JAN, 5, 10),
            new_trade(p, zzzu, "buy", JAN, 5, 11),
            new_trade(p, zzzu, "buy", FEB, 5, 12),
        ],
    )

    # Shown in US dollars, nothing is asked for.
    assert (await after_import(data, [zzzu.id])).rates == 0
    assert data.fake.calls == []

    show_in(data, "GBP")
    assert (await after_import(data, [zzzu.id])).rates == 2
    asked = [args for method, args in data.fake.calls if method == "get_historical"]
    assert sorted(asked, key=str) == [("USD", "GBP", JAN), ("USD", "GBP", FEB)]
    with data.session_factory() as session:
        assert len(session.scalars(select(FxRateRow)).all()) == 2
    # They are stored: asked for again, no source is.
    assert (await after_import(data, [zzzu.id])).rates == 2
    assert len([1 for method, _ in data.fake.calls if method == "get_historical"]) == 2

    # Nine more days, in euros and in dollars: never more than four under way together.
    zzze = share(data, "ZZZE", "EUR")
    days = [date(2026, 1, 12 + n) for n in range(9)]
    bring_in(data, [new_trade(p, zzze, "buy", day, 1, 10) for day in days])
    bring_in(data, [new_trade(p, zzzu, "buy", day, 1, 10) for day in days[:3]])
    under_way = most = 0
    seen: list[tuple[str, str, date]] = []

    async def historical(base: str, quote: str, on: date) -> None:
        nonlocal under_way, most
        under_way += 1
        most = max(most, under_way)
        seen.append((base, quote, on))
        await asyncio.sleep(0.01)
        under_way -= 1

    monkeypatch.setattr(data.fx, "historical", historical)
    assert (await after_import(data, [zzze.id, zzzu.id])).rates == 9 + 2 + 3
    assert most == RATES_AT_ONCE == 4
    assert len(seen) == len(set(seen)) == 14

    seen.clear()
    assert (await after_import(data, [zzze.id, zzzu.id], rates=False)).rates == 0
    assert seen == []


async def test_a_failed_refresh_fails_nothing_that_was_saved(
    data: DataLayer, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # R-T5b.
    assert data.fake is not None
    zzze, zzzu, p = share(data, "ZZZE", "EUR"), share(data, "ZZZU", "USD"), broker(data)
    bring_in(data, [*h12(p, zzze), new_trade(p, zzzu, "buy", JAN, 5, 10)])
    data.fake.set_historical_rate("EUR", "USD", JAN, D("1.1"))
    refreshed = data.dividends.refresh

    async def dividends(ref: Any, portfolio_id: int | None = None) -> Any:
        if ref.instrument_id == zzze.id:
            raise RuntimeError("made-up words of a row that must not be logged")
        return await refreshed(ref, portfolio_id)

    async def targets(instrument_id: int | None = None) -> int:
        raise ProviderUnavailable("made-up words")

    monkeypatch.setattr(data.dividends, "refresh", dividends)
    monkeypatch.setattr(data.follow_targets, "refresh", targets)

    with caplog.at_level(logging.WARNING, logger="stocker.after_trade"):
        # The rates of 2 February and 2 March are not to be had.
        followed = await after_import(data, [zzze.id, zzzu.id])
    assert followed == Followed(dividends=1, targets=0, rates=1)
    said = sorted(record.getMessage() for record in caplog.records)
    assert said == [
        "An exchange rate an import needs could not be fetched (SymbolNotSupported)",
        "An exchange rate an import needs could not be fetched (SymbolNotSupported)",
        "The dividends of an instrument could not be brought into line after an import "
        "(RuntimeError)",
        "The targets of the alerts that follow a cost could not be worked out again "
        "(ProviderUnavailable)",
        "The targets of the alerts that follow a cost could not be worked out again "
        "(ProviderUnavailable)",
    ]
    assert "made-up words" not in caplog.text
    with data.session_factory() as session:
        assert len(trades_of(session)) == 4

    # A stock that is not stored, and a database that cannot be read: still nothing raised.
    assert await after_import(data, [zzzu.id + 100], rates=False) == Followed(
        dividends=1, targets=0, rates=0
    )

    def unreadable(*_: Any) -> None:
        raise OSError("made-up words")

    monkeypatch.setattr(after_trade, "_rates_needed", unreadable)
    assert (await after_import(data, [zzze.id])).rates == 0
    assert "made-up words" not in caplog.text


async def test_what_follows_can_be_begun_and_not_waited_for(data: DataLayer) -> None:
    # Ruling 146c: the way a page begins it.
    assert data.fake is not None
    zzzu, p = share(data, "ZZZU", "USD"), broker(data)
    data.fake.set_historical_rate("USD", "GBP", JAN, D("0.8"))
    show_in(data, "GBP")
    bring_in(data, [new_trade(p, zzzu, "buy", JAN, 5, 10)])

    data.in_background(after_import(data, [zzzu.id]))
    assert data.fake.calls == []
    await data.aclose()
    assert ("get_historical", ("USD", "GBP", JAN)) in data.fake.calls
