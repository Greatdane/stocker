"""Reading a JSON export back into a checked plan, which writes nothing."""

import copy
import dataclasses
import json
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from money_data import instrument, portfolio, stored_split, trade
from sqlalchemy.orm import Session
from stored_data import MAIN, SECOND
from test_export import (
    FIRED,
    MADE,
    NOW,
    SOURCE_VALUE,
    THIRDS,
    TINY,
    WEBHOOK,
    _h12,
    _one_of_everything,
    _place,
)

from stocker.config import Settings
from stocker.db.models import Setting
from stocker.db.session import LOCAL_USER_ID, ensure_local_user
from stocker.services import alerts, export, pins, provider_config, user_settings
from stocker.services.alerts import NewAlert
from stocker.services.export import export_data
from stocker.services.import_plan import (
    ImportPlan,
    ImportRefused,
    PlannedChain,
    PlannedPlace,
    parse_export,
    plan_from_file,
    read_plan,
    refuse_unless_empty,
    stocker_is_empty,
)
from stocker.services.portfolios import create_portfolio
from stocker.services.user_settings import AlertDefaults
from stocker.services.watchlists import create_watchlist

Change = Callable[[dict[str, Any]], None]


def _as_written(data: dict[str, Any]) -> bytes:
    """The bytes of the file, as ``POST /settings/export`` writes them."""
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()


def _file(session: Session, settings: Settings, *, with_secrets: bool = True) -> dict[str, Any]:
    """The export of a stocker with one of everything in it, as a file holds it."""
    _one_of_everything(session, settings)
    data = export_data(session, settings, with_secrets=with_secrets, now=NOW)
    read: dict[str, Any] = json.loads(_as_written(data))
    return read


def _read(data: object) -> ImportPlan:
    return plan_from_file(json.dumps(data, ensure_ascii=False).encode())


def _refusal(data: object) -> ImportRefused:
    with pytest.raises(ImportRefused) as refused:
        _read(data)
    return refused.value


