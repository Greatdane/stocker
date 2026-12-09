"""Taking your data out: everything a person made as JSON, and the trades as CSV."""

import csv
import io
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from money_data import instrument, portfolio, stored_split, trade
from sqlalchemy import text
from sqlalchemy.orm import Session
from stored_data import MAIN, SECOND

from stocker.config import Settings
from stocker.db.models import (
    DividendEntry,
    FxRateRow,
    Instrument,
    Notifier,
    PriceBar,
    PriceSeries,
    ProviderSetting,
    QuoteCache,
    Setting,
)
from stocker.db.session import LOCAL_USER_ID, ensure_local_user
from stocker.domain.lots import in_order
from stocker.scheduler import jobs
from stocker.secrets import seal
from stocker.services import (
    access,
    alerts,
    dividends,
    export,
    pins,
    provider_config,
    user_settings,
    watchlists,
)
from stocker.services.alerts import NewAlert
from stocker.services.export import CSV_COLUMNS, as_text_cell, export_data, trades_csv
from stocker.services.trades import as_trade
from stocker.services.user_settings import AlertDefaults

# H19's clock.
NOW = datetime(2026, 3, 4, 14, 40, tzinfo=UTC)
MADE = datetime(2026, 3, 12, 12, 0, tzinfo=UTC)
FIRED = datetime(2026, 3, 3, 9, 30, tzinfo=UTC)
# Made up, and plainly so: no service hands out an address or a key like these.
WEBHOOK = "https://hooks.example.net/made-up-path"
SOURCE_VALUE = "madeupmadeup5678"
FROM_OUTSIDE = "madeupfromoutside1234"
STORED_HASH = "scrypt:16384:8:1:bWFkZXVw:bWFkZXVwbWFkZXVw"
CHAINS = {"default": {"quote": [MAIN, SECOND]}}
# H22.
TINY = "0.000000000000000001"
THIRDS = "13.333333"


def _zzze(session: Session) -> Instrument:
    return instrument(session, currency="EUR", ticker="ZZZE", mic="XETR")


def _h12(session: Session) -> Instrument:
    """H12: buy 20 at 50 on 5 Jan, buy 20 at 70 on 2 Feb, sell 10 at 80 on 2 Mar, in ISA."""
    isa = portfolio(session, "ISA")
    zzze = _zzze(session)
    trade(session, isa, zzze, "buy", date(2026, 1, 5), 20, 50)
    trade(session, isa, zzze, "buy", date(2026, 2, 2), 20, 70)
    trade(session, isa, zzze, "sell", date(2026, 3, 2), 10, 80)
    return zzze


def _estimate(session: Session, portfolio_id: int, instrument_id: int, day: date) -> DividendEntry:
    """A dividend worked out from what a source reported, which nobody has looked at."""
    entry = DividendEntry(
        portfolio_id=portfolio_id,
        instrument_id=instrument_id,
        ex_date=day,
        pay_date=None,
        currency="EUR",
        per_share=Decimal("0.37"),
        shares_held=Decimal(40),
        gross_total=Decimal("14.80"),
        tax_withheld=Decimal(0),
        received_currency="EUR",
        received_total=Decimal("14.80"),
        source="auto",
        status="estimated",
        unit_check="ok",
        created_at=MADE,
        updated_at=MADE,
    )
    session.add(entry)
    session.flush()
    return entry


def _place(session: Session, settings: Settings, address: str = WEBHOOK) -> Notifier:
    ensure_local_user(session)
    place = Notifier(
        user_id=LOCAL_USER_ID, kind="webhook", name="Home", address_sealed=seal(address, settings)
    )
    session.add(place)
    session.flush()
    return place


