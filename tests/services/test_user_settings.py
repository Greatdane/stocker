"""The user's own settings: the display currency, whether dividends count in gains, and
what the screens read."""

from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from stocker.db.models import (
    Alert,
    DashboardPin,
    Instrument,
    Notifier,
    Portfolio,
    ProviderHealth,
    ProviderSetting,
    Setting,
    Transaction,
    User,
    Watchlist,
)
from stocker.db.session import LOCAL_USER_ID, ensure_local_user
from stocker.scheduler import jobs
from stocker.services import access, provider_config, user_settings
from stocker.services.user_settings import (
    ALERT_DEFAULTS_KEY,
    COUNT_DIVIDENDS_KEY,
    DEFAULT_DISPLAY_CURRENCY,
    DISPLAY_CURRENCY_KEY,
    SETUP_DONE_KEY,
    AlertDefaults,
    alert_defaults,
    count_dividends_in_gains,
    display_currency,
    hidden_exchanges,
    hidden_sections,
    hide_sold_line,
    set_alert_defaults,
    set_count_dividends_in_gains,
    set_display_currency,
    set_hidden_exchanges,
    set_hide_sold_line,
    set_section_shown,
    set_setup_done,
    set_show_paid_gain,
    set_theme,
    set_time_zone,
    set_up_is_red,
    setup_wanted,
    show_paid_gain,
    theme,
    time_zone,
    up_is_red,
)


def test_the_display_currency_is_us_dollars_until_it_is_set(session: Session) -> None:
    assert DEFAULT_DISPLAY_CURRENCY == "USD"
    assert display_currency(session) == "USD"
    # Reading stores nothing.
    assert session.scalars(select(Setting)).all() == []


def test_the_display_currency_is_stored_for_the_local_user(session: Session) -> None:
    # No user is stored yet: setting makes one first.
    assert session.get(User, LOCAL_USER_ID) is None
    set_display_currency(session, "GBP")
    session.commit()
    session.expire_all()
    assert display_currency(session) == "GBP"
    (row,) = session.scalars(select(Setting))
    assert (row.user_id, row.key, row.value) == (LOCAL_USER_ID, DISPLAY_CURRENCY_KEY, "GBP")
    set_display_currency(session, "JPY")
    session.commit()
    assert display_currency(session) == "JPY"
    assert len(session.scalars(select(Setting)).all()) == 1


@pytest.mark.parametrize("not_a_currency", ["", "gbp", "GBp", "GBX", "ZZZ", "pounds", " GBP"])
def test_only_a_major_currency_is_a_display_currency(session: Session, not_a_currency: str) -> None:
    set_display_currency(session, "EUR")
    with pytest.raises(ValueError):
        set_display_currency(session, not_a_currency)
    assert display_currency(session) == "EUR"


def test_a_stored_value_that_is_no_currency_reads_as_the_default(session: Session) -> None:
    set_display_currency(session, "EUR")
    row = session.get(Setting, (LOCAL_USER_ID, DISPLAY_CURRENCY_KEY))
    assert row is not None
    row.value = {"not": "a currency"}
    session.flush()
    assert display_currency(session) == "USD"


def test_dividends_are_not_counted_in_gains_until_told(session: Session) -> None:
    assert count_dividends_in_gains(session) is False
    assert session.get(User, LOCAL_USER_ID) is None
    set_count_dividends_in_gains(session, True)
    session.commit()
    session.expire_all()
    assert count_dividends_in_gains(session) is True
    row = session.get(Setting, (LOCAL_USER_ID, COUNT_DIVIDENDS_KEY))
    assert row is not None and row.value is True
    set_count_dividends_in_gains(session, False)
    session.commit()
    assert count_dividends_in_gains(session) is False
    # The two settings are two rows: neither changes the other.
    set_display_currency(session, "GBP")
    assert count_dividends_in_gains(session) is False and display_currency(session) == "GBP"


# --- what the screens read ---------------------------------------------------------------


def stored(session: Session) -> dict[str, Any]:
    return {row.key: row.value for row in session.scalars(select(Setting))}


