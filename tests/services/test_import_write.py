"""A JSON export brought into a stocker with nothing in it: whole or not at all.

Every symbol, price, split, address and key is made up. The file is written by
``export_data`` from one stocker and brought into another, in a data folder of its own.
"""

import copy
import dataclasses
import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from money_data import instrument, portfolio, stored_split, trade
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from stored_data import MAIN, SECOND, ManualClock, named, spec
from test_export import (
    FIRED,
    MADE,
    SOURCE_VALUE,
    THIRDS,
    TINY,
    WEBHOOK,
    _estimate,
    _h12,
    _one_of_everything,
    _place,
    _zzze,
)

from stocker import after_trade
from stocker.config import Settings
from stocker.datalayer import DataLayer, build_data_layer
from stocker.db.models import (
    Alert,
    Base,
    CorporateAction,
    DashboardPin,
    DividendEntry,
    Instrument,
    InstrumentSymbol,
    NotificationLog,
    Notifier,
    Portfolio,
    ProviderSetting,
    Setting,
    Transaction,
    Watchlist,
)
from stocker.db.session import LOCAL_USER_ID, make_engine, make_session_factory, run_migrations
from stocker.domain.exchanges import load_exchange_table
from stocker.providers.registry import Registry
from stocker.secrets import unseal
from stocker.services import (
    access,
    alerts,
    dividends,
    pins,
    provider_config,
    user_settings,
    watchlists,
)
from stocker.services.alerts import NewAlert
from stocker.services.export import export_data
from stocker.services.import_plan import ImportRefused, plan_from_file
from stocker.services.import_write import Imported, import_data, refusal_said, said_of
from stocker.services.portfolios import create_portfolio

# H19's clock, and H12's: Wednesday 4 March 2026, 14:40 UTC.
NOW = datetime(2026, 3, 4, 14, 40, tzinfo=UTC)
LATER = NOW + timedelta(days=1)
LOCALE = "en_GB"
EXCHANGES = load_exchange_table()
Change = Callable[[dict[str, Any]], None]


def _registry() -> Registry:
    """The two made-up sources the stocker a file is written from has. The first takes a key."""
    clock = ManualClock()
    return Registry(
        [
            dataclasses.replace(spec(named(MAIN, clock)), requires_api_key=True),
            spec(named(SECOND, clock)),
        ]
    )


REGISTRY = _registry()


@pytest.fixture
def other_factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    """Another stocker, in a data folder of its own, with nothing in it."""
    engine = make_engine(
        Settings(data_dir=tmp_path / "other", provider="fake", scheduler_enabled=False)
    )
    run_migrations(engine)
    yield make_session_factory(engine)
    engine.dispose()


@pytest.fixture
def other(other_factory: sessionmaker[Session]) -> Iterator[Session]:
    with other_factory() as session:
        yield session


def _as_file(data: dict[str, Any]) -> bytes:
    """The bytes of the file, as ``POST /settings/export`` writes them."""
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()


def _out(session: Session, settings: Settings, *, with_secrets: bool = True) -> dict[str, Any]:
    """What a stocker exports, as a file holds it."""
    data = export_data(session, settings, with_secrets=with_secrets, now=NOW)
    read: dict[str, Any] = json.loads(_as_file(data))
    return read


def _in(
    session: Session,
    settings: Settings,
    data: dict[str, Any],
    *,
    registry: Registry = REGISTRY,
    now: datetime = LATER,
) -> Imported:
    """Bring the file in and commit, as the route does. A refusal commits nothing."""
    imported = import_data(
        session,
        settings,
        plan_from_file(_as_file(data)),
        registry=registry,
        exchanges=EXCHANGES,
        now=now,
        locale=LOCALE,
    )
    session.commit()
    return imported


def _refused(session: Session, settings: Settings, data: dict[str, Any]) -> ImportRefused:
    with pytest.raises(ImportRefused) as refused:
        _in(session, settings, data)
    # What a caller that went on regardless would commit: nothing.
    session.commit()
    return refused.value


def _rows(session: Session) -> dict[str, int]:
    """How many rows each table holds."""
    return {
        table.name: session.execute(select(func.count()).select_from(table)).scalar_one()
        for table in Base.metadata.sorted_tables
    }


def _bare(session: Session, settings: Settings) -> dict[str, Any]:
    """A file with nothing in it but the settings of a new stocker."""
    return _out(session, settings, with_secrets=False)


def _stock(ref: int = 1, ticker: str = "ZZZE", **more: Any) -> dict[str, Any]:
    return {
        "ref": ref,
        "canonical_id": f"XETR:{ticker}",
        "kind": "share",
        "mic": "XETR",
        "ticker": ticker,
        "name": "Made-up plc",
        "quote_currency": "EUR",
        "quote_unit_scale": 1,
        "base_asset": None,
        "symbols": {MAIN: {"symbol": ticker, "exchange_code": None}},
        **more,
    }


def _a_trade(side: str, day: str, quantity: str, price: str, **more: Any) -> dict[str, Any]:
    return {
        "instrument": 1,
        "side": side,
        "trade_date": day,
        "quantity": quantity,
        "price": price,
        "fees": "0",
        "fee_currency": "EUR",
        "paid_currency": "EUR",
        "paid_total": None,
        "fx_rate": None,
        "note": "",
        **more,
    }


def _a_portfolio(
    name: str = "ISA", method: str = "fifo", *trades: dict[str, Any]
) -> dict[str, Any]:
    return {
        "name": name,
        "cost_method": method,
        "note": "",
        "sort_order": 0,
        "trades": list(trades),
        "dividends": [],
    }


def _a_split(day: str, ratio_from: int, ratio_to: int, status: str = "applied") -> dict[str, Any]:
    return {
        "instrument": 1,
        "ex_date": day,
        "ratio_from": ratio_from,
        "ratio_to": ratio_to,
        "source": MAIN,
        "status": status,
    }


def _an_alert(threshold: str = "76", **more: Any) -> dict[str, Any]:
    return {
        "instrument": 1,
        "kind": "price",
        "direction": "rises_to",
        "threshold": threshold,
        "original_threshold": threshold,
        "target_typed_at": "2026-02-02T10:00:00+00:00",
        "follow_pct": None,
        "portfolio": None,
        "after_fire": "spend",
        "rearm_margin_pct": "2",
        "cooldown_minutes": 60,
        "note": "",
        "status": "active",
        "armed": True,
        "last_fired_at": None,
        **more,
    }


H12_TRADES = (
    _a_trade("buy", "2026-01-05", "20", "50"),
    _a_trade("buy", "2026-02-02", "20", "70"),
    _a_trade("sell", "2026-03-02", "10", "80"),
)


def _h12_file(session: Session, settings: Settings, method: str = "fifo") -> dict[str, Any]:
    data = _bare(session, settings)
    data["instruments"] = [_stock()]
    data["portfolios"] = [_a_portfolio("ISA", method, *copy.deepcopy(H12_TRADES))]
    return data


# --- H22: out, in, and out again ---------------------------------------------------------