def _one_of_everything(session: Session, settings: Settings) -> None:
    zzze = _h12(session)
    isa = 1
    user_settings.set_display_currency(session, "EUR")
    user_settings.set_count_dividends_in_gains(session, True)
    user_settings.set_theme(session, "dark")
    user_settings.set_up_is_red(session, True)
    user_settings.set_time_zone(session, "Europe/Berlin")
    user_settings.set_hidden_exchanges(session, ["xnys", "XLON"])
    user_settings.set_hide_sold_line(session, True)
    user_settings.set_section_shown(session, "pins", False)
    user_settings.set_show_paid_gain(session, True)
    user_settings.set_alert_defaults(session, AlertDefaults("keep", Decimal("2.50"), 90))
    session.add(Setting(user_id=LOCAL_USER_ID, key=provider_config.CHAINS_KEY, value=CHAINS))
    session.add(ProviderSetting(provider=SECOND, enabled=False, updated_at=MADE))
    provider_config.set_api_key(session, settings, MAIN, SOURCE_VALUE, MADE)
    dividends.add_manual(
        session,
        portfolio_id=isa,
        instrument_id=zzze.id,
        ex_date=date(2026, 2, 10),
        currency="EUR",
        per_share=Decimal("0.25"),
        shares_held=Decimal(40),
        received_total=Decimal("7.50"),
        tax_withheld=Decimal("2.50"),
        pay_date=date(2026, 2, 13),
        now=MADE,
    )
    _estimate(session, isa, zzze.id, date(2026, 2, 20))
    stored_split(session, zzze, date(2025, 6, 2), 1, 2)
    watched = watchlists.create_watchlist(session, "Maybe", now=MADE)
    watchlists.add_item(session, watched.id, zzze.id, "wait for the results", now=MADE)
    pins.add_pin(session, zzze.id)
    alert = alerts.create_alert(
        session,
        NewAlert(zzze.id, "price", "rises_to", Decimal("76.00"), after_fire="keep", note="sell?"),
        MADE,
    )
    alert.armed = False
    alert.last_fired_at = FIRED
    _place(session, settings)
    access.create_token(session, "Home script", MADE)
    access.start_session(session, MADE, 30)
    session.add(Setting(user_id=LOCAL_USER_ID, key=access.HASH_KEY, value=STORED_HASH))
    session.flush()


def _walk(value: Any) -> list[Any]:
    """Every value in what was exported, however deep, the keys of its dictionaries too."""
    if isinstance(value, dict):
        return [*value, *(leaf for one in value.values() for leaf in _walk(one))]
    if isinstance(value, list):
        return [leaf for one in value for leaf in _walk(one)]
    return [value]


def test_the_shape_of_an_export(session: Session, settings: Settings) -> None:
    _one_of_everything(session, settings)
    assert export_data(session, settings, with_secrets=True, now=NOW) == {
        "stocker_export": 1,
        "exported_at": "2026-03-04T14:40:00+00:00",
        "revision": "0008",
        "settings": {
            "display_currency": "EUR",
            "count_dividends_in_gains": True,
            "theme": "dark",
            "up_is_red": True,
            "time_zone": "Europe/Berlin",
            "hidden_exchanges": ["XLON", "XNYS"],
            "hide_sold_line": True,
            "hidden_sections": ["pins"],
            "show_paid_gain": True,
            "alert_defaults": {
                "after_fire": "keep",
                "rearm_margin_pct": "2.50",
                "cooldown_minutes": 90,
            },
            "provider_chains": CHAINS,
            "provider_switches": {SECOND: False},
        },
        "instruments": [
            {
                "ref": 1,
                "canonical_id": "XETR:ZZZE",
                "kind": "share",
                "mic": "XETR",
                "ticker": "ZZZE",
                "name": "Made-up plc",
                "quote_currency": "EUR",
                "quote_unit_scale": 1,
                "base_asset": None,
                "symbols": {MAIN: {"symbol": "ZZZE", "exchange_code": None}},
            }
        ],
        "portfolios": [
            {
                "name": "ISA",
                "cost_method": "fifo",
                "note": "",
                "sort_order": 0,
                "trades": [
                    {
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
                    }
                    for side, day, quantity, price in (
                        ("buy", "2026-01-05", "20", "50"),
                        ("buy", "2026-02-02", "20", "70"),
                        ("sell", "2026-03-02", "10", "80"),
                    )
                ],
                "dividends": [
                    {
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
                        "created_at": "2026-03-12T12:00:00+00:00",
                        "updated_at": "2026-03-12T12:00:00+00:00",
                    }
                ],
            }
        ],
        "splits": [
            {
                "instrument": 1,
                "ex_date": "2025-06-02",
                "ratio_from": 1,
                "ratio_to": 2,
                "source": MAIN,
                "status": "applied",
            }
        ],
        "watchlists": [
            {
                "name": "Maybe",
                "sort_order": 0,
                "items": [{"instrument": 1, "note": "wait for the results"}],
            }
        ],
        "pins": [1],
        "alerts": [
            {
                "instrument": 1,
                "kind": "price",
                "direction": "rises_to",
                "threshold": "76.00",
                "original_threshold": "76.00",
                "target_typed_at": "2026-03-12T12:00:00+00:00",
                "follow_pct": None,
                "portfolio": None,
                "after_fire": "keep",
                "rearm_margin_pct": "2",
                "cooldown_minutes": 60,
                "note": "sell?",
                "status": "active",
                "armed": False,
                "last_fired_at": "2026-03-03T09:30:00+00:00",
            }
        ],
        "notifiers": [{"kind": "webhook", "name": "Home", "enabled": True, "address": WEBHOOK}],
        "provider_keys": {MAIN: SOURCE_VALUE},
    }