def test_each_setting_has_its_default_and_round_trips(session: Session) -> None:
    assert theme(session) == "light"
    assert up_is_red(session) is False
    assert time_zone(session) == "UTC"
    assert hidden_exchanges(session) == frozenset()
    assert hide_sold_line(session) is False
    assert hidden_sections(session) == frozenset()
    assert show_paid_gain(session) is False
    # Reading stores nothing, the local user included.
    assert stored(session) == {} and session.get(User, LOCAL_USER_ID) is None

    set_theme(session, "dark")
    set_up_is_red(session, True)
    set_time_zone(session, "Europe/Lisbon")
    set_hidden_exchanges(session, ["XLON", "XETR", "XLON"])
    set_hide_sold_line(session, True)
    set_section_shown(session, "alerts", False)
    set_section_shown(session, "pins", False)
    set_show_paid_gain(session, True)
    session.commit()
    session.expire_all()

    assert theme(session) == "dark"
    assert up_is_red(session) is True
    assert time_zone(session) == "Europe/Lisbon"
    assert hidden_exchanges(session) == frozenset({"XLON", "XETR"})
    assert hide_sold_line(session) is True
    assert hidden_sections(session) == frozenset({"alerts", "pins"})
    assert show_paid_gain(session) is True
    # One row each, each under its own key, and what a list holds is in a fixed order.
    assert stored(session) == {
        "theme": "dark",
        "up_is_red": True,
        "time_zone": "Europe/Lisbon",
        "hidden_exchanges": ["XETR", "XLON"],
        "hide_sold_line": True,
        "hidden_sections": ["alerts", "pins"],
        "show_paid_gain": True,
    }

    set_theme(session, "system")
    set_up_is_red(session, False)
    set_time_zone(session, "UTC")
    set_hidden_exchanges(session, [])
    set_hide_sold_line(session, False)
    set_section_shown(session, "alerts", True)
    set_show_paid_gain(session, False)
    assert theme(session) == "system"
    assert up_is_red(session) is False
    assert time_zone(session) == "UTC"
    assert hidden_exchanges(session) == frozenset()
    assert hide_sold_line(session) is False
    assert hidden_sections(session) == frozenset({"pins"})
    assert show_paid_gain(session) is False
    assert len(stored(session)) == 7
    # The earlier two settings are other rows: none of these touched them.
    assert display_currency(session) == "USD" and count_dividends_in_gains(session) is False


def test_showing_a_section_that_is_shown_and_hiding_one_twice_change_nothing(
    session: Session,
) -> None:
    set_section_shown(session, "totals", True)
    assert hidden_sections(session) == frozenset()
    set_section_shown(session, "totals", False)
    set_section_shown(session, "totals", False)
    assert hidden_sections(session) == frozenset({"totals"})
    assert stored(session)["hidden_sections"] == ["totals"]


@pytest.mark.parametrize(
    ("key", "wrong", "read", "default"),
    [
        ("theme", 7, theme, "light"),
        ("theme", "sepia", theme, "light"),
        ("theme", ["dark"], theme, "light"),
        ("up_is_red", "yes", up_is_red, False),
        ("up_is_red", 1, up_is_red, False),
        ("time_zone", 7, time_zone, "UTC"),
        ("time_zone", "Mars/Olympus_Mons", time_zone, "UTC"),
        ("time_zone", "", time_zone, "UTC"),
        ("time_zone", "../../etc/passwd", time_zone, "UTC"),
        ("hidden_exchanges", "XLON", hidden_exchanges, frozenset()),
        ("hidden_exchanges", {"XLON": True}, hidden_exchanges, frozenset()),
        ("hidden_exchanges", ["XLON", 7], hidden_exchanges, frozenset()),
        ("hide_sold_line", "on", hide_sold_line, False),
        ("hidden_sections", "alerts", hidden_sections, frozenset()),
        ("hidden_sections", ["alerts", "no such section"], hidden_sections, frozenset()),
        ("hidden_sections", [["alerts"]], hidden_sections, frozenset()),
        ("show_paid_gain", {"on": True}, show_paid_gain, False),
    ],
)
def test_a_stored_setting_of_the_wrong_shape_reads_as_the_default(
    session: Session, key: str, wrong: Any, read: Callable[[Session], Any], default: Any
) -> None:
    ensure_local_user(session)
    session.add(Setting(user_id=LOCAL_USER_ID, key=key, value=wrong))
    session.flush()
    assert read(session) == default