def _everything_in(value: Any) -> list[Any]:
    """Every value a plan holds, however deep."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return [
            leaf
            for one in dataclasses.fields(value)
            for leaf in _everything_in(getattr(value, one.name))
        ]
    if isinstance(value, tuple | list | frozenset):
        return [leaf for one in value for leaf in _everything_in(one)]
    return [value]


# --- what the export writes is what is read ---------------------------------------------


def test_what_the_export_writes_is_read(session: Session, settings: Settings) -> None:
    plan = plan_from_file(_as_written(_file(session, settings)))
    assert plan.exported_at == NOW
    assert plan.revision == "0008"
    assert plan.with_secrets

    kept = plan.settings
    assert (kept.display_currency, kept.theme, kept.time_zone) == ("EUR", "dark", "Europe/Berlin")
    assert (kept.count_dividends_in_gains, kept.up_is_red) == (True, True)
    assert (kept.hide_sold_line, kept.show_paid_gain) == (True, True)
    assert kept.hidden_exchanges == ("XLON", "XNYS")
    assert kept.hidden_sections == ("pins",)
    assert kept.alert_defaults == AlertDefaults("keep", Decimal("2.50"), 90)
    assert format(kept.alert_defaults.rearm_margin_pct, "f") == "2.50"
    assert kept.provider_chains == (
        PlannedChain(
            capability="quote",
            providers=(MAIN, SECOND),
            mic=None,
            kind=None,
            where="settings.provider_chains.default.quote",
        ),
    )
    assert kept.provider_switches == ((SECOND, False),)

    [zzze] = plan.instruments
    assert (zzze.ref, zzze.canonical_id, zzze.kind, zzze.mic) == (1, "XETR:ZZZE", "share", "XETR")
    assert (zzze.ticker, zzze.name, zzze.base_asset) == ("ZZZE", "Made-up plc", None)
    assert (zzze.quote_currency, zzze.quote_unit_scale) == ("EUR", 1)
    [symbol] = zzze.symbols
    assert (symbol.provider, symbol.symbol, symbol.exchange_code) == (MAIN, "ZZZE", None)
    assert zzze.where == "instruments[0]"

    [split] = plan.splits
    assert (split.instrument, split.ex_date) == (1, date(2025, 6, 2))
    assert (split.ratio_from, split.ratio_to, split.source, split.status) == (1, 2, MAIN, "applied")

    [isa] = plan.portfolios
    assert (isa.name, isa.cost_method, isa.note, isa.sort_order) == ("ISA", "fifo", "", 0)
    assert [(one.side, one.trade_date, one.quantity, one.price) for one in isa.trades] == [
        ("buy", date(2026, 1, 5), Decimal(20), Decimal(50)),
        ("buy", date(2026, 2, 2), Decimal(20), Decimal(70)),
        ("sell", date(2026, 3, 2), Decimal(10), Decimal(80)),
    ]
    first = isa.trades[0]
    assert (first.instrument, first.fees, first.fee_currency, first.paid_currency) == (
        1,
        Decimal(0),
        "EUR",
        "EUR",
    )
    assert (first.paid_total, first.fx_rate, first.note) == (None, None, "")
    assert [one.where for one in isa.trades] == [f"portfolios[0].trades[{n}]" for n in range(3)]
    [paid] = isa.dividends
    assert (paid.instrument, paid.ex_date, paid.pay_date) == (
        1,
        date(2026, 2, 10),
        date(2026, 2, 13),
    )
    assert (paid.currency, paid.received_currency) == ("EUR", "EUR")
    assert [
        format(one, "f")
        for one in (
            paid.per_share,
            paid.shares_held,
            paid.gross_total,
            paid.tax_withheld,
            paid.received_total,
        )
    ] == ["0.25", "40", "10", "2.50", "7.50"]
    assert (paid.source, paid.status, paid.unit_check) == ("manual", "confirmed", None)
    assert (paid.created_at, paid.updated_at) == (MADE, MADE)

    [watched] = plan.watchlists
    assert (watched.name, watched.sort_order) == ("Maybe", 0)
    assert [(item.instrument, item.note) for item in watched.items] == [(1, "wait for the results")]
    assert plan.pins == (1,)

    [alert] = plan.alerts
    assert (alert.instrument, alert.kind, alert.direction) == (1, "price", "rises_to")
    assert format(alert.threshold, "f") == "76.00"
    assert (alert.follow_pct, alert.portfolio) == (None, None)
    assert (alert.after_fire, alert.rearm_margin_pct, alert.cooldown_minutes) == (
        "keep",
        Decimal(2),
        60,
    )
    assert (alert.note, alert.status) == ("sell?", "active")
    # Ruling 136: one that waits to arm again is read as waiting, with when it fired.
    assert (alert.armed, alert.last_fired_at) == (False, FIRED)
    # Ruling 176: what was typed, and when.
    assert (format(alert.original_threshold, "f"), alert.target_typed_at) == ("76.00", MADE)

    [place] = plan.places
    assert (place.kind, place.name, place.enabled, place.address) == (
        "webhook",
        "Home",
        True,
        WEBHOOK,
    )
    assert plan.keys is not None
    assert [(key.provider, key.key) for key in plan.keys] == [(MAIN, SOURCE_VALUE)]


def test_a_stocker_with_nothing_in_it_writes_a_file_that_is_read(
    session: Session, settings: Settings
) -> None:
    for with_secrets in (False, True):
        data = export_data(session, settings, with_secrets=with_secrets, now=NOW)
        plan = plan_from_file(_as_written(data))
        assert plan.settings.display_currency == "USD"
        assert plan.settings.provider_chains is None
        assert plan.settings.alert_defaults == AlertDefaults()
        assert (plan.instruments, plan.portfolios, plan.alerts, plan.places) == ((), (), (), ())
        assert plan.keys == (() if with_secrets else None)


def test_a_file_without_secrets_has_places_with_no_address_and_no_keys(
    session: Session, settings: Settings
) -> None:
    plan = _read(_file(session, settings, with_secrets=False))
    # Never an error: what writes the plan skips the place or keeps it switched off.
    assert plan.places == (
        PlannedPlace(kind="webhook", name="Home", enabled=True, address=None, where="notifiers[0]"),
    )
    assert plan.keys is None
    assert not plan.with_secrets


def test_a_place_whose_address_could_not_be_read_is_no_error_in_a_file_with_secrets(
    session: Session, settings: Settings
) -> None:
    data = _file(session, settings)
    data["notifiers"].append({"kind": "apprise", "name": "Phone", "enabled": False})
    plan = _read(data)
    assert [(place.name, place.address) for place in plan.places] == [
        ("Home", WEBHOOK),
        ("Phone", None),
    ]


def test_the_digits_of_h22_are_read_as_they_are_written(
    session: Session, settings: Settings
) -> None:
    isa = portfolio(session, "ISA")
    zzze = instrument(session, currency="EUR", ticker="ZZZE", mic="XETR")
    trade(session, isa, zzze, "buy", date(2026, 1, 5), TINY, THIRDS)
    data = json.loads(_as_written(export_data(session, settings, with_secrets=False, now=NOW)))
    [bought] = _read(data).portfolios[0].trades
    assert (format(bought.quantity, "f"), format(bought.price, "f")) == (TINY, THIRDS)
    assert (bought.quantity, bought.price) == (Decimal(TINY), Decimal(THIRDS))


def test_no_float_is_in_a_plan(session: Session, settings: Settings) -> None:
    held = _everything_in(_read(_file(session, settings)))
    assert Decimal("2.50") in held
    assert not [one for one in held if isinstance(one, float)]


def test_a_followed_alert_is_read_with_the_place_of_its_portfolio(
    session: Session, settings: Settings
) -> None:
    zzze = _h12(session)
    create_portfolio(session, "Broker B", now=MADE)
    alerts.create_alert(
        session,
        NewAlert(
            zzze.id, "pct_cost", "rises_to", Decimal(72), follow_pct=Decimal(20), portfolio_id=1
        ),
        MADE,
    )
    data = json.loads(_as_written(export_data(session, settings, with_secrets=False, now=NOW)))
    plan = _read(data)
    assert [one.name for one in plan.portfolios] == ["Broker B", "ISA"]
    [followed] = plan.alerts
    assert (followed.kind, followed.follow_pct, followed.portfolio) == ("pct_cost", Decimal(20), 1)
    # A name is one name to the services whatever its capitals and the spaces around it.
    data["alerts"][0]["portfolio"] = " isa "
    assert _read(data).alerts[0].portfolio == 1
    data["alerts"][0]["portfolio"] = "Broker C"
    refused = _refusal(data)
    assert refused.where == "alerts[0].portfolio"


def test_every_saved_chain_is_read_for_the_setter(session: Session, settings: Settings) -> None:
    data = _file(session, settings)
    data["settings"]["provider_chains"] = {
        "default": {"quote": [MAIN, SECOND], "splits": [SECOND]},
        "per_exchange": {"XLON": {"quote": [SECOND]}},
        "per_kind": {"crypto": {"history_daily": [MAIN]}},
    }
    chains = _read(data).settings.provider_chains
    assert chains is not None
    assert [(one.capability, one.providers, one.mic, one.kind) for one in chains] == [
        ("quote", (MAIN, SECOND), None, None),
        ("splits", (SECOND,), None, None),
        ("quote", (SECOND,), "XLON", None),
        ("history_daily", (MAIN,), None, "crypto"),
    ]
    assert chains[2].where == "settings.provider_chains.per_exchange.XLON.quote"
    # What a cleared chain leaves stored holds no chain, and is not "never saved".
    data["settings"]["provider_chains"] = {"default": {}, "per_exchange": {}}
    assert _read(data).settings.provider_chains == ()
    data["settings"]["provider_chains"] = None
    assert _read(data).settings.provider_chains is None


# --- the order trades are written in ------------------------------------------------------


def _two_trades(data: dict[str, Any], *sides_days_quantities: tuple[str, str, str]) -> None:
    pattern = data["portfolios"][0]["trades"][0]
    data["portfolios"][0]["trades"] = [
        {**pattern, "side": side, "trade_date": day, "quantity": quantity}
        for side, day, quantity in sides_days_quantities
    ]


def test_a_sell_listed_before_its_buy_on_the_same_day_is_planned_after_it(
    session: Session, settings: Settings
) -> None:
    # Ruling 132: by day, a day's sells last, then as the file has them.
    data = _file(session, settings)
    _two_trades(
        data,
        ("sell", "2026-01-05", "5"),
        ("buy", "2026-01-06", "1"),
        ("buy", "2026-01-05", "3"),
        ("received", "2026-01-05", "2"),
    )
    planned = _read(data).portfolios[0].trades
    assert [(one.side, one.trade_date.day, one.where) for one in planned] == [
        ("buy", 5, "portfolios[0].trades[2]"),
        ("received", 5, "portfolios[0].trades[3]"),
        ("sell", 5, "portfolios[0].trades[0]"),
        ("buy", 6, "portfolios[0].trades[1]"),
    ]


def test_a_sell_of_more_than_is_held_is_refused_at_its_quantity(
    session: Session, settings: Settings
) -> None:
    data = _file(session, settings)
    _two_trades(data, ("buy", "2026-01-05", "5"), ("sell", "2026-01-06", "5.000000000000000001"))
    refused = _refusal(data)
    assert refused.where == "portfolios[0].trades[1].quantity"
    assert "more than the portfolio holds" in refused.message
    # A buy the day after does not cover it.
    _two_trades(data, ("sell", "2026-01-05", "5"), ("buy", "2026-01-06", "5"))
    assert _refusal(data).where == "portfolios[0].trades[0].quantity"
    # Held in another portfolio is not held in this one.
    _two_trades(data, ("sell", "2026-01-06", "5"))
    data["portfolios"].append({**copy.deepcopy(data["portfolios"][0]), "name": "Broker B"})
    _two_trades(data, ("buy", "2026-01-05", "5"))
    assert _refusal(data).where == "portfolios[1].trades[0].quantity"


def test_a_sell_covered_only_by_a_split_in_the_file_is_planned(
    session: Session, settings: Settings
) -> None:
    data = _file(session, settings)
    # 5 bought before a 2-for-1 split are 10 after it.
    _two_trades(data, ("buy", "2026-01-05", "5"), ("sell", "2026-03-02", "10"))
    data["splits"] = [
        {
            "instrument": 1,
            "ex_date": "2026-02-02",
            "ratio_from": 1,
            "ratio_to": 2,
            "source": MAIN,
            "status": "applied",
        }
    ]
    assert len(_read(data).portfolios[0].trades) == 2
    data["splits"][0]["status"] = "manual"
    assert len(_read(data).portfolios[0].trades) == 2
    # One the person said does not apply covers nothing.
    data["splits"][0]["status"] = "ignored"
    assert _refusal(data).where == "portfolios[0].trades[1].quantity"
    # Nor does the split of another stock.
    data["splits"][0]["status"] = "applied"
    data["instruments"].append({**data["instruments"][0], "ref": 2, "canonical_id": "XETR:ZZZF"})
    data["instruments"][1]["symbols"] = {}
    data["splits"][0]["instrument"] = 2
    assert _refusal(data).where == "portfolios[0].trades[1].quantity"


def _split(day: str, ratio_from: int, ratio_to: int) -> dict[str, Any]:
    return {
        "instrument": 1,
        "ex_date": day,
        "ratio_from": ratio_from,
        "ratio_to": ratio_to,
        "source": MAIN,
        "status": "applied",
    }


def test_a_quantity_too_long_to_count_with_is_refused_and_nothing_is_raised(
    session: Session, settings: Settings
) -> None:
    """Review I-1: each of these raised ``decimal.InvalidOperation`` out of the reader."""
    data = _file(session, settings)
    data["splits"] = []
    # A lone sell of 79 digits.
    _two_trades(data, ("sell", "2026-01-06", "9" * 79))
    assert _refusal(data).where == "portfolios[0].trades[0].quantity"
    # A buy of 1, then a sell of 79 digits.
    _two_trades(data, ("buy", "2026-01-05", "1"), ("sell", "2026-01-06", "9" * 79))
    assert _refusal(data).where == "portfolios[0].trades[1].quantity"
    # A sell of 60 digits, with a split of 10^17 new shares for each old one.
    _two_trades(data, ("sell", "2026-01-06", "9" * 60))
    data["splits"] = [_split("2026-02-02", 1, 10**17)]
    refused = _refusal(data)
    assert refused.where == "portfolios[0].trades[0].quantity"
    assert "9999" not in refused.message


def test_splits_that_make_a_count_too_long_are_refused_and_nothing_is_raised(
    session: Session, settings: Settings
) -> None:
    """A quantity as long as a trade may have, multiplied by the file's splits until no
    sum can hold it: refused at the portfolio's trades, since no one trade is at fault."""
    data = _file(session, settings)
    most = "9" * 18
    data["splits"] = [_split(f"2026-02-0{day}", 1, 10**17) for day in range(1, 6)]
    for trades in (
        [("sell", "2026-01-06", most)],
        [("buy", "2026-01-05", "1"), ("sell", "2026-01-06", most)],
        [("buy", "2026-01-05", most), ("sell", "2026-01-06", most), ("sell", "2026-01-07", "1")],
    ):
        _two_trades(data, *trades)
        refused = _refusal(data)
        assert refused.where in (
            "portfolios[0].trades",
            f"portfolios[0].trades[{len(trades) - 1}].quantity",
        )
        assert "9999" not in refused.message
    # With one such split the same sell is short, and is refused as a sell that is.
    data["splits"] = data["splits"][:1]
    _two_trades(data, ("sell", "2026-01-06", most))
    assert _refusal(data).where == "portfolios[0].trades[0].quantity"


