"""The stocks pinned to the dashboard: pinned, moved and removed, twenty at most.

Every name and symbol is made up.
"""

import money_data
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from stocker.db.models import DashboardPin, Instrument, User
from stocker.db.session import LOCAL_USER_ID
from stocker.services.pins import (
    MAX_PINS,
    PinError,
    add_pin,
    move_pin,
    pinned,
    pinned_instrument_ids,
    remove_pin,
)


def make(session: Session, n: int) -> Instrument:
    return money_data.instrument(session, ticker=f"ZZP{n}")


def tickers(session: Session) -> list[str]:
    return [instrument.ticker for instrument in pinned(session)]


def test_nothing_is_pinned_until_something_is(session: Session) -> None:
    assert pinned(session) == []
    assert pinned_instrument_ids(session) == set()
    # Reading stores nothing, the local user included.
    assert session.get(User, LOCAL_USER_ID) is None


def test_a_pin_belongs_to_the_local_user_who_is_made_with_it(session: Session) -> None:
    share = make(session, 0)
    assert session.get(User, LOCAL_USER_ID) is None

    add_pin(session, share.id)

    assert session.get(User, LOCAL_USER_ID) is not None
    (row,) = session.scalars(select(DashboardPin))
    assert (row.user_id, row.instrument_id, row.sort_order) == (LOCAL_USER_ID, share.id, 0)
    assert pinned(session) == [share]
    assert pinned_instrument_ids(session) == {share.id}


def test_pins_come_in_the_order_they_were_pinned(session: Session) -> None:
    # Made in one order and pinned in another: the order is the pinning's.
    made = [make(session, n) for n in range(3)]
    for n in (2, 0, 1):
        add_pin(session, made[n].id)
    assert tickers(session) == ["ZZP2", "ZZP0", "ZZP1"]


def test_any_kind_of_instrument_can_be_pinned(session: Session) -> None:
    index = money_data.instrument(session, kind="index", ticker="ZZPI")
    coin = money_data.instrument(session, kind="crypto", ticker="ZZPC")
    add_pin(session, index.id)
    add_pin(session, coin.id)
    assert tickers(session) == ["ZZPI", "ZZPC"]


def test_a_twenty_first_pin_is_refused_and_twenty_stay(session: Session) -> None:
    assert MAX_PINS == 20
    # A fresh database: no user is stored before the first pin.
    assert session.get(User, LOCAL_USER_ID) is None
    for i in range(20):
        add_pin(session, make(session, i).id)
    one_more = make(session, 20)
    with pytest.raises(PinError) as caught:
        add_pin(session, one_more.id)
    assert caught.value.message == "You can pin up to 20 stocks. Remove one first."
    assert str(caught.value) == caught.value.message
    assert len(pinned(session)) == 20
    assert one_more.id not in pinned_instrument_ids(session)
    # One that is already pinned is no 21st: asking again is still nothing.
    add_pin(session, pinned(session)[0].id)
    assert len(pinned(session)) == 20
    # And once one is removed there is room.
    remove_pin(session, pinned(session)[0].id)
    add_pin(session, one_more.id)
    assert tickers(session)[-1] == "ZZP20" and len(pinned(session)) == 20


def test_pinning_twice_keeps_one_and_its_place(session: Session) -> None:
    first, second = make(session, 0), make(session, 1)
    add_pin(session, first.id)
    add_pin(session, second.id)

    add_pin(session, first.id)

    assert tickers(session) == ["ZZP0", "ZZP1"]
    assert session.scalar(select(func.count()).select_from(DashboardPin)) == 2


def test_an_instrument_that_is_not_stored_cannot_be_pinned(session: Session) -> None:
    with pytest.raises(PinError) as caught:
        add_pin(session, 99)
    assert caught.value.message == "That instrument is not stored."
    assert pinned(session) == []