def _more_of_everything(session: Session, settings: Settings) -> None:
    """One of everything, and then the things that are easiest to bring back wrong."""
    _one_of_everything(session, settings)
    zzze = session.scalars(select(Instrument)).one()
    isa = session.scalars(select(Portfolio)).one()
    # H22: a quantity and a price whose digits a float would lose.
    trade(session, isa, zzze, "buy", date(2026, 2, 3), TINY, THIRDS, note="  a sliver ")
    # A day's sell stored before its buy.
    coin = instrument(session, "crypto", "USD", "ZZZC", provider=SECOND)
    spare = create_portfolio(session, "Spare", "average", "for later", now=MADE)
    spare.sort_order = 3
    trade(session, spare, coin, "buy", date(2026, 2, 5), 2, 10, fees=Decimal("0.10"))
    trade(session, spare, coin, "sell", date(2026, 2, 9), 1, 12)
    trade(session, spare, coin, "buy", date(2026, 2, 9), 1, 11)
    # A dividend from a source that was confirmed, and one that was ignored.
    confirmed = _estimate(session, isa.id, zzze.id, date(2026, 2, 24))
    dividends.confirm(session, confirmed.id, received_total=Decimal("12.00"), now=FIRED)
    ignored = _estimate(session, isa.id, zzze.id, date(2026, 2, 26))
    dividends.ignore(session, ignored.id, now=FIRED)
    stored_split(session, zzze, date(2025, 3, 3), 1, 5, status="ignored")
    second = watchlists.create_watchlist(session, "Another", now=MADE)
    second.sort_order = 2
    watchlists.add_item(session, second.id, coin.id, now=MADE)
    watchlists.add_item(session, second.id, zzze.id, "second on this list", now=MADE)
    pins.add_pin(session, coin.id)
    alerts.create_alert(
        session,
        NewAlert(zzze.id, "pct_cost", "rises_to", Decimal("76"), Decimal(20), isa.id),
        MADE,
    )
    moved = alerts.create_alert(session, NewAlert(coin.id, "pct_day", "moves", Decimal(5)), MADE)
    alerts.set_status(session, moved.id, "pause")
    spent = alerts.create_alert(
        session, NewAlert(coin.id, "price", "falls_to", Decimal("8.5")), MADE
    )
    spent.status = "fired"
    spent.last_fired_at = FIRED
    user_settings.set_section_shown(session, "alerts", False)
    session.commit()


def _but_for_what_may_differ(data: dict[str, Any]) -> dict[str, Any]:
    """An export without when it was written and what each alert's status is: the two
    things that are not the same after a file was brought in (ruling 136)."""
    same = copy.deepcopy(data)
    del same["exported_at"]
    for alert in same["alerts"]:
        del alert["status"]
    return same


def test_out_and_in_and_out_again_is_the_same(
    session: Session, other: Session, settings: Settings
) -> None:
    _more_of_everything(session, settings)
    first = _out(session, settings)
    assert TINY in json.dumps(first) and THIRDS in json.dumps(first)
    assert {alert["status"] for alert in first["alerts"]} == {"active", "paused", "fired"}

    imported = _in(other, settings, first)
    assert dataclasses.replace(imported, instrument_ids=frozenset()) == Imported(
        portfolios=2,
        trades=7,
        dividends=3,
        splits=2,
        watchlists=2,
        pins=2,
        alerts=4,
        places=1,
        places_switched_off=0,
        places_left_out=0,
        keys=1,
        keys_left_out=0,
        sources_left_out=0,
        instrument_ids=frozenset(),
    )
    assert len(imported.instrument_ids) == 2

    second = export_data(other, settings, with_secrets=True, now=LATER)
    assert _but_for_what_may_differ(second) == _but_for_what_may_differ(first)
    # Digit for digit, in the same order: the two files are the same text.
    assert _as_file(_but_for_what_may_differ(second)) == _as_file(_but_for_what_may_differ(first))
    assert [alert["status"] for alert in second["alerts"]] == ["paused"] * 4
    assert second["exported_at"] != first["exported_at"]


def test_a_file_without_its_secrets_is_the_same_file_again(
    session: Session, other: Session, settings: Settings
) -> None:
    _more_of_everything(session, settings)
    first = _out(session, settings, with_secrets=False)
    imported = _in(other, settings, first)
    assert (imported.places, imported.places_left_out, imported.keys) == (0, 1, 0)
    second = export_data(other, settings, with_secrets=False, now=LATER)
    # The place has no address in the file, and so is not brought in.
    assert second.pop("notifiers") == []
    assert first.pop("notifiers") == [{"kind": "webhook", "name": "Home", "enabled": True}]
    assert _but_for_what_may_differ(second) == _but_for_what_may_differ(first)


def test_an_order_of_sources_that_was_forgotten_is_none_in_a_file(
    session: Session, other: Session, settings: Settings
) -> None:
    # H22's edge: what ``clear_chain`` leaves behind says nothing, and is written as nothing.
    provider_config.save_chain(session, REGISTRY, "quote", [MAIN])
    provider_config.save_chain(session, REGISTRY, "splits", [SECOND], mic="XLON")
    provider_config.clear_chain(session, "quote")
    provider_config.clear_chain(session, "splits", mic="XLON")
    session.commit()
    stored = session.get_one(Setting, (LOCAL_USER_ID, provider_config.CHAINS_KEY)).value
    assert stored == {"default": {}, "per_exchange": {}}
    first = _out(session, settings)
    assert first["settings"]["provider_chains"] is None
    _in(other, settings, first)
    assert export_data(other, settings, with_secrets=True, now=NOW)["settings"] == first["settings"]

    provider_config.save_chain(session, REGISTRY, "quote", [SECOND], kind="crypto")
    session.commit()
    assert _out(session, settings)["settings"]["provider_chains"] == {
        "per_kind": {"crypto": {"quote": [SECOND]}}
    }


def test_the_settings_of_the_file_take_the_place_of_those_here(
    session: Session, other: Session, settings: Settings
) -> None:
    _one_of_everything(session, settings)
    session.commit()
    first = _out(session, settings)
    # Set here before the file comes: a section hidden, another order of sources.
    user_settings.set_section_shown(other, "totals", False)
    user_settings.set_hidden_exchanges(other, ["XTKS"])
    provider_config.save_chain(other, REGISTRY, "splits", [SECOND], kind="etf")
    provider_config.save_chain(other, REGISTRY, "quote", [SECOND])
    other.commit()
    _in(other, settings, first)
    assert user_settings.hidden_sections(other) == {"pins"}
    assert user_settings.hidden_exchanges(other) == {"XLON", "XNYS"}
    second = export_data(other, settings, with_secrets=True, now=NOW)
    assert second["settings"] == first["settings"]


# --- alerts: paused, never armed, never fired --------------------------------------------


def test_an_alert_waiting_to_arm_again_still_waits_after_an_import(
    session: Session, other: Session, settings: Settings
) -> None:
    # Ruling 136. ``_one_of_everything``'s alert keeps alerting, has fired and waits.
    _one_of_everything(session, settings)
    session.commit()
    first = _out(session, settings)
    assert (first["alerts"][0]["armed"], first["alerts"][0]["status"]) == (False, "active")
    _in(other, settings, first)
    alert = other.scalars(select(Alert)).one()
    assert (alert.status, alert.armed, alert.last_fired_at) == ("paused", False, FIRED)
    # Switched back on by the person, it still waits: only the price arms it again.
    alerts.set_status(other, alert.id, "resume")
    assert (alert.status, alert.armed) == ("active", False)


def test_every_alert_comes_in_paused_and_none_is_fired(other: Session, settings: Settings) -> None:
    data = _h12_file(other, settings)
    data["alerts"] = [
        _an_alert("76", status="active"),
        _an_alert("77", status="paused"),
        _an_alert("78", status="fired", last_fired_at="2026-03-03T09:30:00+00:00"),
        _an_alert(
            "79",
            status="active",
            after_fire="keep",
            armed=False,
            last_fired_at="2026-03-03T09:30:00+00:00",
        ),
    ]
    imported = _in(other, settings, data)
    assert imported.alerts == 4
    stored = list(other.scalars(select(Alert).order_by(Alert.id)))
    assert [alert.status for alert in stored] == ["paused"] * 4
    # Armed as the file has it, and never armed by coming in.
    assert [alert.armed for alert in stored] == [True, True, True, False]
    assert [alert.last_fired_at for alert in stored] == [None, None, FIRED, FIRED]
    assert [alert.created_at for alert in stored] == [LATER] * 4
    assert other.scalar(select(func.count()).select_from(NotificationLog)) == 0