def test_a_trades_numbers_are_as_long_as_a_stored_trades_can_be(
    session: Session, settings: Settings
) -> None:
    data = _file(session, settings)
    longest = "9" * 18 + "." + "9" * 18
    for key in ("quantity", "price", "fees"):
        data["portfolios"][0]["trades"][0][key] = longest
    assert _read(data).portfolios[0].trades[0].price == Decimal(longest)
    # Zeros after the last digit are no places, as the service counts them.
    data["portfolios"][0]["trades"][0]["price"] = "50." + "0" * 30
    assert _read(data)
    # What a dividend came to is a product, and may be longer than a trade's number.
    data["portfolios"][0]["dividends"][0]["gross_total"] = "10." + "1" * 30
    assert _read(data)
    for key in ("quantity", "price", "fees", "paid_total", "fx_rate"):
        for too_long in ("1" + "0" * 18, "0." + "0" * 18 + "1"):
            broken = copy.deepcopy(data)
            broken["portfolios"][0]["trades"][0][key] = too_long
            assert _refusal(broken).where == f"{TRADE}.{key}"


def test_a_quantity_only_the_service_can_judge_is_left_to_it(
    session: Session, settings: Settings
) -> None:
    # No position can be built with a quantity of nothing: ``add_trade`` says what is
    # wrong with it, when the plan is written.
    data = _file(session, settings)
    _two_trades(data, ("buy", "2026-01-05", "0"), ("sell", "2026-01-06", "5"))
    assert [one.quantity for one in _read(data).portfolios[0].trades] == [Decimal(0), Decimal(5)]