def test_moving_a_pin_swaps_it_with_its_neighbour_and_stops_at_the_ends(session: Session) -> None:
    a, b, c = (make(session, n) for n in range(3))
    for each in (a, b, c):
        add_pin(session, each.id)

    move_pin(session, c.id, -1)
    assert tickers(session) == ["ZZP0", "ZZP2", "ZZP1"]
    move_pin(session, c.id, -1)
    assert tickers(session) == ["ZZP2", "ZZP0", "ZZP1"]
    # At the front already: nothing.
    move_pin(session, c.id, -1)
    assert tickers(session) == ["ZZP2", "ZZP0", "ZZP1"]

    move_pin(session, a.id, 1)
    assert tickers(session) == ["ZZP2", "ZZP1", "ZZP0"]
    # At the end already: nothing.
    move_pin(session, a.id, 1)
    assert tickers(session) == ["ZZP2", "ZZP1", "ZZP0"]
    # Nothing was lost or doubled on the way.
    assert pinned_instrument_ids(session) == {a.id, b.id, c.id}


def test_a_move_still_works_after_a_pin_between_was_removed(session: Session) -> None:
    a, b, c = (make(session, n) for n in range(3))
    for each in (a, b, c):
        add_pin(session, each.id)
    remove_pin(session, b.id)

    move_pin(session, c.id, -1)
    assert tickers(session) == ["ZZP2", "ZZP0"]
    # And the next pin still goes to the end.
    add_pin(session, b.id)
    assert tickers(session) == ["ZZP2", "ZZP0", "ZZP1"]


def test_moving_what_is_not_pinned_is_refused(session: Session) -> None:
    share = make(session, 0)
    with pytest.raises(PinError) as caught:
        move_pin(session, share.id, 1)
    assert caught.value.message == f"{share.canonical_id} is not pinned."
    with pytest.raises(PinError, match="not stored"):
        move_pin(session, 99, 1)


def test_removing_a_pin_removes_it(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as session:
        keep, drop = make(session, 0), make(session, 1)
        keep_id, drop_id = keep.id, drop.id
        add_pin(session, keep_id)
        add_pin(session, drop_id)
        session.commit()
    with session_factory() as session:
        remove_pin(session, drop_id)
        session.commit()
    # Read back in another session: it is gone from the database, and its stock is not.
    with session_factory() as session:
        assert [instrument.id for instrument in pinned(session)] == [keep_id]
        assert pinned_instrument_ids(session) == {keep_id}
        assert session.get(Instrument, drop_id) is not None


def test_removing_what_is_not_pinned_is_refused(session: Session) -> None:
    share = make(session, 0)
    with pytest.raises(PinError) as caught:
        remove_pin(session, share.id)
    assert caught.value.message == f"{share.canonical_id} is not pinned."
    with pytest.raises(PinError) as caught:
        remove_pin(session, 99)
    assert caught.value.message == "That instrument is not stored."


def test_the_pin_of_a_deleted_instrument_goes_with_it(session: Session) -> None:
    keep, gone = make(session, 0), make(session, 1)
    add_pin(session, gone.id)
    add_pin(session, keep.id)
    session.commit()

    session.delete(gone)
    session.commit()

    assert tickers(session) == ["ZZP0"]
    assert session.scalar(select(func.count()).select_from(DashboardPin)) == 1


def test_another_users_pins_are_not_the_local_users(session: Session) -> None:
    mine, theirs = make(session, 0), make(session, 1)
    add_pin(session, mine.id)
    session.add(User(id=2, name="somebody else"))
    session.flush()
    session.add(DashboardPin(user_id=2, instrument_id=theirs.id, sort_order=0))
    session.add(DashboardPin(user_id=2, instrument_id=mine.id, sort_order=1))
    session.flush()

    assert pinned(session) == [mine]
    assert pinned_instrument_ids(session) == {mine.id}
    # Nor is there anything of theirs to move past, or to remove.
    move_pin(session, mine.id, 1)
    assert pinned(session) == [mine]
    with pytest.raises(PinError):
        remove_pin(session, theirs.id)
    assert session.scalar(select(func.count()).select_from(DashboardPin)) == 3
