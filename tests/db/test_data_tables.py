"""The data-layer tables: bars, corporate actions, rates, cached quotes, provider state.

Every symbol and value is made up.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_models import _alert, _instrument

from stocker.db.models import (
    CorporateAction,
    FxRateRow,
    Instrument,
    PriceBar,
    PriceSeries,
    ProviderHealth,
    ProviderSetting,
    QuoteCache,
)

NOW = datetime(2026, 3, 2, 9, 30, tzinfo=UTC)
MIDNIGHT = datetime(2026, 2, 27, tzinfo=UTC)
EX_DATE = date(2026, 2, 20)


@pytest.fixture
def instrument(session: Session) -> Instrument:
    instrument = _instrument(session, mic=None, ticker="ZZZT", name="Made-up plc")
    session.commit()
    return instrument


def _bar(instrument: Instrument, **overrides: Any) -> PriceBar:
    values: dict[str, Any] = {
        "instrument_id": instrument.id,
        "interval": "1d",
        "ts": MIDNIGHT,
        "open": Decimal("12.10"),
        "high": Decimal("12.90"),
        "low": Decimal("12.00"),
        "close": Decimal("12.50"),
        "volume": 1000,
    }
    return PriceBar(**(values | overrides))


def _series(instrument: Instrument, **overrides: Any) -> PriceSeries:
    values: dict[str, Any] = {
        "instrument_id": instrument.id,
        "interval": "1d",
        "adjusted_through": EX_DATE,
        "provider": "fake",
        "fetched_at": NOW,
    }
    return PriceSeries(**(values | overrides))


def _split(instrument: Instrument, **overrides: Any) -> CorporateAction:
    values: dict[str, Any] = {
        "instrument_id": instrument.id,
        "type": "split",
        "ex_date": EX_DATE,
        "ratio_from": 1,
        "ratio_to": 2,
        "source": "fake",
        "detected_at": NOW,
    }
    return CorporateAction(**(values | overrides))


def _dividend(instrument: Instrument, **overrides: Any) -> CorporateAction:
    values: dict[str, Any] = {
        "instrument_id": instrument.id,
        "type": "dividend",
        "ex_date": EX_DATE,
        "amount": Decimal("0.35"),
        "currency": "GBP",
        "source": "fake",
        "detected_at": NOW,
    }
    return CorporateAction(**(values | overrides))


def _rate(**overrides: Any) -> FxRateRow:
    values: dict[str, Any] = {
        "base": "EUR",
        "quote": "GBP",
        "kind": "daily",
        "on_date": date(2026, 2, 28),
        "rate_date": date(2026, 2, 27),
        "rate": Decimal("0.85"),
        "provider": "fake",
        "fetched_at": NOW,
    }
    return FxRateRow(**(values | overrides))


def _cached_quote(instrument: Instrument, **overrides: Any) -> QuoteCache:
    values: dict[str, Any] = {
        "instrument_id": instrument.id,
        "price": Decimal("12.50"),
        "currency": "GBP",
        "as_of": NOW,
        "provider": "fake",
        "fetched_at": NOW,
    }
    return QuoteCache(**(values | overrides))


def _count(session: Session, model: type[Any]) -> int:
    counted: int = session.scalar(select(func.count()).select_from(model)) or 0
    return counted


def _refused(session: Session, row: object, *, clashes_with: object | None = None) -> None:
    """``row`` cannot be stored. ``clashes_with`` is the stored row with the same key:
    the session must forget it first, or it would object before the database can."""
    if clashes_with is not None:
        session.expunge(clashes_with)
    session.add(row)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


# --- bars and series ---------------------------------------------------------------------


def test_bars_keep_eighteen_places(session: Session, instrument: Instrument) -> None:
    tiny = Decimal("0.000000000000000001")
    session.add(_bar(instrument, open=tiny, high=tiny, low=tiny, close=tiny, volume=None))
    session.commit()
    session.expire_all()

    bar = session.get_one(PriceBar, (instrument.id, "1d", MIDNIGHT))
    assert bar.close == tiny and isinstance(bar.close, Decimal)
    assert (bar.open, bar.high, bar.low) == (tiny, tiny, tiny)
    assert bar.volume is None
    assert bar.ts == MIDNIGHT and bar.ts.utcoffset() is not None
    stored = session.execute(text("SELECT close FROM price_bars")).scalar_one()
    assert stored == "0.000000000000000001"


def test_one_bar_per_instrument_interval_and_moment(
    session: Session, instrument: Instrument
) -> None:
    first = _bar(instrument)
    session.add(first)
    session.commit()

    # Another interval or another moment is another bar.
    session.add(_bar(instrument, interval="30m"))
    session.add(_bar(instrument, ts=MIDNIGHT.replace(day=26)))
    session.commit()

    _refused(session, _bar(instrument, close=Decimal("13")), clashes_with=first)
    assert _count(session, PriceBar) == 3


def test_one_series_per_instrument_and_interval(session: Session, instrument: Instrument) -> None:
    session.add_all([_series(instrument), _series(instrument, interval="5m")])
    session.commit()
    session.expire_all()

    series = session.get_one(PriceSeries, (instrument.id, "1d"))
    assert (series.adjusted_through, series.provider, series.fetched_at) == (EX_DATE, "fake", NOW)

    _refused(session, _series(instrument, provider="other"), clashes_with=series)


def test_deleting_an_instrument_removes_its_bars_series_actions_and_cached_quote(
    session: Session, instrument: Instrument
) -> None:
    other = _instrument(session, mic=None, ticker="ZZZP", name="Another made-up plc")
    for owner in (instrument, other):
        session.add_all(
            [
                _series(owner),
                _bar(owner),
                _split(owner),
                _dividend(owner),
                _cached_quote(owner),
            ]
        )
    session.commit()
    kept = other.id

    session.execute(text("DELETE FROM instruments WHERE id = :id"), {"id": instrument.id})
    session.commit()
    session.expire_all()

    assert [row.instrument_id for row in session.scalars(select(PriceSeries))] == [kept]
    assert [row.instrument_id for row in session.scalars(select(PriceBar))] == [kept]
    assert [row.instrument_id for row in session.scalars(select(CorporateAction))] == [kept, kept]
    assert [row.instrument_id for row in session.scalars(select(QuoteCache))] == [kept]


def test_an_instrument_with_alerts_keeps_its_data_when_deleting_it_is_refused(
    session: Session, instrument: Instrument
) -> None:
    _alert(session, instrument)
    session.add_all([_series(instrument), _bar(instrument), _cached_quote(instrument)])
    session.commit()

    with pytest.raises(IntegrityError):
        session.execute(text("DELETE FROM instruments WHERE id = :id"), {"id": instrument.id})
    session.rollback()

    assert _count(session, PriceBar) == 1
    assert _count(session, PriceSeries) == 1
    assert _count(session, QuoteCache) == 1


@pytest.mark.parametrize(
    "make", [_series, _bar, _split, _cached_quote], ids=["series", "bar", "action", "quote"]
)
def test_data_needs_an_existing_instrument(
    session: Session, instrument: Instrument, make: Any
) -> None:
    session.delete(instrument)
    session.commit()

    _refused(session, make(instrument))


# --- corporate actions -------------------------------------------------------------------


def test_a_split_and_a_dividend_are_stored_as_reported(
    session: Session, instrument: Instrument
) -> None:
    session.add_all([_split(instrument), _dividend(instrument)])
    session.commit()
    session.expire_all()

    split, dividend = session.scalars(select(CorporateAction).order_by(CorporateAction.id)).all()
    assert (split.type, split.ratio_from, split.ratio_to) == ("split", 1, 2)
    assert (split.amount, split.currency) == (None, None)
    assert (dividend.type, dividend.amount, dividend.currency) == (
        "dividend",
        Decimal("0.35"),
        "GBP",
    )
    assert (dividend.ratio_from, dividend.ratio_to) == (None, None)
    assert isinstance(dividend.amount, Decimal)
    assert (split.ex_date, split.source, split.detected_at) == (EX_DATE, "fake", NOW)
    assert split.status == "applied" and dividend.status == "applied"


def test_action_status_defaults_to_applied_without_the_orm(
    session: Session, instrument: Instrument
) -> None:
    session.execute(
        text(
            "INSERT INTO corporate_actions"
            " (instrument_id, type, ex_date, ratio_from, ratio_to, source, detected_at)"
            " VALUES (:id, 'split', '2026-02-20', 1, 2, 'fake', '2026-03-02 09:30:00.000000')"
        ),
        {"id": instrument.id},
    )

    assert session.scalars(select(CorporateAction)).one().status == "applied"


@pytest.mark.parametrize(
    "wrong",
    [
        {"ratio_from": None},
        {"ratio_to": None},
        {"ratio_from": None, "ratio_to": None},
        {"ratio_from": 0},
        {"ratio_to": 0},
        {"ratio_from": -1},
        {"amount": Decimal("0.35")},
        {"amount": Decimal("0.35"), "currency": "GBP"},
        {"currency": "GBP"},
    ],
    ids=str,
)
def test_a_split_needs_both_ratios_and_takes_no_amount(
    session: Session, instrument: Instrument, wrong: dict[str, Any]
) -> None:
    _refused(session, _split(instrument, **wrong))


@pytest.mark.parametrize(
    "wrong",
    [
        {"amount": None},
        {"currency": None},
        {"amount": None, "currency": None},
        {"ratio_from": 1},
        {"ratio_to": 2},
        {"ratio_from": 1, "ratio_to": 2},
    ],
    ids=str,
)
def test_a_dividend_needs_an_amount_and_a_currency_and_takes_no_ratios(
    session: Session, instrument: Instrument, wrong: dict[str, Any]
) -> None:
    _refused(session, _dividend(instrument, **wrong))


def test_one_action_per_instrument_type_and_ex_date(
    session: Session, instrument: Instrument
) -> None:
    other = _instrument(session, mic=None, ticker="ZZZP", name="Another made-up plc")
    session.add_all(
        [
            _split(instrument),
            # A dividend on the day of a split, a split on another day, and another
            # instrument's split on the same day are all different actions.
            _dividend(instrument),
            _split(instrument, ex_date=date(2026, 2, 21)),
            _split(other),
        ]
    )
    session.commit()

    _refused(session, _split(instrument, ratio_to=3, source="other"))
    _refused(session, _dividend(instrument, amount=Decimal("0.40")))
    assert _count(session, CorporateAction) == 4


# --- fx rates ----------------------------------------------------------------------------


def test_a_rate_keeps_the_date_asked_and_the_date_it_is_from(session: Session) -> None:
    session.add(_rate(rate=Decimal("0.851234567890123456")))
    session.commit()
    session.expire_all()

    rate = session.scalars(select(FxRateRow)).one()
    assert (rate.base, rate.quote, rate.kind) == ("EUR", "GBP", "daily")
    assert (rate.on_date, rate.rate_date) == (date(2026, 2, 28), date(2026, 2, 27))
    assert rate.rate == Decimal("0.851234567890123456") and isinstance(rate.rate, Decimal)
    assert (rate.provider, rate.fetched_at) == ("fake", NOW)


def test_one_rate_per_pair_kind_and_asked_date(session: Session) -> None:
    session.add_all(
        [
            _rate(),
            # The other way round, the live rate, another day: all different rows.
            _rate(base="GBP", quote="EUR"),
            _rate(kind="live", rate_date=date(2026, 2, 28)),
            _rate(on_date=date(2026, 3, 1)),
        ]
    )
    session.commit()

    _refused(session, _rate(rate=Decimal("0.86"), provider="other"))
    assert _count(session, FxRateRow) == 4


# --- cached quotes -----------------------------------------------------------------------


def test_a_cached_quote_roundtrip(session: Session, instrument: Instrument) -> None:
    session.add(_cached_quote(instrument))
    session.commit()
    session.expire_all()

    bare = session.get_one(QuoteCache, instrument.id)
    assert (bare.price, bare.currency, bare.as_of) == (Decimal("12.50"), "GBP", NOW)
    assert (bare.provider, bare.fetched_at) == ("fake", NOW)
    assert (bare.prev_close, bare.market_state) == (None, None)
    assert (bare.extended_price, bare.extended_as_of, bare.extended_session) == (None, None, None)

    bare.prev_close = Decimal("12.40")
    bare.market_state = "post"
    bare.extended_price = Decimal("12.55")
    bare.extended_as_of = NOW
    bare.extended_session = "post"
    session.commit()
    session.expire_all()

    full = session.get_one(QuoteCache, instrument.id)
    assert (full.prev_close, full.market_state) == (Decimal("12.40"), "post")
    assert (full.extended_price, full.extended_as_of, full.extended_session) == (
        Decimal("12.55"),
        NOW,
        "post",
    )


def test_one_cached_quote_per_instrument(session: Session, instrument: Instrument) -> None:
    first = _cached_quote(instrument)
    session.add(first)
    session.commit()

    _refused(session, _cached_quote(instrument, price=Decimal("13")), clashes_with=first)


# --- provider settings and health --------------------------------------------------------


def test_provider_setting_defaults(session: Session) -> None:
    session.add(ProviderSetting(provider="finnhub", updated_at=NOW))
    session.commit()
    session.expire_all()

    row = session.get(ProviderSetting, "finnhub")
    assert row is not None
    assert (row.enabled, row.api_key_sealed, row.options, row.capabilities) == (
        None,
        None,
        {},
        None,
    )
    assert row.updated_at == NOW


def test_provider_setting_defaults_also_apply_without_the_orm(session: Session) -> None:
    session.execute(
        text(
            "INSERT INTO provider_settings (provider, updated_at)"
            " VALUES ('made_up', '2026-03-02 09:30:00.000000')"
        )
    )

    row = session.get_one(ProviderSetting, "made_up")
    assert (row.enabled, row.api_key_sealed, row.options, row.capabilities) == (
        None,
        None,
        {},
        None,
    )


def test_provider_setting_roundtrip(session: Session) -> None:
    session.add(
        ProviderSetting(
            provider="made_up",
            enabled=False,
            api_key_sealed="sealed-token",
            options={"limits": {"per_minute": 5}},
            capabilities=["quote", "search"],
            updated_at=NOW,
        )
    )
    session.commit()
    session.expire_all()

    row = session.get_one(ProviderSetting, "made_up")
    assert row.enabled is False
    assert row.api_key_sealed == "sealed-token"
    assert row.options == {"limits": {"per_minute": 5}}
    assert row.capabilities == ["quote", "search"]

    # "Not probed yet" is SQL NULL, not the JSON text 'null'.
    row.capabilities = None
    session.commit()
    stored = session.execute(text("SELECT capabilities, enabled FROM provider_settings")).one()
    assert tuple(stored) == (None, 0)

    _refused(session, ProviderSetting(provider="made_up", updated_at=NOW), clashes_with=row)
    with pytest.raises(IntegrityError):
        session.execute(
            text(
                "INSERT INTO provider_settings (provider, options, updated_at)"
                " VALUES ('other', NULL, '2026-03-02 09:30:00.000000')"
            )
        )


def test_provider_health_roundtrip(session: Session) -> None:
    session.add(ProviderHealth(provider="made_up", state="ok", consecutive_failures=0))
    session.commit()
    session.expire_all()

    row = session.get_one(ProviderHealth, "made_up")
    assert (row.state, row.consecutive_failures) == ("ok", 0)
    assert (row.last_success_at, row.last_failure_at, row.last_error, row.blocked_until) == (
        None,
        None,
        None,
        None,
    )

    row.state = "failing"
    row.consecutive_failures = 3
    row.last_success_at = NOW
    row.last_failure_at = NOW
    row.last_error = "ProviderUnavailable"
    row.blocked_until = NOW
    session.commit()
    session.expire_all()

    row = session.get_one(ProviderHealth, "made_up")
    assert (row.state, row.consecutive_failures, row.last_error) == (
        "failing",
        3,
        "ProviderUnavailable",
    )
    assert (row.last_success_at, row.last_failure_at, row.blocked_until) == (NOW, NOW, NOW)

    _refused(
        session,
        ProviderHealth(provider="made_up", state="ok", consecutive_failures=0),
        clashes_with=row,
    )


# --- vocabularies ------------------------------------------------------------------------


def test_values_outside_each_vocabulary_are_refused(
    session: Session, instrument: Instrument
) -> None:
    _refused(session, _series(instrument, interval="1h"))
    _refused(session, _bar(instrument, interval="1h"))
    _refused(session, _split(instrument, type="merger"))
    _refused(session, _split(instrument, status="pending"))
    _refused(session, _rate(kind="weekly"))


@pytest.mark.parametrize("interval", ["1d", "30m", "5m"])
def test_every_interval_is_accepted(
    session: Session, instrument: Instrument, interval: str
) -> None:
    session.add_all([_series(instrument, interval=interval), _bar(instrument, interval=interval)])
    session.commit()


@pytest.mark.parametrize("status", ["applied", "ignored", "manual"])
def test_every_action_status_is_accepted(
    session: Session, instrument: Instrument, status: str
) -> None:
    session.add(_split(instrument, status=status))
    session.commit()