def test_a_section_can_be_hidden_over_a_stored_value_of_the_wrong_shape(session: Session) -> None:
    ensure_local_user(session)
    session.add(Setting(user_id=LOCAL_USER_ID, key="hidden_sections", value="alerts"))
    session.flush()
    set_section_shown(session, "watchlists", False)
    assert hidden_sections(session) == frozenset({"watchlists"})


@pytest.mark.parametrize("zone", ["Mars/Olympus_Mons", "", "GMT+25", "../../etc/passwd", " UTC"])
def test_a_time_zone_nobody_knows_is_refused(session: Session, zone: str) -> None:
    set_time_zone(session, "Asia/Tokyo")
    with pytest.raises(ValueError):
        set_time_zone(session, zone)
    assert time_zone(session) == "Asia/Tokyo"


def test_a_theme_or_a_section_nobody_knows_is_refused(session: Session) -> None:
    with pytest.raises(ValueError):
        set_theme(session, "sepia")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        set_section_shown(session, "news", False)  # type: ignore[arg-type]
    assert stored(session) == {}


def test_hidden_exchanges_are_stored_as_they_are_written_for_an_exchange(session: Session) -> None:
    set_hidden_exchanges(session, {"XNYS"})
    assert hidden_exchanges(session) == frozenset({"XNYS"})
    with pytest.raises(ValueError):
        set_hidden_exchanges(session, ["XLON", ""])
    assert hidden_exchanges(session) == frozenset({"XNYS"})


def test_the_keys_are_named_once(session: Session) -> None:
    keys = [
        user_settings.THEME_KEY,
        user_settings.UP_IS_RED_KEY,
        user_settings.TIME_ZONE_KEY,
        user_settings.HIDDEN_EXCHANGES_KEY,
        user_settings.HIDE_SOLD_LINE_KEY,
        user_settings.HIDDEN_SECTIONS_KEY,
        user_settings.SHOW_PAID_GAIN_KEY,
        DISPLAY_CURRENCY_KEY,
        COUNT_DIVIDENDS_KEY,
        ALERT_DEFAULTS_KEY,
    ]
    assert len(set(keys)) == len(keys)


def test_a_hidden_exchange_is_stored_in_capitals_however_it_was_written(session: Session) -> None:
    set_hidden_exchanges(session, ["xlon", "Xetr", "XLON"])
    assert hidden_exchanges(session) == frozenset({"XLON", "XETR"})
    assert stored(session)["hidden_exchanges"] == ["XETR", "XLON"]


# --- what a new alert starts with ------------------------------------------------------------


def test_new_alerts_are_spent_once_unless_told_otherwise(session: Session) -> None:
    assert alert_defaults(session) == AlertDefaults("spend", Decimal(2), 60)
    assert AlertDefaults() == AlertDefaults("spend", Decimal(2), 60)
    # Reading stores nothing.
    assert stored(session) == {}


def test_the_defaults_for_new_alerts_are_stored_as_they_were_set(session: Session) -> None:
    set_alert_defaults(session, AlertDefaults("keep", Decimal("3"), 30))

    assert alert_defaults(session) == AlertDefaults("keep", Decimal("3"), 30)
    # The margin as a decimal string, never a float: no digit of it is lost.
    assert stored(session) == {
        "alert_defaults": {"after_fire": "keep", "rearm_margin_pct": "3", "cooldown_minutes": 30}
    }

    set_alert_defaults(session, AlertDefaults("spend", Decimal("0.125"), 0))
    assert alert_defaults(session) == AlertDefaults("spend", Decimal("0.125"), 0)
    assert stored(session)["alert_defaults"]["rearm_margin_pct"] == "0.125"
    assert isinstance(alert_defaults(session).rearm_margin_pct, Decimal)


@pytest.mark.parametrize(
    "defaults",
    [
        AlertDefaults(rearm_margin_pct=Decimal(0)),
        AlertDefaults(rearm_margin_pct=Decimal(50)),
        AlertDefaults(cooldown_minutes=0),
        AlertDefaults(cooldown_minutes=10080),
    ],
)
def test_a_margin_or_cooldown_at_its_bound_is_stored(
    session: Session, defaults: AlertDefaults
) -> None:
    set_alert_defaults(session, defaults)
    assert alert_defaults(session) == defaults