# --- a file that is wrong anywhere --------------------------------------------------------


def _steps(path: str) -> list[str | int]:
    steps: list[str | int] = []
    for part in path.split("."):
        name, *indexes = part.replace("]", "").split("[")
        steps.append(name)
        steps.extend(int(index) for index in indexes)
    return steps


def _put(data: dict[str, Any], path: str, value: Any) -> None:
    *parents, last = _steps(path)
    at: Any = data
    for step in parents:
        at = at[step]
    at[last] = value


TRADE = "portfolios[0].trades[0]"
PAID = "portfolios[0].dividends[0]"

# (what is put where, and where the refusal says it is when that is another place)
WRONG: list[tuple[str, Any, str | None]] = [
    # The file is of another kind.
    ("stocker_export", export.EXPORT_VERSION + 1, None),
    ("stocker_export", 0, None),
    ("stocker_export", "1", None),
    ("stocker_export", True, None),
    # An amount that is not a string of plain digits.
    (f"{TRADE}.quantity", "abc", None),
    (f"{TRADE}.quantity", "", None),
    (f"{TRADE}.quantity", " 20", None),
    (f"{TRADE}.quantity", "20 ", None),
    (f"{TRADE}.quantity", "2,5", None),
    (f"{TRADE}.quantity", "1e3", None),
    (f"{TRADE}.quantity", "+20", None),
    (f"{TRADE}.quantity", ".5", None),
    (f"{TRADE}.quantity", "5.", None),
    (f"{TRADE}.quantity", "NaN", None),
    (f"{TRADE}.quantity", "Infinity", None),
    (f"{TRADE}.quantity", "٢٠", None),
    (f"{TRADE}.quantity", "2" * 81, None),
    (f"{TRADE}.quantity", None, None),
    (f"{TRADE}.price", 50, None),
    (f"{TRADE}.price", True, None),
    (f"{TRADE}.fees", ["0"], None),
    (f"{TRADE}.paid_total", 12, None),
    (f"{TRADE}.fx_rate", "1/3", None),
    (f"{PAID}.per_share", "a quarter", None),
    (f"{PAID}.gross_total", 10, None),
    ("alerts[0].threshold", 76, None),
    ("alerts[0].original_threshold", None, None),
    ("alerts[0].follow_pct", 20, None),
    ("alerts[0].rearm_margin_pct", 2, None),
    ("settings.alert_defaults.rearm_margin_pct", 2, None),
    # A stock that the file does not have.
    (f"{TRADE}.instrument", 99, None),
    (f"{TRADE}.instrument", "1", None),
    (f"{PAID}.instrument", 99, None),
    ("splits[0].instrument", 99, None),
    ("watchlists[0].items[0].instrument", 99, None),
    ("pins[0]", 99, None),
    ("pins[0]", "1", None),
    ("alerts[0].instrument", 99, None),
    # A word that is none of the words.
    ("portfolios[0].cost_method", "lifo", None),
    ("portfolios[0].cost_method", "FIFO", None),
    (f"{TRADE}.side", "short", None),
    ("instruments[0].kind", "bond", None),
    ("splits[0].status", "pending", None),
    (f"{PAID}.source", "broker", None),
    (f"{PAID}.status", "paid", None),
    (f"{PAID}.unit_check", "odd", None),
    ("alerts[0].kind", "volume", None),
    ("alerts[0].direction", "up", None),
    ("alerts[0].after_fire", "repeat", None),
    ("alerts[0].status", "waiting", None),
    ("notifiers[0].kind", "pigeon", None),
    ("settings.theme", "sepia", None),
    ("settings.hidden_sections", ["pins", "news"], "settings.hidden_sections[1]"),
    ("settings.alert_defaults.after_fire", "repeat", None),
    # A currency that is no major unit.
    (f"{TRADE}.fee_currency", "GBp", None),
    (f"{TRADE}.paid_currency", "GBX", None),
    (f"{TRADE}.paid_currency", "eur", None),
    (f"{TRADE}.paid_currency", "ZZZ", None),
    (f"{TRADE}.paid_currency", None, None),
    ("instruments[0].quote_currency", "GBp", None),
    (f"{PAID}.currency", "GBp", None),
    (f"{PAID}.received_currency", "pounds", None),
    ("settings.display_currency", "GBp", None),
    # A day or a moment that is none.
    (f"{TRADE}.trade_date", "2026-02-30", None),
    (f"{TRADE}.trade_date", "20260105", None),
    (f"{TRADE}.trade_date", "2026-W02-1", None),
    (f"{TRADE}.trade_date", "5 January 2026", None),
    (f"{TRADE}.trade_date", "2026-01-05T00:00:00+00:00", None),
    (f"{TRADE}.trade_date", 20260105, None),
    (f"{PAID}.ex_date", None, None),
    (f"{PAID}.pay_date", "soon", None),
    ("splits[0].ex_date", "2025-6-2", None),
    ("exported_at", "2026-03-04T14:40:00", None),
    ("exported_at", "2026-03-04", None),
    ("exported_at", "yesterday", None),
    ("exported_at", None, None),
    ("exported_at", "0001-01-01T00:00:00+14:00", None),
    (f"{PAID}.created_at", "2026-03-12 12:00", None),
    ("alerts[0].last_fired_at", "2026-03-03T09:30:00", None),
    ("alerts[0].target_typed_at", None, None),
    # A value of another type than the export writes.
    ("settings", [], None),
    ("settings.up_is_red", 1, None),
    ("settings.up_is_red", "true", None),
    ("settings.hidden_exchanges", "XLON", None),
    ("settings.hidden_exchanges", ["XLON", ""], "settings.hidden_exchanges[1]"),
    ("settings.hidden_exchanges", [7], "settings.hidden_exchanges[0]"),
    ("settings.time_zone", "Mars/Olympus", None),
    ("settings.time_zone", 1, None),
    ("settings.alert_defaults", None, None),
    ("settings.alert_defaults.cooldown_minutes", "60", None),
    ("settings.alert_defaults.cooldown_minutes", True, None),
    ("settings.alert_defaults.cooldown_minutes", 10081, None),
    ("settings.alert_defaults.rearm_margin_pct", "50.01", None),
    ("settings.provider_switches", [], None),
    ("settings.provider_switches", {SECOND: "off"}, None),
    ("settings.provider_chains", [], None),
    (
        "settings.provider_chains",
        {"default": {"quote": MAIN}},
        "settings.provider_chains.default.quote",
    ),
    (
        "settings.provider_chains",
        {"default": {"quote": [7]}},
        "settings.provider_chains.default.quote[0]",
    ),
    (
        "settings.provider_chains",
        {"default": {"gossip": [MAIN]}},
        "settings.provider_chains.default",
    ),
    ("settings.provider_chains", {"per_kind": {"bond": {}}}, "settings.provider_chains.per_kind"),
    ("settings.provider_chains", {"sometimes": {}}, "settings.provider_chains"),
    ("settings.provider_chains", {"trades": {}}, "settings.provider_chains.trades"),
    ("instruments", {}, None),
    ("instruments[0]", "ZZZE", None),
    ("instruments[0].ref", 0, None),
    ("instruments[0].ref", "1", None),
    ("instruments[0].ref", True, None),
    ("instruments[0].ticker", "", None),
    ("instruments[0].ticker", None, None),
    ("instruments[0].name", None, None),
    ("instruments[0].canonical_id", "", None),
    ("instruments[0].mic", 7, None),
    ("instruments[0].quote_unit_scale", 0, None),
    ("instruments[0].quote_unit_scale", "100", None),
    ("instruments[0].symbols", [], None),
    ("instruments[0].symbols", {MAIN: "ZZZE"}, None),
    (
        "instruments[0].symbols",
        {MAIN: {"symbol": "ZZZE"}},
        "instruments[0].symbols.exchange_code",
    ),
    ("instruments[0].symbols", {MAIN: {"exchange_code": None}}, "instruments[0].symbols.symbol"),
    ("instruments[0].symbols", {MAIN: {"symbol": "", "exchange_code": None}}, None),
    ("instruments[0].symbols", {MAIN: {"symbol": "ZZZE", "exchange_code": 7}}, None),
    ("instruments[0].symbols", {MAIN: {"symbol": "Z", "exchange_code": None, "extra": 1}}, None),
    ("instruments[0].symbols", {"": {"symbol": "ZZZE", "exchange_code": None}}, None),
    ("portfolios", None, None),
    ("portfolios[0].name", "", None),
    ("portfolios[0].name", 7, None),
    ("portfolios[0].note", None, None),
    ("portfolios[0].sort_order", "0", None),
    ("portfolios[0].trades", {}, None),
    (f"{TRADE}.note", None, None),
    ("splits[0].ratio_to", 0, None),
    ("splits[0].ratio_from", -1, None),
    ("splits[0].ratio_to", "2", None),
    ("splits[0].source", "", None),
    ("watchlists[0].name", "", None),
    ("watchlists[0].items", None, None),
    ("watchlists[0].items[0].note", None, None),
    ("pins", 1, None),
    ("alerts[0].armed", "no", None),
    ("alerts[0].armed", 0, None),
    ("alerts[0].armed", None, None),
    ("alerts[0].cooldown_minutes", "60", None),
    ("alerts[0].note", None, None),
    ("alerts[0].portfolio", 1, None),
    ("notifiers", {}, None),
    ("notifiers[0].enabled", "yes", None),
    ("notifiers[0].name", None, None),
    ("revision", 8, None),
]