def test_what_was_typed_and_when_come_in_with_an_alert(other: Session, settings: Settings) -> None:
    # Ruling 176. Typed 300 on 2 February; a 3-for-1 on 16 February made it 100.
    data = _h12_file(other, settings)
    data["splits"] = [_a_split("2026-02-16", 1, 3)]
    data["alerts"] = [_an_alert("100", original_threshold="300")]
    _in(other, settings, data)
    alert = other.scalars(select(Alert)).one()
    typed = datetime(2026, 2, 2, 10, 0, tzinfo=UTC)
    assert (alert.threshold, alert.original_threshold) == (Decimal(100), Decimal(300))
    assert (alert.target_typed_at, alert.split_adjusted_through) == (typed, date(2026, 2, 16))
    # The split is ignored after all: the target is what was typed again, as it would
    # be in the stocker the file came from.
    split = other.scalars(select(CorporateAction)).one()
    split.status = "ignored"
    stock = other.scalars(select(Instrument)).one()
    from stocker.services.corporate_actions import applying_splits
    from stocker.services.splits import rescale_alerts

    today = LATER.date()
    rescale_alerts(other, stock.id, applying_splits(other, stock.id, today), UTC, today)
    assert (alert.threshold, alert.split_adjusted_through) == (Decimal(300), None)
    assert alert.status == "paused"


def test_a_split_before_the_day_a_target_was_typed_is_not_worked_into_it(
    other: Session, settings: Settings
) -> None:
    # Task 10's note 9: the split of the file is not worked into the target a second time.
    data = _h12_file(other, settings)
    data["splits"] = [_a_split("2025-06-02", 1, 2)]
    data["alerts"] = [_an_alert("76.00")]
    _in(other, settings, data)
    alert = other.scalars(select(Alert)).one()
    assert (str(alert.threshold), alert.split_adjusted_through) == ("76.00", None)


@pytest.mark.parametrize(
    ("change", "where"),
    [
        ({"threshold": "9" * 19}, "alerts[0].threshold"),
        ({"original_threshold": "9" * 19}, "alerts[0].original_threshold"),
        ({"original_threshold": "0." + "0" * 18 + "1"}, "alerts[0].original_threshold"),
        ({"original_threshold": "0"}, "alerts[0].original_threshold"),
        ({"threshold": "0"}, "alerts[0].threshold"),
        ({"rearm_margin_pct": "2." + "0" * 18 + "1"}, "alerts[0].rearm_margin_pct"),
        ({"rearm_margin_pct": "51"}, "alerts[0].rearm_margin_pct"),
        ({"cooldown_minutes": 10081}, "alerts[0].cooldown_minutes"),
        ({"kind": "pct_day"}, "alerts[0].direction"),
        ({"follow_pct": "20"}, "alerts[0].follow_pct"),
        ({"portfolio": "ISA"}, "alerts[0].portfolio"),
        ({"note": "n" * 201}, "alerts[0].note"),
        (
            {"kind": "pct_day", "direction": "moves", "original_threshold": "75"},
            "alerts[0].original_threshold",
        ),
    ],
)
def test_an_alert_that_cannot_be_one_refuses_the_file(
    other: Session, settings: Settings, change: dict[str, Any], where: str
) -> None:
    data = _h12_file(other, settings)
    data["alerts"] = [_an_alert(**change)]
    before = _rows(other)
    refused = _refused(other, settings, data)
    assert refused.where == where
    assert _rows(other) == before


# --- stocks ------------------------------------------------------------------------------


def test_a_stock_already_stored_is_the_one_the_file_means(
    other: Session, settings: Settings
) -> None:
    # Ruling 137a. A search stored it here, under the name the second source has for it.
    here = instrument(other, currency="EUR", ticker="ZZZE", mic="XETR", provider=SECOND)
    other.commit()
    imported = _in(other, settings, _h12_file(other, settings))
    assert imported.instrument_ids == {here.id}
    assert other.scalar(select(func.count()).select_from(Instrument)) == 1
    assert {row.instrument_id for row in other.scalars(select(Transaction))} == {here.id}
    # It keeps the symbol it had, and has the file's for the source it had none for.
    symbols = {row.provider: row.symbol for row in other.scalars(select(InstrumentSymbol))}
    assert symbols == {MAIN: "ZZZE", SECOND: "ZZZE"}


def test_a_stock_stored_under_the_same_symbol_is_the_one_the_file_means(
    other: Session, settings: Settings
) -> None:
    here = instrument(other, currency="EUR", ticker="ZZZE", mic=None, provider=MAIN)
    other.commit()
    assert here.canonical_id != "XETR:ZZZE"
    imported = _in(other, settings, _h12_file(other, settings))
    assert imported.instrument_ids == {here.id}
    assert other.scalar(select(func.count()).select_from(Instrument)) == 1


@pytest.mark.parametrize(
    ("stored_as", "where"),
    [
        ({"currency": "USD"}, "instruments[0].quote_currency"),
        ({"currency": "EUR", "scale": 100}, "instruments[0].quote_unit_scale"),
    ],
)
def test_a_stock_stored_in_another_currency_or_unit_refuses_the_file(
    other: Session, settings: Settings, stored_as: dict[str, Any], where: str
) -> None:
    here = instrument(other, currency=stored_as["currency"], ticker="ZZZE", mic="XETR")
    here.quote_unit_scale = stored_as.get("scale", 1)
    other.commit()
    before = _rows(other)
    refused = _refused(other, settings, _h12_file(other, settings))
    assert refused.where == where
    assert _rows(other) == before


def test_a_stock_that_is_two_stored_stocks_refuses_the_file(
    other: Session, settings: Settings
) -> None:
    instrument(other, currency="EUR", ticker="ZZZE", mic="XETR", provider=SECOND)
    instrument(other, currency="EUR", ticker="ZZZE", mic=None, provider=MAIN)
    other.commit()
    assert _refused(other, settings, _h12_file(other, settings)).where == "instruments[0]"


def test_two_stocks_of_a_file_that_are_one_stored_stock_refuse_the_file(
    other: Session, settings: Settings
) -> None:
    instrument(other, currency="EUR", ticker="ZZZE", mic="XETR", provider=SECOND)
    other.commit()
    data = _h12_file(other, settings)
    data["instruments"] = [
        _stock(1, symbols={}),
        _stock(2, "ZZZX", symbols={SECOND: {"symbol": "ZZZE", "exchange_code": None}}),
    ]
    before = _rows(other)
    assert _refused(other, settings, data).where == "instruments[1]"
    assert _rows(other) == before


@pytest.mark.parametrize(
    ("change", "where"),
    [
        ({"mic": "xetr"}, "instruments[0].mic"),
        ({"mic": "M" * 100_000}, "instruments[0].mic"),
        ({"ticker": "T" * 65, "canonical_id": "XETR:" + "T" * 65}, "instruments[0].ticker"),
        ({"name": "N" * 201}, "instruments[0].name"),
        ({"canonical_id": "XETR:OTHER"}, "instruments[0].canonical_id"),
        ({"canonical_id": "XLON:ZZZE"}, "instruments[0].canonical_id"),
        ({"canonical_id": "ZZZE"}, "instruments[0].canonical_id"),
        ({"quote_unit_scale": 10**17}, "instruments[0].quote_unit_scale"),
        ({"quote_unit_scale": 100}, "instruments[0].quote_unit_scale"),
        (
            {"symbols": {MAIN: {"symbol": "S" * 65, "exchange_code": None}}},
            "instruments[0].symbols",
        ),
        ({"kind": "index"}, "portfolios[0].trades[0].instrument"),
        ({"kind": "fx"}, "portfolios[0].trades[0].instrument"),
    ],
)
def test_a_stock_that_stocker_could_not_have_stored_refuses_the_file(
    other: Session, settings: Settings, change: dict[str, Any], where: str
) -> None:
    data = _h12_file(other, settings)
    data["instruments"] = [_stock(**change)]
    before = _rows(other)
    assert _refused(other, settings, data).where == where
    assert _rows(other) == before


def test_a_share_quoted_in_pence_comes_in(other: Session, settings: Settings) -> None:
    data = _h12_file(other, settings)
    data["instruments"] = [
        _stock(canonical_id="XLON:ZZZP", mic="XLON", ticker="ZZZP", quote_currency="GBP")
        | {"quote_unit_scale": 100}
    ]
    for one in data["portfolios"][0]["trades"]:
        one["fee_currency"] = one["paid_currency"] = "GBP"
    _in(other, settings, data)
    stored = other.scalars(select(Instrument)).one()
    assert (stored.quote_currency, stored.quote_unit_scale, stored.created_at) == (
        "GBP",
        100,
        LATER,
    )