@pytest.mark.parametrize(
    "defaults",
    [
        AlertDefaults(rearm_margin_pct=Decimal(51)),
        AlertDefaults(rearm_margin_pct=Decimal("50.01")),
        AlertDefaults(rearm_margin_pct=Decimal(-1)),
        AlertDefaults(rearm_margin_pct=Decimal("NaN")),
        AlertDefaults(rearm_margin_pct=Decimal("Infinity")),
        AlertDefaults(rearm_margin_pct=2),  # type: ignore[arg-type]
        AlertDefaults(cooldown_minutes=10081),
        AlertDefaults(cooldown_minutes=-1),
        AlertDefaults(cooldown_minutes=True),
        AlertDefaults(cooldown_minutes=Decimal(30)),  # type: ignore[arg-type]
        AlertDefaults(after_fire="snooze"),  # type: ignore[arg-type]
    ],
)
def test_a_margin_or_cooldown_out_of_range_is_refused(
    session: Session, defaults: AlertDefaults
) -> None:
    set_alert_defaults(session, AlertDefaults("keep", Decimal("3"), 30))

    with pytest.raises(ValueError):
        set_alert_defaults(session, defaults)

    assert alert_defaults(session) == AlertDefaults("keep", Decimal("3"), 30)


@pytest.mark.parametrize(
    "value",
    [
        "keep",
        True,
        ["keep", "3", 30],
        {},
        {"after_fire": "keep"},
        {"after_fire": "keep", "rearm_margin_pct": "3"},
        {"after_fire": "snooze", "rearm_margin_pct": "3", "cooldown_minutes": 30},
        {"after_fire": "keep", "rearm_margin_pct": 3, "cooldown_minutes": 30},
        {"after_fire": "keep", "rearm_margin_pct": 3.5, "cooldown_minutes": 30},
        {"after_fire": "keep", "rearm_margin_pct": "three", "cooldown_minutes": 30},
        {"after_fire": "keep", "rearm_margin_pct": "NaN", "cooldown_minutes": 30},
        {"after_fire": "keep", "rearm_margin_pct": "51", "cooldown_minutes": 30},
        {"after_fire": "keep", "rearm_margin_pct": "-1", "cooldown_minutes": 30},
        {"after_fire": "keep", "rearm_margin_pct": "3", "cooldown_minutes": "30"},
        {"after_fire": "keep", "rearm_margin_pct": "3", "cooldown_minutes": 30.5},
        {"after_fire": "keep", "rearm_margin_pct": "3", "cooldown_minutes": True},
        {"after_fire": "keep", "rearm_margin_pct": "3", "cooldown_minutes": 10081},
        {"after_fire": "keep", "rearm_margin_pct": "3", "cooldown_minutes": -1},
    ],
)
def test_stored_alert_defaults_of_the_wrong_shape_read_as_the_defaults(
    session: Session, value: Any
) -> None:
    ensure_local_user(session)
    session.add(Setting(user_id=LOCAL_USER_ID, key=ALERT_DEFAULTS_KEY, value=value))
    session.flush()

    # None of it is used: not the part that was right either.
    assert alert_defaults(session) == AlertDefaults()

    set_alert_defaults(session, AlertDefaults("keep", Decimal("4"), 15))
    assert alert_defaults(session) == AlertDefaults("keep", Decimal("4"), 15)


# --- is this stocker new? (H21, ruling 127) ---------------------------------------------------

_WHEN = datetime(2026, 3, 4, 14, 40, tzinfo=UTC)


def _a_stock(session: Session) -> int:
    ensure_local_user(session)
    instrument = Instrument(
        kind="share",
        ticker="ZZZE",
        name="Made-up",
        quote_currency="EUR",
        quote_unit_scale=1,
        created_at=_WHEN,
    )
    session.add(instrument)
    session.flush()
    return instrument.id


def _a_portfolio(session: Session) -> int:
    ensure_local_user(session)
    portfolio = Portfolio(user_id=LOCAL_USER_ID, name="ISA", created_at=_WHEN)
    session.add(portfolio)
    session.flush()
    return portfolio.id