@pytest.mark.parametrize(("path", "value", "said"), WRONG, ids=lambda one: str(one)[:60])
def test_a_file_that_is_wrong_anywhere_is_refused_with_its_place(
    session: Session, settings: Settings, path: str, value: Any, said: str | None
) -> None:
    data = _file(session, settings)
    assert _read(data)
    _put(data, path, value)
    refused = _refusal(data)
    assert refused.where == (said or path)
    assert refused.message
    assert str(refused) == refused.message


@pytest.mark.parametrize(
    "text",
    [
        "0.1",
        "50.0",
        "5e1",
        "5E+1",
        "-0.0",
        "NaN",
        "Infinity",
        "-Infinity",
        "1" * 19,
        "1" * 5000,
    ],
)
def test_a_number_that_may_have_lost_digits_is_refused_where_it_is(
    session: Session, settings: Settings, text: str
) -> None:
    """A float price of 0.1, and every other way a number is written that is no whole
    number: none is ever made into a float, and each is refused with its place."""
    written = _as_written(_file(session, settings)).decode()
    assert written.count('"price": "50"') == 1
    with pytest.raises(ImportRefused) as refused:
        plan_from_file(written.replace('"price": "50"', f'"price": {text}').encode())
    assert refused.value.where == f"{TRADE}.price"
    # The same where a whole number is read.
    with pytest.raises(ImportRefused) as refused:
        plan_from_file(
            written.replace('"cooldown_minutes": 90', f'"cooldown_minutes": {text}').encode()
        )
    assert refused.value.where == "settings.alert_defaults.cooldown_minutes"