# --- dividends ---------------------------------------------------------------------------


def test_a_dividend_comes_back_as_it_was(
    session: Session, other: Session, settings: Settings
) -> None:
    # Ruling 137b.
    zzze = _h12(session)
    confirmed = _estimate(session, 1, zzze.id, date(2026, 2, 24))
    dividends.confirm(session, confirmed.id, received_total=Decimal("12.00"), now=FIRED)
    ignored = _estimate(session, 1, zzze.id, date(2026, 2, 26))
    dividends.ignore(session, ignored.id, now=FIRED)
    session.commit()
    _in(other, settings, _out(session, settings))

    first, second = other.scalars(select(DividendEntry).order_by(DividendEntry.ex_date))
    # A confirmed one from a source is not one that was added by hand.
    assert (first.source, first.status, first.unit_check) == ("auto", "confirmed", "ok")
    assert (first.received_total, first.gross_total) == (Decimal("12.00"), Decimal("14.8"))
    assert (first.created_at, first.updated_at) == (MADE, FIRED)
    # An ignored estimate restores to an estimate, which the next refresh works out afresh.
    assert (second.source, second.status) == ("auto", "ignored")
    assert dividends.restore(other, second.id, now=LATER).status == "estimated"
    with pytest.raises(dividends.DividendError):
        dividends.delete_manual(other, first.id)


def _a_dividend(**more: Any) -> dict[str, Any]:
    return {
        "instrument": 1,
        "ex_date": "2026-02-10",
        "pay_date": "2026-02-13",
        "currency": "EUR",
        "per_share": "0.25",
        "shares_held": "40",
        "gross_total": "10",
        "tax_withheld": "2.50",
        "received_currency": "EUR",
        "received_total": "7.50",
        "source": "manual",
        "status": "confirmed",
        "unit_check": None,
        "created_at": "2026-02-14T08:00:00+00:00",
        "updated_at": "2026-02-14T08:00:00+00:00",
        **more,
    }


@pytest.mark.parametrize(
    ("change", "where"),
    [
        # Longer than a dividend is ever stored: the service refuses it, not the reader.
        ({"per_share": "0." + "0" * 18 + "1"}, "portfolios[0].dividends[0].per_share"),
        ({"shares_held": "9" * 19}, "portfolios[0].dividends[0].shares_held"),
        ({"received_total": "9" * 80}, "portfolios[0].dividends[0].received_total"),
        ({"tax_withheld": "-1"}, "portfolios[0].dividends[0].tax_withheld"),
        ({"shares_held": "0"}, "portfolios[0].dividends[0].shares_held"),
        ({"ex_date": "2026-03-07"}, "portfolios[0].dividends[0].ex_date"),
        ({"pay_date": "2026-02-09"}, "portfolios[0].dividends[0].pay_date"),
        # What it came to is worked out, never taken from the file.
        ({"gross_total": "11"}, "portfolios[0].dividends[0].gross_total"),
        ({"gross_total": "9" * 80}, "portfolios[0].dividends[0].gross_total"),
    ],
)
def test_a_dividend_that_cannot_be_one_refuses_the_file(
    other: Session, settings: Settings, change: dict[str, Any], where: str
) -> None:
    data = _h12_file(other, settings)
    data["portfolios"][0]["dividends"] = [_a_dividend(**change)]
    before = _rows(other)
    assert _refused(other, settings, data).where == where
    # The trades were written before the dividend was refused: none is left.
    assert _rows(other) == before


# --- trades, splits and the figures ------------------------------------------------------


def test_a_sell_listed_before_its_buy_on_the_same_day_comes_in(
    other: Session, settings: Settings
) -> None:
    # Ruling 132.
    data = _bare(other, settings)
    data["instruments"] = [_stock()]
    data["portfolios"] = [
        _a_portfolio(
            "ISA",
            "fifo",
            _a_trade("sell", "2026-03-02", "5", "80"),
            _a_trade("buy", "2026-03-02", "5", "70", note="second in the file"),
            _a_trade("buy", "2026-03-02", "1", "71", note="third in the file"),
        )
    ]
    assert _in(other, settings, data).trades == 3
    stored = list(other.scalars(select(Transaction).order_by(Transaction.id)))
    # Written by day, a day's sells last, then as the file lists them: ids follow that.
    assert [(row.side, row.note) for row in stored] == [
        ("buy", "second in the file"),
        ("buy", "third in the file"),
        ("sell", ""),
    ]
    assert {row.created_at for row in stored} == {LATER}


def test_two_thousand_trades_of_one_stock_come_in_within_seconds(
    other: Session, settings: Settings
) -> None:
    # Ruling 181: the write lock is held meanwhile. One at a time this took minutes.
    first = date(2020, 1, 1)
    data = _bare(other, settings)
    data["instruments"] = [_stock()]
    data["splits"] = [_a_split("2022-06-01", 1, 2)]
    data["portfolios"] = [
        _a_portfolio(
            "ISA",
            "fifo",
            *(
                _a_trade(
                    "sell" if n % 4 == 3 else "buy",
                    (first + timedelta(days=n)).isoformat(),
                    "2" if n % 4 == 3 else "3",
                    "70",
                )
                for n in range(2000)
            ),
        )
    ]
    began = time.monotonic()
    plan = plan_from_file(_as_file(data))
    read = time.monotonic() - began
    began = time.monotonic()
    imported = import_data(
        other, settings, plan, registry=REGISTRY, exchanges=EXCHANGES, now=LATER, locale=LOCALE
    )
    other.commit()
    written = time.monotonic() - began
    print(f"2,000 trades of one stock: read in {read:.2f} s, written in {written:.2f} s")
    assert imported.trades == 2000
    stored = list(other.scalars(select(Transaction).order_by(Transaction.id)))
    assert len(stored) == 2000
    assert [row.trade_date for row in stored] == sorted(row.trade_date for row in stored)
    # Generous, and far below what judging each against all before it comes to.
    assert written < 10


def test_the_first_trade_refused_is_named_by_its_place_in_the_file(
    other: Session, settings: Settings
) -> None:
    data = _bare(other, settings)
    data["instruments"] = [_stock()]
    data["portfolios"] = [
        _a_portfolio("ISA", "fifo", _a_trade("buy", "2026-03-02", "5", "70")),
        _a_portfolio(
            "SIPP",
            "fifo",
            _a_trade("buy", "2026-03-02", "5", "70"),
            _a_trade("buy", "2026-03-03", "5", "70", fee_currency="GBP", fees="1"),
            _a_trade("buy", "2026-03-04", "5", "70", fee_currency="CHF", fees="1"),
        ),
    ]
    refused = _refused(other, settings, data)
    assert refused.where == "portfolios[1].trades[1].fee_currency"
    assert "GBP" in refused.message
    assert _rows(other)["transactions"] == 0


def test_a_split_in_the_file_is_announced_by_no_sync(other: Session, settings: Settings) -> None:
    data = _h12_file(other, settings)
    data["splits"] = [_a_split("2026-02-16", 1, 3), _a_split("2025-03-03", 1, 5, "ignored")]
    assert _in(other, settings, data).splits == 2
    stored = list(other.scalars(select(CorporateAction).order_by(CorporateAction.ex_date)))
    assert [(row.type, row.status, row.source) for row in stored] == [
        ("split", "ignored", MAIN),
        ("split", "applied", MAIN),
    ]
    # A sync announces a split that no notice was written for: these have theirs marked.
    assert {row.announced_at for row in stored} == {LATER}
    assert {row.detected_at for row in stored} == {LATER}
    assert other.scalar(select(func.count()).select_from(NotificationLog)) == 0


def test_a_sell_covered_only_by_a_split_in_the_file_comes_in(
    other: Session, settings: Settings
) -> None:
    data = _bare(other, settings)
    data["instruments"] = [_stock()]
    data["portfolios"] = [
        _a_portfolio(
            "ISA",
            "fifo",
            _a_trade("buy", "2026-01-05", "10", "50"),
            _a_trade("sell", "2026-03-02", "30", "20"),
        )
    ]
    data["splits"] = [_a_split("2026-02-16", 1, 3)]
    assert _in(other, settings, data).trades == 2
    # Without the split the file is refused by the reader, at the sell.
    data["splits"] = []
    with pytest.raises(ImportRefused) as refused:
        plan_from_file(_as_file(data))
    assert refused.value.where == "portfolios[0].trades[1].quantity"