def test_a_stocker_with_nothing_in_it_exports_its_defaults(
    session: Session, settings: Settings
) -> None:
    assert export_data(session, settings, with_secrets=False, now=NOW) == {
        "stocker_export": 1,
        "exported_at": "2026-03-04T14:40:00+00:00",
        "revision": "0008",
        "settings": {
            "display_currency": "USD",
            "count_dividends_in_gains": False,
            "theme": "light",
            "up_is_red": False,
            "time_zone": "UTC",
            "hidden_exchanges": [],
            "hide_sold_line": False,
            "hidden_sections": [],
            "show_paid_gain": False,
            "alert_defaults": {
                "after_fire": "spend",
                "rearm_margin_pct": "2",
                "cooldown_minutes": 60,
            },
            "provider_chains": None,
            "provider_switches": {},
        },
        "instruments": [],
        "portfolios": [],
        "splits": [],
        "watchlists": [],
        "pins": [],
        "alerts": [],
        "notifiers": [],
    }


def test_the_revision_is_read_from_the_database(session: Session, settings: Settings) -> None:
    # Ruling 164: what alembic_version holds, not a number written in the code.
    session.execute(text("UPDATE alembic_version SET version_num = '0099'"))
    assert export_data(session, settings, with_secrets=False, now=NOW)["revision"] == "0099"


def test_no_number_is_a_number(session: Session, settings: Settings) -> None:
    _one_of_everything(session, settings)
    coin = instrument(session, kind="crypto", ticker="ZZZC")
    trade(session, portfolio(session, "Coins"), coin, "buy", date(2026, 3, 1), TINY, THIRDS)
    for with_secrets in (False, True):
        data = export_data(session, settings, with_secrets=with_secrets, now=NOW)
        leaves = _walk(data)
        # A bool is an int to Python, and neither is a float.
        assert not [leaf for leaf in leaves if isinstance(leaf, float | Decimal)]
        # It is written as JSON as it stands, and read back the same.
        assert json.loads(json.dumps(data)) == data
        # H22: the same digits, as strings.
        [h22] = data["portfolios"][0]["trades"]
        assert data["portfolios"][0]["name"] == "Coins"
        assert (h22["quantity"], h22["price"]) == (TINY, THIRDS)
        assert "E-" not in json.dumps(data) and "e-" not in json.dumps(data["portfolios"])


def test_a_number_stored_with_an_exponent_is_written_in_plain_digits(
    session: Session, settings: Settings
) -> None:
    zzze = _h12(session)
    alert = alerts.create_alert(
        session, NewAlert(zzze.id, "price", "rises_to", Decimal("1E+2")), MADE
    )
    assert alert.threshold == Decimal("1E+2")
    data = export_data(session, settings, with_secrets=False, now=NOW)
    assert data["alerts"][0]["threshold"] == "100"


def test_secrets_are_there_only_when_asked(session: Session, settings: Settings) -> None:
    _one_of_everything(session, settings)
    without = export_data(session, settings, with_secrets=False, now=NOW)
    assert without["notifiers"] == [{"kind": "webhook", "name": "Home", "enabled": True}]
    assert "provider_keys" not in without
    # In the bytes of the file, not only in what it parses to.
    written = json.dumps(without)
    assert "hooks.example.net" not in written
    assert "made-up-path" not in written
    assert SOURCE_VALUE not in written
    assert SOURCE_VALUE[-4:] not in written

    asked = export_data(session, settings, with_secrets=True, now=NOW)
    assert asked["notifiers"][0]["address"] == WEBHOOK
    assert asked["provider_keys"] == {MAIN: SOURCE_VALUE}
    # Everything else is the same file.
    del asked["provider_keys"]
    del asked["notifiers"][0]["address"]
    assert asked == without