def _make(session: Session, made: str) -> None:
    """Store one thing of the kind ``made``: something a person made or set."""
    ensure_local_user(session)
    if made == "portfolio":
        _a_portfolio(session)
    elif made == "trade":
        session.add(
            Transaction(
                user_id=LOCAL_USER_ID,
                portfolio_id=_a_portfolio(session),
                instrument_id=_a_stock(session),
                side="buy",
                trade_date=date(2026, 1, 5),
                quantity=Decimal(20),
                price=Decimal(50),
                fee_currency="EUR",
                paid_currency="EUR",
                created_at=_WHEN,
            )
        )
    elif made == "watchlist":
        session.add(Watchlist(user_id=LOCAL_USER_ID, name="Watching", created_at=_WHEN))
    elif made == "pin":
        session.add(DashboardPin(user_id=LOCAL_USER_ID, instrument_id=_a_stock(session)))
    elif made == "alert":
        session.add(
            Alert(
                user_id=LOCAL_USER_ID,
                instrument_id=_a_stock(session),
                direction="rises_to",
                threshold=Decimal(76),
                original_threshold=Decimal(76),
                created_at=_WHEN,
            )
        )
    elif made == "notifier":
        session.add(
            Notifier(user_id=LOCAL_USER_ID, kind="apprise", name="Phone", address_sealed="sealed")
        )
    elif made == "provider_key":
        session.add(ProviderSetting(provider="made-up", api_key_sealed="sealed", updated_at=_WHEN))
    elif made == "setting":
        set_hide_sold_line(session, False)
    elif made == "setup_done":
        set_setup_done(session)
    else:
        raise AssertionError(made)
    session.flush()


def test_an_empty_stocker_wants_setting_up(session: Session) -> None:
    assert SETUP_DONE_KEY == "setup_done"
    assert setup_wanted(session) is True
    # Asking stores nothing.
    assert session.scalars(select(Setting)).all() == []
    assert session.get(User, LOCAL_USER_ID) is None


@pytest.mark.parametrize(
    "made",
    [
        "portfolio",
        "trade",
        "watchlist",
        "pin",
        "alert",
        "notifier",
        "provider_key",
        "setting",
        "setup_done",
    ],
)
def test_one_thing_made_and_it_is_wanted_no_longer(session: Session, made: str) -> None:
    _make(session, made)
    session.commit()
    assert setup_wanted(session) is False


@pytest.mark.parametrize(
    "key",
    [
        DISPLAY_CURRENCY_KEY,
        COUNT_DIVIDENDS_KEY,
        user_settings.THEME_KEY,
        user_settings.UP_IS_RED_KEY,
        user_settings.TIME_ZONE_KEY,
        user_settings.HIDDEN_EXCHANGES_KEY,
        user_settings.HIDE_SOLD_LINE_KEY,
        user_settings.HIDDEN_SECTIONS_KEY,
        user_settings.SHOW_PAID_GAIN_KEY,
        ALERT_DEFAULTS_KEY,
        provider_config.CHAINS_KEY,
    ],
)
def test_every_setting_a_person_sets_counts(session: Session, key: str) -> None:
    ensure_local_user(session)
    # Whatever is stored under it, even what reads as the default: a person stored it.
    session.add(Setting(user_id=LOCAL_USER_ID, key=key, value=False))
    session.commit()
    assert setup_wanted(session) is False


def test_what_stocker_stores_by_itself_does_not_stop_the_wizard(session: Session) -> None:
    ensure_local_user(session)
    stamp = _WHEN.isoformat()
    # What the scheduler writes soon after every start, and the hash a password is kept as.
    for key in (jobs.DAILY_STARTED_KEY, jobs.DAILY_COMPLETED_KEY):
        session.add(Setting(user_id=LOCAL_USER_ID, key=key, value=stamp))
    session.add(Setting(user_id=LOCAL_USER_ID, key=access.HASH_KEY, value="scrypt:made-up"))
    # How a source has been answering.
    session.add(ProviderHealth(provider="made-up", state="ok", consecutive_failures=0))
    # A source switched off or on, with no key saved for it.
    session.add(ProviderSetting(provider="made-up", enabled=False, updated_at=_WHEN))
    # A stock that was only looked at, and what was fetched for it.
    _a_stock(session)
    session.commit()
    assert setup_wanted(session) is True


def test_marking_it_done_twice_is_marking_it_done(session: Session) -> None:
    set_setup_done(session)
    set_setup_done(session)
    session.commit()
    assert [row.key for row in session.scalars(select(Setting))] == [SETUP_DONE_KEY]
    assert setup_wanted(session) is False