def test_a_split_stored_here_and_in_the_file_is_one_split(
    other: Session, settings: Settings
) -> None:
    # Ruling 180. A search stored the stock, and a sync its split, before the file came.
    here = instrument(other, currency="EUR", ticker="ZZZE", mic="XETR")
    kept = stored_split(other, here, date(2026, 2, 16), 2, 6)
    other.commit()
    data = _bare(other, settings)
    data["instruments"] = [_stock()]
    data["portfolios"] = [
        _a_portfolio(
            "ISA",
            "fifo",
            _a_trade("buy", "2026-01-05", "10", "50"),
            _a_trade("sell", "2026-03-02", "30", "20"),
        )
    ]
    # One for three and two for six are one ratio.
    data["splits"] = [_a_split("2026-02-16", 1, 3), _a_split("2025-03-03", 1, 5, "ignored")]
    imported = _in(other, settings, data)
    assert imported.splits == 1
    stored = list(other.scalars(select(CorporateAction).order_by(CorporateAction.ex_date)))
    assert [(row.ex_date, row.ratio_from, row.ratio_to) for row in stored] == [
        (date(2025, 3, 3), 1, 5),
        (date(2026, 2, 16), 2, 6),
    ]
    # The stored one stays as it was: it is not announced a second time, nor marked.
    assert (stored[1].id, stored[1].announced_at) == (kept.id, None)


@pytest.mark.parametrize(
    ("here", "in_file"),
    [
        # A sync stored here what was ignored where the file was written.
        ("applied", "ignored"),
        ("manual", "ignored"),
        # Ignored here, and kept where the file was written.
        ("ignored", "applied"),
        ("ignored", "manual"),
    ],
)
def test_a_split_ignored_on_one_side_and_applied_on_the_other_refuses_the_file(
    other: Session, settings: Settings, here: str, in_file: str
) -> None:
    # Ruling 182. Buys only: nothing is oversold either way, so only this check can speak.
    stock = instrument(other, currency="EUR", ticker="ZZZE", mic="XETR")
    kept = stored_split(other, stock, date(2026, 2, 16), 1, 3, status=here)
    other.commit()
    data = _h12_file(other, settings)
    del data["portfolios"][0]["trades"][2]
    data["splits"] = [_a_split("2025-03-03", 1, 5), _a_split("2026-02-16", 1, 3, in_file)]
    before = _rows(other)
    refused = _refused(other, settings, data)
    assert refused.where == "splits[1]"
    assert refused.message == (
        "This stocker has stored this split of this stock already, and one of the two "
        "is ignored while the other is applied: what is held would not be what the file "
        "says. Set the split the same way here first, by ignoring or restoring it on the "
        "stock's page, and bring the file in again. Or bring it into a stocker that has "
        "stored nothing yet."
    )
    assert _rows(other) == before
    assert other.get_one(CorporateAction, kept.id).status == here

    # Set the same way here, as the sentence says, the file comes in.
    kept.status = in_file
    other.commit()
    assert _in(other, settings, data).splits == 1


@pytest.mark.parametrize(
    ("here", "in_file"),
    [
        ("applied", "applied"),
        ("ignored", "ignored"),
        # Typed or corrected by hand on one side: it applies, as one a source reported does.
        ("manual", "applied"),
        ("applied", "manual"),
        ("manual", "manual"),
    ],
)
def test_a_split_that_applies_or_is_ignored_on_both_sides_is_one_split(
    other: Session, settings: Settings, here: str, in_file: str
) -> None:
    stock = instrument(other, currency="EUR", ticker="ZZZE", mic="XETR")
    kept = stored_split(other, stock, date(2026, 2, 16), 1, 3, status=here)
    other.commit()
    data = _h12_file(other, settings)
    data["splits"] = [_a_split("2026-02-16", 1, 3, in_file)]
    imported = _in(other, settings, data)
    assert (imported.splits, imported.trades) == (0, 3)
    stored = other.scalars(select(CorporateAction)).one()
    # The stored one stays as it was.
    assert (stored.id, stored.status) == (kept.id, here)


def test_a_split_stored_here_of_another_ratio_refuses_the_file(
    other: Session, settings: Settings
) -> None:
    here = instrument(other, currency="EUR", ticker="ZZZE", mic="XETR")
    stored_split(other, here, date(2026, 2, 16), 1, 2)
    other.commit()
    data = _h12_file(other, settings)
    data["splits"] = [_a_split("2025-03-03", 1, 5), _a_split("2026-02-16", 1, 3)]
    before = _rows(other)
    refused = _refused(other, settings, data)
    assert refused.where == "splits[1]"
    assert _rows(other) == before


def test_a_split_stored_here_that_the_file_lacks_stays_and_the_sells_are_judged_with_it(
    other: Session, settings: Settings
) -> None:
    # A one-for-two stored here halves what the file's buys make: its sell is short.
    here = instrument(other, currency="EUR", ticker="ZZZE", mic="XETR")
    stored_split(other, here, date(2026, 2, 16), 4, 1)
    other.commit()
    before = _rows(other)
    # 40 bought, 10 held after the four-for-one the other way, 10 sold: covered.
    assert plan_from_file(_as_file(_h12_file(other, settings))) is not None
    data = _h12_file(other, settings)
    data["portfolios"][0]["trades"][2]["quantity"] = "11"
    refused = _refused(other, settings, data)
    assert refused.where == "portfolios[0].trades[2].quantity"
    assert "this stocker has stored" in refused.message
    assert _rows(other) == before

    imported = _in(other, settings, _h12_file(other, settings))
    assert (imported.trades, imported.splits) == (3, 0)
    assert other.scalar(select(func.count()).select_from(CorporateAction)) == 1


def test_a_split_stored_here_a_few_days_from_the_files_refuses_the_file(
    other: Session, settings: Settings
) -> None:
    # Two sources can give one split two days. Stored twice, it would be applied twice.
    here = instrument(other, currency="EUR", ticker="ZZZE", mic="XETR")
    near = stored_split(other, here, date(2026, 2, 13), 1, 3)
    other.commit()
    data = _h12_file(other, settings)
    data["splits"] = [_a_split("2026-02-16", 1, 3)]
    before = _rows(other)
    assert _refused(other, settings, data).where == "splits[0]"
    assert _rows(other) == before
    # Ignored here, the stored one is applied to nothing, and the file comes in.
    near.status = "ignored"
    other.commit()
    assert _in(other, settings, data).splits == 1


@pytest.mark.parametrize(
    ("change", "where"),
    [
        (
            lambda data: data["splits"].append(_a_split("2026-03-03", 10_001, 1)),
            "splits[0].ratio_from",
        ),
        (
            lambda data: data["splits"].append(_a_split("2026-03-03", 1, 10_001)),
            "splits[0].ratio_to",
        ),
        (
            lambda data: (
                data["instruments"].append(
                    _stock(
                        2, "ZZZC", kind="crypto", mic=None, canonical_id="CRYPTO:ZZZC", symbols={}
                    )
                ),
                data["splits"].append(_a_split("2026-02-16", 1, 2) | {"instrument": 2}),
            ),
            "splits[0].instrument",
        ),
    ],
)
def test_a_split_that_cannot_be_one_refuses_the_file(
    other: Session, settings: Settings, change: Change, where: str
) -> None:
    data = _h12_file(other, settings)
    change(data)
    before = _rows(other)
    assert _refused(other, settings, data).where == where
    assert _rows(other) == before


def test_splits_that_make_a_target_too_long_refuse_the_file(
    other: Session, settings: Settings
) -> None:
    # Each within what a split can be, and together more than a target can be multiplied by.
    data = _h12_file(other, settings)
    data["portfolios"] = []
    start = date(2026, 2, 3)
    data["splits"] = [
        _a_split((start + timedelta(days=day)).isoformat(), 10_000, 1) for day in range(28)
    ]
    data["alerts"] = [_an_alert("9" * 18, original_threshold="9" * 18)]
    before = _rows(other)
    refused = _refused(other, settings, data)
    assert refused.where == "splits"
    assert _rows(other) == before


