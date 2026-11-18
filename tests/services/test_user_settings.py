"""The user's own settings: the display currency, and whether dividends count in gains."""

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from stocker.db.models import Setting, User
from stocker.db.session import LOCAL_USER_ID
from stocker.services.user_settings import (
    COUNT_DIVIDENDS_KEY,
    DEFAULT_DISPLAY_CURRENCY,
    DISPLAY_CURRENCY_KEY,
    count_dividends_in_gains,
    display_currency,
    set_count_dividends_in_gains,
    set_display_currency,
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