def test_no_float_is_made_of_a_number_in_the_file() -> None:
    read: Any = parse_export(b'{"a": 0.1, "b": [1e3, NaN, -Infinity], "c": 12, "d": -3}')
    assert not [one for one in (read["a"], *read["b"]) if isinstance(one, float)]
    assert (read["c"], read["d"]) == (12, -3)


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"   ",
        b"date,side\r\n2026-01-05,buy\r\n",
        b'{"stocker_export": 1',
        b'{"stocker_export": 1} and more',
        b"\xff\xfe{}",
        b"SQLite format 3\x00",
        b"[]",
        b"[1]",
        b"null",
        b"1",
        b'"stocker_export"',
        b"{}",
        b'{"stocker": 1}',
        b"0.5",
    ],
)
def test_what_is_no_export_is_refused_as_a_whole(raw: bytes) -> None:
    with pytest.raises(ImportRefused) as refused:
        plan_from_file(raw)
    assert refused.value.where == ""
    assert "not" in refused.value.message


@pytest.mark.parametrize("opening", ["[", '{"a":'])
def test_ten_megabytes_of_nesting_are_refused(opening: str) -> None:
    raw = (opening * (10 * 1024 * 1024 // len(opening))).encode()
    with pytest.raises(ImportRefused) as refused:
        plan_from_file(raw)
    assert refused.value.where == ""
    # Nested deep inside a file that is otherwise an export, too.
    deep = b'{"stocker_export": 1, "settings": ' + b"[" * 200_000 + b"]" * 200_000 + b"}"
    with pytest.raises(ImportRefused):
        plan_from_file(deep)


def test_a_key_written_twice_is_refused(session: Session, settings: Settings) -> None:
    written = _as_written(_file(session, settings)).decode()
    # The second would silently take the place of the first.
    twice = written.replace('"side": "sell"', '"side": "buy", "side": "sell"')
    assert twice != written
    with pytest.raises(ImportRefused) as refused:
        plan_from_file(twice.encode())
    assert refused.value.where == "portfolios[0].trades[2]"
    with pytest.raises(ImportRefused) as refused:
        plan_from_file(b'{"stocker_export": 1, "stocker_export": 1}')
    assert refused.value.where == ""


@pytest.mark.parametrize(
    ("whole", "half", "where"),
    [
        ('"note": "sell?"', '"note": "\\ud83d"', "alerts[0].note"),
        ('"name": "Made-up plc"', '"name": "Made-up \\udc00 plc"', "instruments[0].name"),
        (f'"{MAIN}": {{', '"\\ud83d": {', "instruments[0].symbols"),
    ],
)
def test_text_that_cannot_be_stored_is_refused(
    session: Session, settings: Settings, whole: str, half: str, where: str
) -> None:
    """JSON can spell half of a character. Stored, it would fail the write half way."""
    written = _as_written(_file(session, settings)).decode()
    assert written.count(whole) == 1
    with pytest.raises(ImportRefused) as refused:
        plan_from_file(written.replace(whole, half).encode())
    assert refused.value.where == where
    # A whole character spelled in its two halves is a character.
    paired = written.replace('"note": "sell?"', '"note": "\\ud83d\\ude00"')
    assert plan_from_file(paired.encode()).alerts[0].note == "\U0001f600"


def test_a_file_that_begins_with_a_mark_is_read(session: Session, settings: Settings) -> None:
    written = _as_written(_file(session, settings))
    assert plan_from_file(b"\xef\xbb\xbf" + written) == plan_from_file(written)


def _dictionaries(value: Any, where: str = "") -> list[tuple[str, dict[str, Any]]]:
    """Every dictionary of a file whose keys the export chose, with its place."""
    found: list[tuple[str, dict[str, Any]]] = []
    if isinstance(value, dict):
        named_by_the_file = where.endswith(
            (".provider_chains", ".provider_switches", ".symbols", "provider_keys")
        )
        if not named_by_the_file:
            found.append((where, value))
        for key, one in value.items():
            if named_by_the_file:
                continue
            inside = f"{where}.{key}" if where else key
            found += _dictionaries(one, inside)
    elif isinstance(value, list):
        for index, one in enumerate(value):
            found += _dictionaries(one, f"{where}[{index}]")
    return found


def test_every_key_the_export_writes_has_to_be_there_and_no_other(
    session: Session, settings: Settings
) -> None:
    """The reader takes exactly the keys the export writes, at every level: a key added
    to one and not the other fails here."""
    data = _file(session, settings)
    places = _dictionaries(data)
    assert {"", "settings", "settings.alert_defaults", "instruments[0]", TRADE, PAID} <= {
        where for where, _ in places
    }
    checked = 0
    for where, _ in places:
        at_top = where == ""
        for key in list(_get(data, where)):
            optional = (at_top and key == "provider_keys") or (
                where.startswith("notifiers[") and key == "address"
            )
            broken = copy.deepcopy(data)
            del _get(broken, where)[key]
            if optional:
                assert _read(broken)
                continue
            if at_top and key == "stocker_export":
                assert _refusal(broken).where == ""
                continue
            assert _refusal(broken).where == (key if at_top else f"{where}.{key}"), (where, key)
            checked += 1
        # A key that is no word of stocker's is refused, and not repeated.
        broken = copy.deepcopy(data)
        _get(broken, where)["extra"] = None
        assert _refusal(broken).where == where
        # One that is a word of stocker's, out of its place, is named.
        for word in ("stocker_export", "access_password_hash", "address", "instrument"):
            if word in _get(data, where) or (word == "address" and "kind" in _get(data, where)):
                continue
            broken = copy.deepcopy(data)
            _get(broken, where)[word] = None
            assert _refusal(broken).where == (word if at_top else f"{where}.{word}")
    assert checked > 90


def _get(data: dict[str, Any], where: str) -> Any:
    at: Any = data
    for step in _steps(where) if where else []:
        at = at[step]
    return at


def test_the_stored_hash_cannot_be_set_from_a_file(session: Session, settings: Settings) -> None:
    data = _file(session, settings)
    data["settings"]["access_password_hash"] = "scrypt:16384:8:1:bWFkZXVw:bWFkZXVwbWFkZXVw"
    refused = _refusal(data)
    assert refused.where == "settings.access_password_hash"
    # Nor anything else stocker stores by itself.
    for key in export.LEFT_OUT:
        data = _file_again(data, key)
        assert _refusal(data).where == f"settings.{key}"
    # And a token is no part of a file.
    data["settings"].pop(next(iter(export.LEFT_OUT & set(data["settings"]))))
    data["tokens"] = []
    assert _refusal(data).where == ""
    assert "a key here that stocker does not know" in _refusal(data).message


def _file_again(data: dict[str, Any], key: str) -> dict[str, Any]:
    again = copy.deepcopy(data)
    for left_out in export.LEFT_OUT | {"access_password_hash"}:
        again["settings"].pop(left_out, None)
    again["settings"][key] = True
    return again


@pytest.mark.parametrize(
    ("change", "where"),
    [
        (lambda d: d["instruments"].append({**d["instruments"][0]}), "instruments[1].ref"),
        (
            lambda d: d["instruments"].append({**d["instruments"][0], "ref": 2}),
            "instruments[1].canonical_id",
        ),
        (
            lambda d: d["instruments"].append(
                {**d["instruments"][0], "ref": 2, "canonical_id": None}
            ),
            "instruments[1].symbols",
        ),
        (
            lambda d: d["portfolios"].append({**d["portfolios"][0], "name": " isa "}),
            "portfolios[1].name",
        ),
        (
            lambda d: d["portfolios"][0]["dividends"].append(
                {**d["portfolios"][0]["dividends"][0], "per_share": "0.30"}
            ),
            "portfolios[0].dividends[1].ex_date",
        ),
        (lambda d: d["splits"].append({**d["splits"][0], "ratio_to": 3}), "splits[1].ex_date"),
        (
            lambda d: d["watchlists"].append({**d["watchlists"][0], "name": "MAYBE"}),
            "watchlists[1].name",
        ),
        (
            lambda d: d["watchlists"][0]["items"].append({"instrument": 1, "note": ""}),
            "watchlists[0].items[1].instrument",
        ),
        (lambda d: d["pins"].append(1), "pins[1]"),
    ],
)
def test_what_can_be_in_a_file_once_is_refused_twice(
    session: Session, settings: Settings, change: Change, where: str
) -> None:
    data = _file(session, settings)
    change(data)
    assert _refusal(data).where == where


def test_two_stocks_without_a_canonical_id_are_two_stocks(
    session: Session, settings: Settings
) -> None:
    data = _file(session, settings)
    data["instruments"][0]["canonical_id"] = None
    data["instruments"].append({**data["instruments"][0], "ref": 2, "symbols": {}})
    assert len(_read(data).instruments) == 2


# --- no refusal repeats a secret ----------------------------------------------------------


def _said(refused: ImportRefused) -> str:
    return " | ".join([refused.message, refused.where, str(refused), repr(refused)])


@pytest.mark.parametrize(
    "change",
    [
        # A place that is wrong beside its address.
        lambda d: d["notifiers"][0].update(kind="pigeon"),
        lambda d: d["notifiers"][0].update(enabled=WEBHOOK),
        lambda d: d["notifiers"][0].update(name=None),
        # An address where a key should be, or where another value should be.
        lambda d: d["notifiers"][0].update({WEBHOOK: True}),
        lambda d: d["notifiers"][0].update({"webhook_address": WEBHOOK, "address": None}),
        lambda d: d["notifiers"][0].update(kind=WEBHOOK),
        lambda d: d["notifiers"][0].update(address=[WEBHOOK]),
        lambda d: d["notifiers"][0].update(address={"is": WEBHOOK}),
        lambda d: d.update(notifiers={"Home": WEBHOOK}),
        # A key of a source out of place.
        lambda d: d.update(provider_keys=[SOURCE_VALUE]),
        lambda d: d.update(provider_keys=SOURCE_VALUE),
        lambda d: d["provider_keys"].update({SOURCE_VALUE: 7}),
        lambda d: d["provider_keys"].update({MAIN: [SOURCE_VALUE]}),
        lambda d: d["provider_keys"].update({MAIN: {SOURCE_VALUE: SOURCE_VALUE}}),
        lambda d: d["provider_keys"].update({"": SOURCE_VALUE}),
        lambda d: d["settings"].update({SOURCE_VALUE: True}),
        lambda d: d["settings"]["provider_switches"].update({SOURCE_VALUE: "on"}),
        lambda d: d["settings"].update(provider_chains={SOURCE_VALUE: {}}),
        lambda d: d["settings"].update(provider_chains={"default": {SOURCE_VALUE: []}}),
        lambda d: d["settings"].update(provider_chains={"per_kind": {SOURCE_VALUE: {}}}),
        lambda d: d["settings"].update(provider_chains={"per_exchange": {WEBHOOK: {"gossip": []}}}),
        lambda d: d["instruments"][0]["symbols"].update({WEBHOOK: SOURCE_VALUE}),
        lambda d: d.update({WEBHOOK: SOURCE_VALUE}),
        # A value that is wrong anywhere else and is a secret.
        lambda d: d["portfolios"][0].update(cost_method=SOURCE_VALUE),
        lambda d: d["portfolios"][0]["trades"][0].update(quantity=SOURCE_VALUE),
        lambda d: d["portfolios"][0]["trades"][0].update(paid_currency=SOURCE_VALUE),
        lambda d: d["portfolios"][0]["trades"][0].update(trade_date=WEBHOOK),
        lambda d: d["alerts"][0].update(portfolio=WEBHOOK),
        lambda d: d["settings"].update(time_zone=WEBHOOK),
        lambda d: d.update(exported_at=SOURCE_VALUE),
        lambda d: d.update(stocker_export=SOURCE_VALUE),
    ],
)
def test_no_refusal_repeats_a_secret_from_the_file(
    session: Session, settings: Settings, change: Change
) -> None:
    data = _file(session, settings)
    change(data)
    said = _said(_refusal(data))
    assert WEBHOOK not in said
    assert SOURCE_VALUE not in said
    assert "hooks.example.net" not in said


def test_a_file_that_is_not_json_is_not_quoted_back() -> None:
    raw = ('{"stocker_export": 1, "notifiers": [{"address": "' + WEBHOOK + '"').encode()
    with pytest.raises(ImportRefused) as refused:
        plan_from_file(raw)
    assert WEBHOOK not in _said(refused.value)
    assert refused.value.__cause__ is None
    assert refused.value.__suppress_context__


def test_a_plan_does_not_print_its_secrets(session: Session, settings: Settings) -> None:
    plan = _read(_file(session, settings))
    assert plan.places[0].address == WEBHOOK
    for printed in (repr(plan), str(plan), repr(plan.places), repr(plan.keys)):
        assert WEBHOOK not in printed
        assert SOURCE_VALUE not in printed


# --- a file comes only into a stocker with nothing in it ----------------------------------


def _refused_here(session: Session) -> str:
    with pytest.raises(ImportRefused) as refused:
        refuse_unless_empty(session)
    assert refused.value.where == ""
    assert not stocker_is_empty(session)
    return refused.value.message


def test_a_new_stocker_is_empty(session: Session) -> None:
    assert stocker_is_empty(session)
    refuse_unless_empty(session)


def test_settings_a_key_and_a_place_do_not_stand_in_the_way(
    session: Session, settings: Settings
) -> None:
    """What the first steps leave behind without a portfolio: a file still comes in."""
    ensure_local_user(session)
    user_settings.set_display_currency(session, "EUR")
    user_settings.set_setup_done(session)
    provider_config.set_api_key(session, settings, MAIN, SOURCE_VALUE, MADE)
    _place(session, settings)
    # A stock that was only looked at, and its split, are nothing a person made.
    stored_split(session, instrument(session), date(2025, 6, 2), 1, 2)
    session.add(Setting(user_id=LOCAL_USER_ID, key="daily_sync_completed_at", value="x"))
    session.flush()
    assert not user_settings.setup_wanted(session)
    assert stocker_is_empty(session)
    refuse_unless_empty(session)


def test_the_wizards_portfolio_is_named_when_a_file_is_refused(session: Session) -> None:
    # Ruling 138.
    create_portfolio(session, "My portfolio", now=MADE)
    assert _refused_here(session) == (
        "This stocker already has a portfolio, My portfolio. A file comes only into a "
        "stocker with nothing in it: delete My portfolio on Holdings first."
    )


def test_a_stocker_with_one_trade_is_not_empty(session: Session) -> None:
    _h12(session)
    assert "already has a portfolio, ISA." in _refused_here(session)


def test_a_watchlist_a_pin_or_an_alert_is_named_when_it_is_in_the_way(session: Session) -> None:
    zzze = instrument(session, currency="EUR", ticker="ZZZE", mic="XETR")
    alerts.create_alert(session, NewAlert(zzze.id, "price", "rises_to", Decimal(76)), MADE)
    assert _refused_here(session) == (
        "This stocker already has an alert, on ZZZE. A file comes only into a stocker "
        "with nothing in it: delete the alert on Alerts first."
    )
    pins.add_pin(session, zzze.id)
    assert _refused_here(session) == (
        "This stocker already has a pinned stock, ZZZE. A file comes only into a "
        "stocker with nothing in it: unpin ZZZE on the Dashboard first."
    )
    create_watchlist(session, "Maybe", now=MADE)
    assert _refused_here(session) == (
        "This stocker already has a watchlist, Maybe. A file comes only into a stocker "
        "with nothing in it: delete Maybe on Watchlists first."
    )
    # The portfolio is named first of all.
    create_portfolio(session, "ISA", now=MADE)
    assert "a portfolio, ISA." in _refused_here(session)


def test_reading_whether_it_is_empty_writes_nothing(session: Session) -> None:
    create_portfolio(session, "ISA", now=MADE)
    session.flush()
    assert not session.new and not session.dirty
    _refused_here(session)
    assert not session.new and not session.dirty and not session.deleted


def test_reading_a_plan_takes_no_database() -> None:
    """``read_plan`` and ``parse_export`` are given no session: they cannot write."""
    for reads in (read_plan, parse_export, plan_from_file):
        assert "session" not in reads.__code__.co_varnames