class _At:
    def now(self) -> datetime:
        return LATER


@pytest.fixture
async def layers(
    settings: Settings,
    session_factory: sessionmaker[Session],
    other_factory: sessionmaker[Session],
) -> AsyncIterator[tuple[DataLayer, DataLayer]]:
    """The stocker a file is written from, and the one it is brought into."""
    out = build_data_layer(settings, _At(), session_factory)
    into = build_data_layer(settings, _At(), other_factory)
    yield out, into
    await out.aclose()
    await into.aclose()


async def _figures(data: DataLayer) -> tuple[Decimal, Decimal, Decimal]:
    """What is held, what it cost, and the gain on what was sold: of the one holding."""
    summary = await data.holdings.summary("EUR", priced=False)
    (holding,) = summary.holdings
    # No price was asked for, and that is all that is missing.
    assert holding.problems == ("no_price",)
    assert holding.cost_in_quote is not None and holding.realised is not None
    return holding.quantity, holding.cost_in_quote.value, holding.realised.gain


@pytest.mark.parametrize(
    ("method", "cost", "gain"), [("fifo", "1900", "300"), ("average", "1800", "200")]
)
async def test_holdings_after_an_import_are_the_figures_before_the_export(
    layers: tuple[DataLayer, DataLayer], settings: Settings, method: str, cost: str, gain: str
) -> None:
    # H12, by first in, first out and by average cost.
    out, into = layers
    with out.session_factory.begin() as session:
        _h12(session)
        session.get_one(Portfolio, 1).cost_method = method
    with out.session_factory() as session:
        file = _out(session, settings)
    before = await _figures(out)
    assert before == (Decimal(30), Decimal(cost), Decimal(gain))

    with into.session_factory() as session:
        _in(session, settings, file)
    assert await _figures(into) == before


@pytest.mark.parametrize(("method", "target"), [("fifo", "76"), ("average", "72")])
async def test_a_followed_alert_gets_its_target_from_the_trades_brought_in(
    layers: tuple[DataLayer, DataLayer], settings: Settings, method: str, target: str
) -> None:
    # H13: 20% above the cost of all portfolios, after H12.
    out, into = layers
    with out.session_factory.begin() as session:
        zzze = _h12(session)
        session.get_one(Portfolio, 1).cost_method = method
        # Stored with a target that is not the one: only the cost gives the right one.
        alerts.create_alert(
            session, NewAlert(zzze.id, "pct_cost", "rises_to", Decimal(1), Decimal(20)), MADE
        )
    with out.session_factory() as session:
        file = _out(session, settings)
    with into.session_factory() as session:
        imported = _in(session, settings, file)
        alert = session.scalars(select(Alert)).one()
        # The import itself works no target out: it asks nothing of anything.
        assert (alert.threshold, alert.status) == (Decimal(1), "paused")
        watched = alert.instrument_id
    assert imported.instrument_ids == {watched}

    assert await after_trade.all_alerts_follow(into) == 1
    with into.session_factory() as session:
        alert = session.scalars(select(Alert)).one()
        assert (alert.threshold, alert.original_threshold) == (Decimal(target), Decimal(target))
        # Following a cost never arms, and never switches an alert on.
        assert (alert.status, alert.armed, alert.target_known) == ("paused", True, True)


async def test_a_refresh_that_fails_does_not_undo_what_was_brought_in(
    layers: tuple[DataLayer, DataLayer],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # R-T5b.
    _out_of, into = layers
    with into.session_factory() as session:
        data = _h12_file(session, settings)
        data["alerts"] = [_an_alert("1", kind="pct_cost", follow_pct="20")]
        _in(session, settings, data)

    async def broken(_instrument_id: int | None = None) -> int:
        raise RuntimeError("made-up failure")

    monkeypatch.setattr(into.follow_targets, "refresh", broken)
    with caplog.at_level(logging.WARNING):
        assert await after_trade.all_alerts_follow(into) == 0
    assert "RuntimeError" in caplog.text and "made-up failure" not in caplog.text
    with into.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Transaction)) == 3


# --- a stocker that is not empty ---------------------------------------------------------


def test_the_wizards_portfolio_is_named_when_a_file_is_refused(
    other: Session, settings: Settings
) -> None:
    # Ruling 138.
    data = _h12_file(other, settings)
    create_portfolio(other, "My portfolio", now=NOW)
    other.commit()
    before = _rows(other)
    refused = _refused(other, settings, data)
    assert refused.where == ""
    assert refused.message == (
        "This stocker already has a portfolio, My portfolio. A file comes only into a "
        "stocker with nothing in it: delete My portfolio on Holdings first."
    )
    assert _rows(other) == before


def test_a_stocker_with_one_trade_refuses_a_file_and_keeps_its_trade(
    session: Session, other: Session, settings: Settings
) -> None:
    _one_of_everything(session, settings)
    session.commit()
    file = _out(session, settings)
    held = portfolio(other, "Mine")
    kept = trade(other, held, _zzze(other), "buy", date(2026, 1, 5), 3, 40)
    other.commit()
    before = _rows(other)
    refused = _refused(other, settings, file)
    assert "Mine" in refused.message
    assert _rows(other) == before
    assert other.get_one(Transaction, kept.id).quantity == Decimal(3)
    # Its settings are its own still: nothing of the file came in.
    assert user_settings.display_currency(other) == "USD"


# --- whole or not at all -----------------------------------------------------------------


def _set(path: str, value: Any) -> Change:
    """Put ``value`` at ``path`` of a file: ``portfolios.0.trades.1.price``."""

    def change(data: dict[str, Any]) -> None:
        *keys, last = path.split(".")
        at: Any = data
        for key in keys:
            at = at[int(key)] if key.isdigit() else at[key]
        if isinstance(at, list):
            at[int(last)] = value
        else:
            at[last] = value

    return change


BROKEN: list[tuple[str, Change, str]] = [
    ("version 2", _set("stocker_export", 2), "stocker_export"),
    ("a float price", _set("portfolios.0.trades.0.price", 0.1), "portfolios[0].trades[0].price"),
    (
        "a quantity abc",
        _set("portfolios.0.trades.0.quantity", "abc"),
        "portfolios[0].trades[0].quantity",
    ),
    (
        "a ref to 99",
        _set("portfolios.0.trades.1.instrument", 99),
        "portfolios[0].trades[1].instrument",
    ),
    ("an unknown key", _set("portfolios.0.colour", "red"), "portfolios[0]"),
    ("a method lifo", _set("portfolios.0.cost_method", "lifo"), "portfolios[0].cost_method"),
    (
        "a sell of more",
        _set("portfolios.0.trades.2.quantity", "41"),
        "portfolios[0].trades[2].quantity",
    ),
    (
        "a currency GBp",
        _set("portfolios.0.trades.0.fee_currency", "GBp"),
        "portfolios[0].trades[0].fee_currency",
    ),
    (
        "the stored hash",
        _set("settings.access_password_hash", "scrypt:x"),
        "settings.access_password_hash",
    ),
    # What the reader leaves to the services, which refuse it part of the way in.
    (
        "a quantity of zero",
        _set("portfolios.0.trades.1.quantity", "0"),
        "portfolios[0].trades[1].quantity",
    ),
    (
        "a price below zero",
        _set("portfolios.0.trades.2.price", "-1"),
        "portfolios[0].trades[2].price",
    ),
    (
        "fees in a third currency",
        _set("portfolios.0.trades.1.fee_currency", "CHF"),
        "portfolios[0].trades[1].fee_currency",
    ),
    (
        "a day in the future",
        _set("portfolios.0.trades.2.trade_date", "2026-03-07"),
        "portfolios[0].trades[2].trade_date",
    ),
    (
        "a total with no other currency",
        _set("portfolios.0.trades.0.paid_total", "5"),
        "portfolios[0].trades[0].paid_total",
    ),
    ("a name too long", _set("portfolios.0.name", "P" * 81), "portfolios[0].name"),
    ("a watchlist's name too long", _set("watchlists.0.name", "W" * 81), "watchlists[0].name"),
    (
        "an exchange that is none",
        _set("settings.hidden_exchanges", ["LONDON"]),
        "settings.hidden_exchanges",
    ),
    (
        "a margin too long",
        _set("settings.alert_defaults.rearm_margin_pct", "2." + "0" * 20 + "1"),
        "settings.alert_defaults.rearm_margin_pct",
    ),
    (
        "an order that names no source here",
        _set("settings.provider_chains", {"default": {"quote": ["made_up_third"]}}),
        "settings.provider_chains.default.quote",
    ),
    (
        "an order for what a source cannot do",
        _set("settings.provider_chains", {"per_kind": {"etf": {"quote": []}}}),
        "settings.provider_chains.per_kind.etf.quote",
    ),
    (
        "an address that is none",
        _set("notifiers.0.address", "ftp://hooks.example.net/x"),
        "notifiers[0].address",
    ),
    ("a place with no name", _set("notifiers.0.name", " "), "notifiers[0].name"),
    ("a place named as the bell is", _set("notifiers.0.name", "in_app"), "notifiers[0].name"),
    ("a key of two lines", _set("provider_keys", {MAIN: "made\nup"}), "provider_keys"),
    ("a key too long", _set("provider_keys", {MAIN: "k" * 513}), "provider_keys"),
]