def test_a_sealed_secret_is_exported_as_it_was_typed(session: Session, tmp_path: Any) -> None:
    sealing = Settings(data_dir=tmp_path / "data", provider="fake", secret_key="made up phrase")
    _place(session, sealing)
    provider_config.set_api_key(session, sealing, MAIN, SOURCE_VALUE, MADE)
    asked = export_data(session, sealing, with_secrets=True, now=NOW)
    assert asked["notifiers"][0]["address"] == WEBHOOK
    assert asked["provider_keys"] == {MAIN: SOURCE_VALUE}
    assert "fernet:" not in json.dumps(asked)
    without = json.dumps(export_data(session, sealing, with_secrets=False, now=NOW))
    assert "fernet:" not in without
    assert "address" not in without


def test_a_key_from_the_environment_is_never_exported(
    session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ruling 139.
    monkeypatch.setenv(provider_config.api_key_variable(SECOND), FROM_OUTSIDE)
    assert provider_config.key_origin(session, settings, SECOND) == "environment"
    assert provider_config.api_key(session, settings, SECOND) == FROM_OUTSIDE
    for with_secrets in (False, True):
        data = export_data(session, settings, with_secrets=with_secrets, now=NOW)
        assert FROM_OUTSIDE not in json.dumps(data)
        assert SECOND not in data.get("provider_keys", {})
    # Nor beside a saved one of another source, nor under a switch that was set.
    provider_config.set_api_key(session, settings, MAIN, SOURCE_VALUE, MADE)
    session.add(ProviderSetting(provider=SECOND, enabled=True, updated_at=MADE))
    session.flush()
    data = export_data(session, settings, with_secrets=True, now=NOW)
    assert data["provider_keys"] == {MAIN: SOURCE_VALUE}
    assert FROM_OUTSIDE not in json.dumps(data)


def test_the_stored_hash_is_never_exported(session: Session, settings: Settings) -> None:
    _one_of_everything(session, settings)
    made = access.create_token(session, "Another script", MADE)
    signed_in = access.start_session(session, MADE, 30)
    hashes = [
        *session.scalars(text("SELECT token_hash FROM api_tokens")),
        *session.scalars(text("SELECT token_hash FROM sessions")),
    ]
    assert len(hashes) == 4
    for with_secrets in (False, True):
        data = export_data(session, settings, with_secrets=with_secrets, now=NOW)
        written = json.dumps(data)
        assert STORED_HASH not in written
        assert "scrypt" not in written
        assert access.HASH_KEY not in written
        assert access.HASH_KEY not in data["settings"]
        for one in hashes:
            assert one not in written
        # Nor a token as it was shown once, nor what a browser holds.
        for shown in _walk([made, signed_in]):
            if isinstance(shown, str) and len(shown) > 20:
                assert shown not in written
        assert "Home script" not in written
        assert "tokens" not in written
        assert "sessions" not in written


def _key_constants(module: Any) -> dict[str, str]:
    return {
        name: value
        for name, value in vars(module).items()
        if name.endswith("_KEY") and isinstance(value, str)
    }


def test_every_settings_key_is_exported_or_named_as_left_out() -> None:
    # Every key a ``settings`` row is stored under, wherever it is named.
    known = {
        **_key_constants(user_settings),
        **_key_constants(provider_config),
        **_key_constants(access),
        **_key_constants(jobs),
    }
    assert {"THEME_KEY", "CHAINS_KEY", "HASH_KEY", "SETUP_DONE_KEY"} <= set(known)
    exported, left_out = set(export.SETTINGS_KEYS), set(export.LEFT_OUT)
    assert not exported & left_out
    for name, key in known.items():
        assert key in exported | left_out, f"{name} is neither exported nor named as left out"
    assert exported | left_out == set(known.values())
    assert {access.HASH_KEY, user_settings.SETUP_DONE_KEY} <= left_out


def test_the_settings_exported_are_the_list_and_nothing_read_whole(
    session: Session, settings: Settings
) -> None:
    ensure_local_user(session)
    session.add(Setting(user_id=LOCAL_USER_ID, key="made_up_later", value="kept in"))
    session.add(Setting(user_id=LOCAL_USER_ID, key=user_settings.SETUP_DONE_KEY, value=True))
    session.add(Setting(user_id=LOCAL_USER_ID, key=jobs.DAILY_STARTED_KEY, value="2026-03-04"))
    session.flush()
    data = export_data(session, settings, with_secrets=True, now=NOW)
    assert set(data["settings"]) == {*export.SETTINGS_KEYS, "provider_switches"}
    assert "kept in" not in json.dumps(data)


def test_a_stored_setting_of_the_wrong_shape_is_exported_as_its_default(
    session: Session, settings: Settings
) -> None:
    ensure_local_user(session)
    session.add(Setting(user_id=LOCAL_USER_ID, key=user_settings.THEME_KEY, value={"a": 1}))
    session.add(Setting(user_id=LOCAL_USER_ID, key=provider_config.CHAINS_KEY, value=[1, 2]))
    session.flush()
    data = export_data(session, settings, with_secrets=False, now=NOW)
    assert data["settings"]["theme"] == "light"
    assert data["settings"]["provider_chains"] is None


def test_nothing_a_source_supplied_is_in_it(session: Session, settings: Settings) -> None:
    _one_of_everything(session, settings)
    zzze = 1
    day = datetime(2026, 3, 3, tzinfo=UTC)
    session.add(
        PriceSeries(
            instrument_id=zzze,
            interval="1d",
            adjusted_through=date(2026, 3, 3),
            provider=MAIN,
            fetched_at=MADE,
        )
    )
    session.add(
        PriceBar(
            instrument_id=zzze,
            interval="1d",
            ts=day,
            open=Decimal("81.11"),
            high=Decimal("83.33"),
            low=Decimal("79.99"),
            close=Decimal("82.22"),
            volume=123457,
        )
    )
    session.add(
        FxRateRow(
            base="EUR",
            quote="USD",
            kind="daily",
            on_date=date(2026, 3, 3),
            rate_date=date(2026, 3, 3),
            rate=Decimal("1.087654"),
            provider=MAIN,
            fetched_at=MADE,
        )
    )
    session.add(
        QuoteCache(
            instrument_id=zzze,
            price=Decimal("84.44"),
            currency="EUR",
            prev_close=Decimal("85.55"),
            as_of=MADE,
            provider=MAIN,
            fetched_at=MADE,
        )
    )
    # A stock that was only looked at: a source described it, and nobody made anything of it.
    instrument(session, ticker="ZZZLOOKED")
    session.flush()
    for with_secrets in (False, True):
        data = export_data(session, settings, with_secrets=with_secrets, now=NOW)
        written = json.dumps(data)
        for supplied in ("81.11", "83.33", "79.99", "82.22", "123457", "1.087654", "84.44"):
            assert supplied not in written, supplied
        assert "85.55" not in written
        assert "ZZZLOOKED" not in written
        # The estimate of a dividend a source reported is the source's too.
        assert "14.80" not in written
        assert "0.37" not in written
        assert set(data) - {"provider_keys"} == {
            "stocker_export",
            "exported_at",
            "revision",
            "settings",
            "instruments",
            "portfolios",
            "splits",
            "watchlists",
            "pins",
            "alerts",
            "notifiers",
        }


def test_an_untouched_estimate_is_left_out_and_a_confirmed_dividend_is_kept(
    session: Session, settings: Settings
) -> None:
    zzze = _h12(session)
    untouched = _estimate(session, 1, zzze.id, date(2026, 2, 3))
    confirmed = _estimate(session, 1, zzze.id, date(2026, 2, 10))
    ignored = _estimate(session, 1, zzze.id, date(2026, 2, 17))
    restored = _estimate(session, 1, zzze.id, date(2026, 2, 24))
    later = datetime(2026, 3, 13, 8, 0, tzinfo=UTC)
    dividends.confirm(session, confirmed.id, received_total=Decimal("12.34"), now=later)
    dividends.ignore(session, ignored.id, now=later)
    dividends.ignore(session, restored.id, now=later)
    # Restored, it is an estimate again, which the next refresh works out afresh.
    dividends.restore(session, restored.id, now=later)
    assert (untouched.status, restored.status) == ("estimated", "estimated")

    [isa] = export_data(session, settings, with_secrets=False, now=NOW)["portfolios"]
    assert [(one["ex_date"], one["source"], one["status"]) for one in isa["dividends"]] == [
        ("2026-02-10", "auto", "confirmed"),
        ("2026-02-17", "auto", "ignored"),
    ]
    kept = isa["dividends"][0]
    assert kept["received_total"] == "12.34"
    assert kept["unit_check"] == "ok"
    assert kept["created_at"] == "2026-03-12T12:00:00+00:00"
    assert kept["updated_at"] == "2026-03-13T08:00:00+00:00"
    # Every column of the row but its ids.
    columns = {column.name for column in DividendEntry.__table__.columns}
    assert set(kept) == (columns - {"id", "portfolio_id", "instrument_id"}) | {"instrument"}


def test_an_address_that_cannot_be_unsealed_is_counted_not_fatal(
    session: Session, tmp_path: Any
) -> None:
    sealing = Settings(data_dir=tmp_path / "data", provider="fake", secret_key="made up phrase")
    other = sealing.model_copy(update={"secret_key": "another made up phrase"})
    _place(session, sealing)
    session.add(
        Notifier(
            user_id=LOCAL_USER_ID,
            kind="apprise",
            name="Phone",
            address_sealed=seal("ntfy://example.net/made-up-topic", other),
        )
    )
    provider_config.set_api_key(session, other, MAIN, SOURCE_VALUE, MADE)
    provider_config.set_api_key(session, sealing, SECOND, FROM_OUTSIDE, MADE)
    session.flush()

    data = export_data(session, sealing, with_secrets=True, now=NOW)
    assert data["notifiers"] == [
        {"kind": "webhook", "name": "Home", "enabled": True, "address": WEBHOOK},
        # Still a place, with no address to send to.
        {"kind": "apprise", "name": "Phone", "enabled": True},
    ]
    assert data["provider_keys"] == {SECOND: FROM_OUTSIDE}
    assert "fernet:" not in json.dumps(data)
    assert export.unreadable(session, sealing) == export.Unreadable(places=1, keys=1)
    # With no secret key at all, none of the four can be read.
    plain = sealing.model_copy(update={"secret_key": None})
    assert export.unreadable(session, plain) == export.Unreadable(places=2, keys=2)
    bare = export_data(session, plain, with_secrets=True, now=NOW)
    assert all("address" not in one for one in bare["notifiers"])
    assert bare["provider_keys"] == {}


def test_an_alert_is_exported_with_its_present_target_and_its_portfolio_by_name(
    session: Session, settings: Settings
) -> None:
    zzze = _h12(session)
    typed = alerts.create_alert(session, NewAlert(zzze.id, "price", "falls_to", Decimal(40)), MADE)
    # As a split leaves it: the target of today, not the one that was typed.
    typed.threshold = Decimal(20)
    typed.status = "fired"
    alerts.create_alert(
        session,
        NewAlert(
            zzze.id,
            "pct_cost",
            "rises_to",
            Decimal("76.00"),
            follow_pct=Decimal(20),
            portfolio_id=1,
        ),
        MADE,
    )
    session.flush()
    first, second = export_data(session, settings, with_secrets=False, now=NOW)["alerts"]
    assert (first["threshold"], first["status"], first["portfolio"]) == ("20", "fired", None)
    assert first["last_fired_at"] is None
    assert first["armed"] is True
    assert (second["kind"], second["follow_pct"], second["portfolio"]) == ("pct_cost", "20", "ISA")
    # Ruling 176: what was typed and when, so that a split worked into the target can
    # be taken out again by the stocker the file is brought into.
    assert (first["original_threshold"], first["target_typed_at"]) == (
        "40",
        "2026-03-12T12:00:00+00:00",
    )
    assert second["original_threshold"] == "76.00"


def test_trades_are_listed_by_day_with_a_days_sells_last(
    session: Session, settings: Settings
) -> None:
    # The order a file is brought in by (ruling 132), so that a second export is the first.
    isa = portfolio(session, "ISA")
    zzze = _zzze(session)
    trade(session, isa, zzze, "buy", date(2026, 1, 5), 20, 50)
    trade(session, isa, zzze, "sell", date(2026, 1, 9), 5, 60)
    trade(session, isa, zzze, "buy", date(2026, 1, 9), 1, 61)
    [only] = export_data(session, settings, with_secrets=False, now=NOW)["portfolios"]
    assert [(one["trade_date"], one["side"], one["price"]) for one in only["trades"]] == [
        ("2026-01-05", "buy", "50"),
        ("2026-01-09", "buy", "61"),
        ("2026-01-09", "sell", "60"),
    ]


def test_trades_are_listed_in_the_order_a_position_is_built_in(
    session: Session, settings: Settings
) -> None:
    # The export says the order in SQL; ``lots.in_order`` is where it is said for the
    # maths. Buys, sells and a "Received" on shared days, stored out of order: each
    # has a price of its own to be known by.
    isa = portfolio(session, "ISA")
    zzze = _zzze(session)
    rows = [
        trade(session, isa, zzze, side, date(2026, 1, day), quantity, price)
        for side, day, quantity, price in (
            ("buy", 9, 20, 50),
            ("buy", 5, 20, 51),
            ("sell", 9, 5, 52),
            ("buy", 9, 1, 53),
            ("sell", 5, 2, 54),
            ("received", 9, 3, 55),
            ("sell", 9, 4, 56),
            ("received", 5, 1, 57),
            ("sell", 12, 1, 58),
            ("buy", 12, 1, 59),
        )
    ]
    [only] = export_data(session, settings, with_secrets=False, now=NOW)["portfolios"]
    built = in_order([as_trade(row) for row in rows])
    assert [Decimal(one["price"]) for one in only["trades"]] == [one.price for one in built]
    assert [one.price for one in built] == [51, 57, 54, 50, 53, 55, 52, 56, 59, 58]


def test_instruments_are_numbered_in_the_order_they_were_stored(
    session: Session, settings: Settings
) -> None:
    looked = instrument(session, ticker="ZZZLOOKED")
    second = instrument(session, ticker="ZZZB", mic="XNYS")
    first = _h12(session)
    pins.add_pin(session, second.id)
    assert (looked.id, second.id, first.id) == (1, 2, 3)
    data = export_data(session, settings, with_secrets=False, now=NOW)
    assert [(one["ref"], one["canonical_id"]) for one in data["instruments"]] == [
        (1, "XNYS:ZZZB"),
        (2, "XETR:ZZZE"),
    ]
    assert data["pins"] == [1]
    assert {one["instrument"] for one in data["portfolios"][0]["trades"]} == {2}


def test_the_csv_of_h12(session: Session) -> None:
    _h12(session)
    assert trades_csv(session).splitlines() == [
        ",".join(CSV_COLUMNS),
        "ISA,XETR:ZZZE,2026-01-05,buy,20,50,0,EUR,EUR,,,",
        "ISA,XETR:ZZZE,2026-02-02,buy,20,70,0,EUR,EUR,,,",
        "ISA,XETR:ZZZE,2026-03-02,sell,10,80,0,EUR,EUR,,,",
    ]
    assert CSV_COLUMNS == (
        "portfolio",
        "symbol",
        "date",
        "side",
        "quantity",
        "price",
        "fees",
        "fee_currency",
        "paid_currency",
        "paid_total",
        "fx_rate",
        "note",
    )


def test_the_csv_of_one_portfolio_has_only_its_trades(session: Session) -> None:
    zzze = _h12(session)
    other = portfolio(session, "Broker B")
    trade(session, other, zzze, "buy", date(2026, 1, 2), 3, 44, note="the first")
    everything = trades_csv(session).splitlines()
    # By day, then in the order they were stored, whichever portfolio they are in.
    assert [row.split(",")[0] for row in everything[1:]] == ["Broker B", "ISA", "ISA", "ISA"]
    assert trades_csv(session, other.id).splitlines() == [
        ",".join(CSV_COLUMNS),
        "Broker B,XETR:ZZZE,2026-01-02,buy,3,44,0,EUR,EUR,,,the first",
    ]
    assert trades_csv(session, 99).splitlines() == [",".join(CSV_COLUMNS)]


def test_a_trade_paid_in_another_currency_keeps_its_total_or_its_rate(session: Session) -> None:
    isa = portfolio(session, "ISA")
    zzze = _zzze(session)
    trade(
        session,
        isa,
        zzze,
        "buy",
        date(2026, 1, 5),
        TINY,
        THIRDS,
        fees=Decimal("1.50"),
        fee_currency="USD",
        paid_currency="USD",
        fx_rate=Decimal("1.0875"),
    )
    trade(
        session,
        isa,
        zzze,
        "buy",
        date(2026, 1, 6),
        2,
        50,
        paid_currency="USD",
        paid_total=Decimal("108.75"),
    )
    assert trades_csv(session).splitlines()[1:] == [
        f"ISA,XETR:ZZZE,2026-01-05,buy,{TINY},{THIRDS},1.50,USD,USD,,1.0875,",
        "ISA,XETR:ZZZE,2026-01-06,buy,2,50,0,EUR,USD,108.75,,",
    ]


def test_a_pence_shares_price_is_exported_in_pounds(session: Session, settings: Settings) -> None:
    pence = instrument(session, currency="GBP", ticker="ZZZL", mic="XLON")
    pence.quote_unit_scale = 100
    session.flush()
    # Typed in pounds (ruling 45), stored in pounds, and written in pounds.
    trade(session, portfolio(session, "ISA"), pence, "buy", date(2026, 1, 5), 100, "0.742")
    [row] = trades_csv(session).splitlines()[1:]
    assert row == "ISA,XLON:ZZZL,2026-01-05,buy,100,0.742,0,GBP,GBP,,,"
    assert "74.2" not in row
    data = export_data(session, settings, with_secrets=False, now=NOW)
    assert data["portfolios"][0]["trades"][0]["price"] == "0.742"
    assert data["instruments"][0]["quote_unit_scale"] == 100


def test_a_stock_with_no_canonical_id_is_named_by_its_columns(session: Session) -> None:
    # Ruling 164.
    isa = portfolio(session, "ISA")
    with_mic = instrument(session, currency="EUR", ticker="ZZZE", mic="XETR")
    alone = instrument(session, ticker="ZZZU")
    with_mic.canonical_id = None
    alone.canonical_id = None
    session.flush()
    trade(session, isa, with_mic, "buy", date(2026, 1, 5), 1, 2)
    trade(session, isa, alone, "buy", date(2026, 1, 6), 1, 2)
    assert [row.split(",")[1] for row in trades_csv(session).splitlines()[1:]] == [
        "XETR:ZZZE",
        "ZZZU",
    ]


def test_a_note_that_starts_like_a_formula_is_exported_as_text(session: Session) -> None:
    # Review Focus 4.
    assert as_text_cell('=HYPERLINK("http://x")') == '\'=HYPERLINK("http://x")'
    assert as_text_cell("-5 shares short") == "'-5 shares short"
    assert as_text_cell("ISA") == "ISA"
    assert as_text_cell("'=1") == "''=1"
    for first in ("=", "+", "-", "@", "'", "\t", "\r"):
        assert as_text_cell(first + "1") == "'" + first + "1"
        assert as_text_cell(first) == "'" + first
    assert as_text_cell("") == ""
    assert as_text_cell("a=1") == "a=1"

    zzze = _zzze(session)
    run = portfolio(session, "=cmd|' /C calc'!A0")
    trade(session, run, zzze, "buy", date(2026, 1, 5), 1, 2, note='=HYPERLINK("http://x")')
    trade(session, run, zzze, "buy", date(2026, 1, 6), 1, 2, note="@SUM(A1)")
    rows = list(csv.reader(io.StringIO(trades_csv(session))))[1:]
    assert [(row[0], row[-1]) for row in rows] == [
        ("'=cmd|' /C calc'!A0", '\'=HYPERLINK("http://x")'),
        ("'=cmd|' /C calc'!A0", "'@SUM(A1)"),
    ]
    # No cell of the file begins with what a spreadsheet would run.
    for row in rows:
        assert not [cell for cell in row if cell[:1] in ("=", "+", "-", "@", "\t", "\r")]


def test_a_comma_a_quote_and_a_new_line_in_a_note_survive(session: Session) -> None:
    zzze = _zzze(session)
    isa = portfolio(session, 'Mine, "the" ISA')
    note = 'half now, half "later"\nsee the letter; ünïcode €'
    trade(session, isa, zzze, "buy", date(2026, 1, 5), 1, 2, note=note)
    written = trades_csv(session)
    header, row = list(csv.reader(io.StringIO(written, newline="")))
    assert tuple(header) == CSV_COLUMNS
    assert row[0] == 'Mine, "the" ISA'
    assert row[-1] == note
    assert len(row) == len(CSV_COLUMNS)


def test_the_csv_begins_with_a_mark_when_it_is_made_into_a_file(session: Session) -> None:
    # Ruling 176: a spreadsheet reads a file with no mark in the encoding of its own
    # country, and an é in a note comes out as two wrong letters.
    isa = portfolio(session, "ISA")
    trade(session, isa, _zzze(session), "buy", date(2026, 1, 5), 1, 50, note="café")
    written = export.trades_file(session)
    assert written.startswith(b"\xef\xbb\xbf")
    assert written.count(b"\xef\xbb\xbf") == 1
    assert written.decode("utf-8-sig") == trades_csv(session)
    assert "café" in written.decode("utf-8-sig")
    # Read as a spreadsheet does, the first column is still named as it is.
    header = next(csv.reader(io.StringIO(written.decode("utf-8-sig"))))
    assert tuple(header) == CSV_COLUMNS


def test_the_names_of_the_files(session: Session) -> None:
    # H19.
    assert export.export_name(NOW) == "stocker-export-2026-03-04-1440.json"
    assert export.trades_name(NOW) == "stocker-trades-2026-03-04-1440.csv"