@pytest.mark.parametrize(
    ("change", "where"),
    [(change, where) for _, change, where in BROKEN],
    ids=[n for n, _, _ in BROKEN],
)
def test_a_file_that_is_wrong_anywhere_brings_in_nothing(
    session: Session, other: Session, settings: Settings, change: Change, where: str
) -> None:
    _one_of_everything(session, settings)
    session.commit()
    data = _out(session, settings)
    change(data)
    before = _rows(other)
    refused = _refused(other, settings, data)
    assert refused.where == where
    assert refused.message
    # Every table is as empty as before, the settings and the stocks too.
    assert _rows(other) == before
    assert other.scalar(select(func.count()).select_from(Setting)) == 0
    assert other.scalar(select(func.count()).select_from(Instrument)) == 0


@pytest.mark.parametrize("raw", [b"[]", b'{"stocker_export": 1}', b"{" * 500_000, b"\xff\xfe"])
def test_what_is_no_export_brings_in_nothing(
    other: Session, settings: Settings, raw: bytes
) -> None:
    before = _rows(other)
    with pytest.raises(ImportRefused):
        plan_from_file(raw)
    assert _rows(other) == before


def test_more_pins_than_a_dashboard_takes_refuses_the_file(
    other: Session, settings: Settings
) -> None:
    data = _bare(other, settings)
    data["instruments"] = [_stock(ref, f"ZZ{ref:02d}") for ref in range(1, pins.MAX_PINS + 2)]
    data["pins"] = list(range(1, pins.MAX_PINS + 2))
    before = _rows(other)
    assert _refused(other, settings, data).where == f"pins[{pins.MAX_PINS}]"
    assert _rows(other) == before
    data["pins"].pop()
    assert _in(other, settings, data).pins == pins.MAX_PINS


def test_a_refusal_after_rows_were_written_leaves_none_even_if_the_caller_commits(
    other: Session, settings: Settings
) -> None:
    # The last thing written is the last alert: everything before it was in the session.
    data = _h12_file(other, settings)
    data["alerts"] = [_an_alert("76"), _an_alert("77", note="n" * 201)]
    before = _rows(other)
    with pytest.raises(ImportRefused) as refused:
        import_data(
            other,
            settings,
            plan_from_file(_as_file(data)),
            registry=REGISTRY,
            exchanges=EXCHANGES,
            now=LATER,
            locale=LOCALE,
        )
    assert refused.value.where == "alerts[1].note"
    other.commit()
    assert _rows(other) == before


# --- places and keys ---------------------------------------------------------------------


def test_secrets_in_a_file_are_sealed_on_the_way_in(
    session: Session, other: Session, tmp_path: Path
) -> None:
    sealing = Settings(
        data_dir=tmp_path / "data", provider="fake", scheduler_enabled=False, secret_key="made-up"
    )
    _one_of_everything(session, sealing)
    session.commit()
    file = _out(session, sealing)
    assert file["notifiers"][0]["address"] == WEBHOOK
    imported = _in(other, sealing, file)
    assert (imported.places, imported.keys) == (1, 1)

    place = other.scalars(select(Notifier)).one()
    assert (place.kind, place.name, place.enabled) == ("webhook", "Home", True)
    key = other.get_one(ProviderSetting, MAIN)
    for sealed, plain in ((place.address_sealed, WEBHOOK), (key.api_key_sealed, SOURCE_VALUE)):
        assert sealed is not None and sealed.startswith("fernet:") and plain not in sealed
        assert unseal(sealed, sealing) == plain
    # Neither is anywhere in the database as it was typed.
    database = (tmp_path / "other" / "stocker.db").read_bytes()
    wal = tmp_path / "other" / "stocker.db-wal"
    stored = database + (wal.read_bytes() if wal.exists() else b"")
    assert WEBHOOK.encode() not in stored and SOURCE_VALUE.encode() not in stored
    assert b"Made-up plc" in stored


def test_a_file_without_secrets_brings_in_no_place_and_no_key(
    session: Session, other: Session, settings: Settings
) -> None:
    _one_of_everything(session, settings)
    session.commit()
    file = _out(session, settings, with_secrets=False)
    assert "provider_keys" not in file and "address" not in file["notifiers"][0]
    imported = _in(other, settings, file)
    assert (imported.places, imported.places_left_out, imported.places_switched_off) == (0, 1, 0)
    assert (imported.keys, imported.keys_left_out) == (0, 0)
    assert other.scalar(select(func.count()).select_from(Notifier)) == 0
    assert other.get_one(ProviderSetting, SECOND).api_key_sealed is None
    assert other.get(ProviderSetting, MAIN) is None


def test_a_place_that_could_not_be_read_when_the_file_was_made_is_left_out(
    session: Session, other: Session, settings: Settings
) -> None:
    _one_of_everything(session, settings)
    session.commit()
    file = _out(session, settings)
    file["notifiers"].append({"kind": "apprise", "name": "Phone", "enabled": True})
    imported = _in(other, settings, file)
    assert (imported.places, imported.places_left_out) == (1, 1)


def test_the_stored_hash_cannot_be_set_from_a_file(
    session: Session, other: Session, settings: Settings
) -> None:
    _one_of_everything(session, settings)
    session.commit()
    file = _out(session, settings)
    file["settings"][access.HASH_KEY] = "scrypt:16384:8:1:bWFkZXVw:bWFkZXVwbWFkZXVw"
    refused = _refused(other, settings, file)
    assert refused.where == "settings.access_password_hash"
    assert other.get(Setting, (LOCAL_USER_ID, access.HASH_KEY)) is None
    # Nor is a token or a sign-in ever in a file, so none comes in.
    del file["settings"][access.HASH_KEY]
    _in(other, settings, file)
    assert _rows(other)["api_tokens"] == 0 and _rows(other)["sessions"] == 0
    assert other.get(Setting, (LOCAL_USER_ID, access.HASH_KEY)) is None


def test_with_a_place_saved_here_the_files_places_come_in_switched_off(
    session: Session, other: Session, settings: Settings
) -> None:
    # Ruling 178. The first steps saved a place here before the file came.
    _one_of_everything(session, settings)
    session.commit()
    file = _out(session, settings)
    file["notifiers"].append(
        {"kind": "apprise", "name": "Phone", "enabled": False, "address": "ntfy://made-up-topic"}
    )
    mine = _place(other, settings, "https://hooks.example.net/mine")
    other.commit()
    imported = _in(other, settings, file)
    assert (imported.places, imported.places_switched_off) == (2, 2)
    stored = list(other.scalars(select(Notifier).order_by(Notifier.id)))
    assert [(place.name, place.enabled) for place in stored] == [
        ("Home", True),
        ("Home", False),
        ("Phone", False),
    ]
    assert stored[0].id == mine.id
    assert unseal(stored[1].address_sealed, settings) == WEBHOOK


def test_with_no_place_saved_here_the_files_places_come_in_as_they_were(
    session: Session, other: Session, settings: Settings
) -> None:
    _one_of_everything(session, settings)
    session.commit()
    file = _out(session, settings)
    file["notifiers"].append(
        {"kind": "apprise", "name": "Phone", "enabled": False, "address": "ntfy://made-up-topic"}
    )
    imported = _in(other, settings, file)
    assert (imported.places, imported.places_switched_off) == (2, 0)
    assert [place.enabled for place in other.scalars(select(Notifier).order_by(Notifier.id))] == [
        True,
        False,
    ]


def test_a_key_saved_here_wins_over_the_files(
    session: Session, other: Session, settings: Settings
) -> None:
    # Ruling 179.
    _one_of_everything(session, settings)
    session.commit()
    file = _out(session, settings)
    provider_config.set_api_key(other, settings, MAIN, "typedheremorerecently", NOW)
    other.commit()
    imported = _in(other, settings, file)
    assert (imported.keys, imported.keys_left_out) == (0, 1)
    assert provider_config.api_key(other, settings, MAIN) == "typedheremorerecently"


def test_a_key_given_where_stocker_is_started_is_never_touched(
    session: Session, other: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _one_of_everything(session, settings)
    session.commit()
    file = _out(session, settings)
    monkeypatch.setenv(provider_config.api_key_variable(MAIN), "givenattheoutset")
    imported = _in(other, settings, file)
    assert (imported.keys, imported.keys_left_out) == (0, 1)
    # No key is saved: one that was would be asked before the one given at the start.
    assert other.get(ProviderSetting, MAIN) is None
    assert provider_config.key_origin(other, settings, MAIN) == "environment"
    assert provider_config.api_key(other, settings, MAIN) == "givenattheoutset"


def test_a_key_that_cannot_be_read_here_gives_way_to_the_files(
    session: Session, other: Session, settings: Settings, tmp_path: Path
) -> None:
    _one_of_everything(session, settings)
    session.commit()
    file = _out(session, settings)
    sealed_elsewhere = Settings(
        data_dir=tmp_path / "data", provider="fake", scheduler_enabled=False, secret_key="made-up"
    )
    provider_config.set_api_key(other, sealed_elsewhere, MAIN, "cannotbereadhere", NOW)
    other.commit()
    assert provider_config.key_origin(other, settings, MAIN) == "unreadable"
    assert _in(other, settings, file).keys == 1
    assert provider_config.api_key(other, settings, MAIN) == SOURCE_VALUE


def test_what_a_file_says_of_a_source_this_stocker_lacks_is_left_out(
    session: Session, other: Session, settings: Settings
) -> None:
    _one_of_everything(session, settings)
    session.commit()
    file = _out(session, settings)
    file["settings"]["provider_chains"] = None
    file["settings"]["provider_switches"]["made_up_third"] = True
    file["provider_keys"]["made_up_fourth"] = "madeupmadeup9012"
    # The second source takes no key.
    file["provider_keys"][SECOND] = "madeupmadeup3456"
    imported = _in(other, settings, file)
    assert (imported.keys, imported.sources_left_out) == (1, 3)
    assert {row.provider for row in other.scalars(select(ProviderSetting))} == {MAIN, SECOND}
    assert other.get_one(ProviderSetting, SECOND).api_key_sealed is None


# --- no secret in a refusal --------------------------------------------------------------


def test_no_refusal_repeats_a_secret_of_the_file(
    session: Session, other: Session, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    _one_of_everything(session, settings)
    session.commit()
    secret_address = "https://user:madeuppass@hooks.example.net/made-up"
    secret_key = "madeup\x00key5678"
    for change in (
        _set("notifiers.0.address", secret_address),
        _set("provider_keys", {MAIN: secret_key}),
        _set("settings.provider_chains", {"default": {"quote": [secret_address]}}),
        _set("settings.hidden_exchanges", [secret_address]),
        _set("instruments.0.canonical_id", secret_address),
        _set("instruments.0.mic", secret_address),
        _set("splits.0.source", secret_address * 3),
    ):
        data = _out(session, settings)
        change(data)
        with caplog.at_level(logging.DEBUG):
            refused = _refused(other, settings, data)
        said = f"{refused.message} {refused.where} {refused!s} {refused!r} {caplog.text}"
        for secret in (secret_address, secret_key, "madeuppass", WEBHOOK, SOURCE_VALUE):
            assert secret not in said


def test_what_was_brought_in_says_no_secret(
    session: Session, other: Session, settings: Settings
) -> None:
    _one_of_everything(session, settings)
    session.commit()
    imported = _in(other, settings, _out(session, settings))
    assert WEBHOOK not in repr(imported) and SOURCE_VALUE not in repr(imported)


def test_nothing_is_stored_twice_when_the_same_file_is_brought_in_again(
    session: Session, other: Session, settings: Settings
) -> None:
    _one_of_everything(session, settings)
    session.commit()
    file = _out(session, settings)
    _in(other, settings, file)
    before = _rows(other)
    refused = _refused(other, settings, file)
    assert "ISA" in refused.message
    assert _rows(other) == before
    assert other.scalar(select(func.count()).select_from(Watchlist)) == 1
    assert other.scalar(select(func.count()).select_from(DashboardPin)) == 1


# --- what is said of it ------------------------------------------------------------------


def test_what_came_in_is_said_a_sentence_for_each_thing_there_is() -> None:
    nothing = Imported(
        portfolios=0,
        trades=0,
        dividends=0,
        splits=0,
        watchlists=0,
        pins=0,
        alerts=0,
        places=0,
        places_switched_off=0,
        places_left_out=0,
        keys=0,
        keys_left_out=0,
        sources_left_out=0,
        instrument_ids=frozenset(),
    )
    assert said_of(nothing, LOCALE) == [
        "The file was brought in. Your settings are now the ones in it."
    ]
    one = dataclasses.replace(
        nothing,
        **{field.name: 1 for field in dataclasses.fields(Imported) if field.type is int},
    )
    assert said_of(one, LOCALE) == [
        "The file was brought in. Your settings are now the ones in it.",
        "1 portfolio came in.",
        "1 trade came in.",
        "1 dividend came in.",
        "1 split came in.",
        "1 watchlist came in.",
        "1 pinned stock came in.",
        "1 alert came in.",
        "Your alerts came in paused. Switch on the ones you still want.",
        "1 saved place for notifications came in.",
        "1 key of a data source came in.",
        "1 saved place came in switched off, because this stocker had a saved place "
        "already: with both on, an alert could be sent twice. Switch on the ones you "
        "want under Notifications.",
        "1 saved place in the file has no address there, and was not brought in. An "
        "export holds addresses only when it is made with them.",
        "1 key in the file was left out: this stocker has a key for that data source "
        "already, and keeps it.",
        "The file names 1 data source that this stocker does not have, or that takes no "
        "key. What it says of that one was left out.",
    ]
    many = dataclasses.replace(nothing, trades=1234, alerts=2, keys_left_out=2)
    assert said_of(many, LOCALE) == [
        "The file was brought in. Your settings are now the ones in it.",
        "1,234 trades came in.",
        "2 alerts came in.",
        "Your alerts came in paused. Switch on the ones you still want.",
        "2 keys in the file were left out: this stocker has keys for those data sources "
        "already, and keeps them.",
    ]


def test_a_refusal_is_said_with_its_place_when_it_has_one() -> None:
    assert refusal_said(ImportRefused("Made-up sentence.", "alerts[0].note")) == [
        "Nothing was brought in.",
        "Made-up sentence.",
        "Where in the file: alerts[0].note. A number in square brackets counts from 0: "
        "[0] is the first of a list.",
    ]
    assert refusal_said(ImportRefused("Made-up sentence.")) == [
        "Nothing was brought in.",
        "Made-up sentence.",
    ]
