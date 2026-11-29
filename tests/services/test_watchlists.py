"""Named watchlists: made, renamed and deleted, and what is put on them and dropped.

Every name and symbol is made up.
"""

from datetime import timedelta

import money_data
import pytest
from money_data import NOW
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from stocker.db.models import Instrument, User, Watchlist, WatchlistItem
from stocker.db.session import LOCAL_USER_ID
from stocker.domain.types import InstrumentKind
from stocker.services.watchlists import (
    MAX_NAME_LENGTH,
    WatchlistError,
    add_item,
    create_watchlist,
    delete_watchlist,
    find_watchlist,
    items,
    list_watchlists,
    move_item,
    remove_item,
    rename_watchlist,
    set_note,
    watched_instrument_ids,
)


def count(session: Session, model: type) -> int:
    return session.scalar(select(func.count()).select_from(model)) or 0


def tickers(found: list[Instrument]) -> list[str]:
    return [instrument.ticker for instrument in found]


def test_a_new_list_belongs_to_the_local_user_who_is_made_with_it(session: Session) -> None:
    assert session.get(User, LOCAL_USER_ID) is None
    made = create_watchlist(session, "  Made-up list  ", now=NOW)
    assert (made.name, made.user_id, made.created_at) == ("Made-up list", LOCAL_USER_ID, NOW)
    assert session.get(User, LOCAL_USER_ID) is not None
    assert items(session, made.id) == []


def test_a_database_with_no_watchlist_is_a_valid_state(session: Session) -> None:
    assert list_watchlists(session) == []
    assert find_watchlist(session, "Anything") is None
    assert items(session) == []
    assert watched_instrument_ids(session) == set()


def test_lists_come_in_their_order_and_then_by_name(session: Session) -> None:
    for name in ("beta", "Alpha", "Gamma"):
        create_watchlist(session, name, now=NOW)
    assert [row.name for row in list_watchlists(session)] == ["Alpha", "beta", "Gamma"]
    found = find_watchlist(session, "gamma")
    assert found is not None
    found.sort_order = -1
    session.flush()
    assert [row.name for row in list_watchlists(session)] == ["Gamma", "Alpha", "beta"]


def test_a_list_is_found_whatever_the_capitals(session: Session) -> None:
    made = create_watchlist(session, "Made-up list", now=NOW)
    found = find_watchlist(session, "  MADE-UP LIST ")
    assert found is not None and found.id == made.id


def test_a_stock_can_be_on_two_lists_and_is_listed_once_under_all(session: Session) -> None:
    first = create_watchlist(session, "First", now=NOW)
    second = create_watchlist(session, "Second", now=NOW)
    share = money_data.instrument(session)
    other = money_data.instrument(session, ticker="ZZZU")
    add_item(session, first.id, share.id, now=NOW)
    add_item(session, second.id, other.id, now=NOW)
    add_item(session, second.id, share.id, now=NOW)
    assert tickers(items(session, first.id)) == ["ZZZT"]
    assert tickers(items(session, second.id)) == ["ZZZU", "ZZZT"]
    # Every list: in the order of the lists, and each instrument where it first comes.
    assert tickers(items(session)) == ["ZZZT", "ZZZU"]
    assert watched_instrument_ids(session) == {share.id, other.id}


def test_putting_a_stock_on_a_list_twice_keeps_one_item(session: Session) -> None:
    watchlist = create_watchlist(session, "Made-up list", now=NOW)
    share = money_data.instrument(session)
    first = add_item(session, watchlist.id, share.id, "why it is here", now=NOW)
    again = add_item(session, watchlist.id, share.id, "another note", now=NOW + timedelta(days=1))
    assert count(session, WatchlistItem) == 1
    # Nothing is changed: not the note, and not when it was added.
    assert again is first and (again.note, again.added_at) == ("why it is here", NOW)


def test_a_new_item_goes_to_the_end(session: Session) -> None:
    watchlist = create_watchlist(session, "Made-up list", now=NOW)
    added = [money_data.instrument(session, ticker=ticker) for ticker in ("ZZZC", "ZZZA", "ZZZB")]
    orders = [add_item(session, watchlist.id, each.id, now=NOW).sort_order for each in added]
    assert orders == [0, 1, 2]
    assert tickers(items(session, watchlist.id)) == ["ZZZC", "ZZZA", "ZZZB"]
    # After one from the middle is dropped, a new one still goes after the last.
    remove_item(session, watchlist.id, added[1].id)
    late = add_item(session, watchlist.id, added[1].id, now=NOW)
    assert late.sort_order == 3
    assert tickers(items(session, watchlist.id)) == ["ZZZC", "ZZZB", "ZZZA"]
    # Each list has an order of its own.
    other = create_watchlist(session, "Another", now=NOW)
    assert add_item(session, other.id, added[0].id, now=NOW).sort_order == 0


@pytest.mark.parametrize("kind", ["index", "fx", "crypto", "fund", "etf"])
def test_an_index_can_be_watched(session: Session, kind: InstrumentKind) -> None:
    watchlist = create_watchlist(session, "Made-up list", now=NOW)
    watched = money_data.instrument(session, kind=kind)
    add_item(session, watchlist.id, watched.id, now=NOW)
    assert [each.kind for each in items(session, watchlist.id)] == [kind]


def test_a_note_is_kept_without_the_spaces_around_it(session: Session) -> None:
    watchlist = create_watchlist(session, "Made-up list", now=NOW)
    share = money_data.instrument(session)
    assert add_item(session, watchlist.id, share.id, "  wait for 90  ", now=NOW).note == (
        "wait for 90"
    )


def test_a_note_is_set_changed_and_taken_away(session: Session) -> None:
    watchlist = create_watchlist(session, "Made-up list", now=NOW)
    other = create_watchlist(session, "Another made-up list", now=NOW)
    share = money_data.instrument(session)
    added = add_item(session, watchlist.id, share.id, now=NOW)
    add_item(session, other.id, share.id, "its own", now=NOW)
    assert added.note == ""

    noted = set_note(session, watchlist.id, share.id, "  wait for 90  ")
    assert noted is added and noted.note == "wait for 90"
    assert set_note(session, watchlist.id, share.id, "sell above 120").note == "sell above 120"
    # An empty note, or one of spaces alone, takes it away.
    assert set_note(session, watchlist.id, share.id, "   ").note == ""
    # Its place, its day and the note it has on another list are as they were.
    assert (added.sort_order, added.added_at) == (0, NOW)
    assert session.get_one(WatchlistItem, (other.id, share.id)).note == "its own"


def test_a_note_for_a_stock_not_on_the_list_is_refused(session: Session) -> None:
    watchlist = create_watchlist(session, "Made-up list", now=NOW)
    other = create_watchlist(session, "Another made-up list", now=NOW)
    share = money_data.instrument(session)
    add_item(session, other.id, share.id, "its own", now=NOW)

    with pytest.raises(WatchlistError) as refused:
        set_note(session, watchlist.id, share.id, "wait for 90")
    assert refused.value.message.endswith("is not on Made-up list.")
    with pytest.raises(WatchlistError, match=r"That instrument is not stored\."):
        set_note(session, watchlist.id, 99, "wait for 90")
    with pytest.raises(WatchlistError, match=r"That watchlist is no longer there\."):
        set_note(session, 99, share.id, "wait for 90")
    assert count(session, WatchlistItem) == 1
    assert session.get_one(WatchlistItem, (other.id, share.id)).note == "its own"


def test_deleting_a_list_keeps_the_instrument_and_its_place_on_other_lists(
    session: Session,
) -> None:
    first = create_watchlist(session, "First", now=NOW)
    second = create_watchlist(session, "Second", now=NOW)
    share = money_data.instrument(session)
    add_item(session, first.id, share.id, now=NOW)
    add_item(session, second.id, share.id, now=NOW)
    delete_watchlist(session, first.id)
    session.expire_all()
    assert [row.name for row in list_watchlists(session)] == ["Second"]
    assert count(session, WatchlistItem) == 1 and count(session, Instrument) == 1
    assert tickers(items(session, second.id)) == ["ZZZT"]
    delete_watchlist(session, second.id)
    assert count(session, WatchlistItem) == 0 and count(session, Instrument) == 1
    assert watched_instrument_ids(session) == set()


def test_removing_an_item_removes_it(session_factory: sessionmaker[Session]) -> None:
    with session_factory.begin() as session:
        watchlist_id = create_watchlist(session, "Made-up list", now=NOW).id
        share_id = money_data.instrument(session).id
        kept_id = money_data.instrument(session, ticker="ZZZU").id
        add_item(session, watchlist_id, share_id, now=NOW)
        add_item(session, watchlist_id, kept_id, now=NOW)
    with session_factory.begin() as session:
        remove_item(session, watchlist_id, share_id)
    with session_factory() as session:
        assert tickers(items(session, watchlist_id)) == ["ZZZU"]
        assert count(session, Instrument) == 2 and count(session, Watchlist) == 1


def test_removing_what_is_not_on_the_list_is_refused(session: Session) -> None:
    watchlist = create_watchlist(session, "Made-up list", now=NOW)
    share = money_data.instrument(session)
    with pytest.raises(WatchlistError) as refused:
        remove_item(session, watchlist.id, share.id)
    assert "ZZZT" in refused.value.message and "Made-up list" in refused.value.message


def test_two_lists_cannot_share_a_name(session: Session) -> None:
    create_watchlist(session, "Made-up list", now=NOW)
    other = create_watchlist(session, "Another", now=NOW)
    for name in ("Made-up list", "  MADE-UP LIST "):
        with pytest.raises(WatchlistError) as refused:
            create_watchlist(session, name, now=NOW)
        assert "already a watchlist called Made-up list" in refused.value.message
    with pytest.raises(WatchlistError):
        rename_watchlist(session, other.id, "made-up LIST")
    assert [row.name for row in list_watchlists(session)] == ["Another", "Made-up list"]


def test_a_list_is_renamed_and_may_change_only_its_capitals(session: Session) -> None:
    made = create_watchlist(session, "Made-up list", now=NOW)
    assert rename_watchlist(session, made.id, " made-up LIST ").name == "made-up LIST"
    assert rename_watchlist(session, made.id, "Other").name == "Other"
    assert find_watchlist(session, "Made-up list") is None


@pytest.mark.parametrize("name", ["", "   ", "x" * (MAX_NAME_LENGTH + 1)])
def test_a_name_that_is_empty_or_too_long_is_refused(session: Session, name: str) -> None:
    with pytest.raises(WatchlistError):
        create_watchlist(session, name, now=NOW)
    made = create_watchlist(session, "x" * MAX_NAME_LENGTH, now=NOW)
    with pytest.raises(WatchlistError):
        rename_watchlist(session, made.id, name)
    assert count(session, Watchlist) == 1 and MAX_NAME_LENGTH == 80


def test_what_is_no_longer_there_is_refused_in_a_sentence(session: Session) -> None:
    watchlist = create_watchlist(session, "Made-up list", now=NOW)
    share = money_data.instrument(session)
    for refused_call in (
        lambda: rename_watchlist(session, 99, "Other"),
        lambda: delete_watchlist(session, 99),
        lambda: add_item(session, 99, share.id, now=NOW),
        lambda: add_item(session, watchlist.id, 99, now=NOW),
        lambda: remove_item(session, 99, share.id),
        lambda: items(session, 99),
    ):
        with pytest.raises(WatchlistError) as refused:
            refused_call()
        assert refused.value.message.endswith(".")
    assert count(session, WatchlistItem) == 0


def test_moving_an_item_swaps_it_with_its_neighbour(session: Session) -> None:
    watchlist = create_watchlist(session, "Made-up list", now=NOW)
    a, b, c = (money_data.instrument(session, ticker=ticker) for ticker in ("ZZZA", "ZZZB", "ZZZC"))
    for each in (a, b, c):
        add_item(session, watchlist.id, each.id, now=NOW)
    # The same three, the other way round, on a list whose order must not change.
    other = create_watchlist(session, "Another", now=NOW)
    for each in (c, b, a):
        add_item(session, other.id, each.id, now=NOW)

    move_item(session, watchlist.id, c.id, -1)
    assert tickers(items(session, watchlist.id)) == ["ZZZA", "ZZZC", "ZZZB"]
    move_item(session, watchlist.id, a.id, 1)
    assert tickers(items(session, watchlist.id)) == ["ZZZC", "ZZZA", "ZZZB"]
    # At an end already: it stays where it is, and that is no error.
    move_item(session, watchlist.id, c.id, -1)
    move_item(session, watchlist.id, b.id, 1)
    assert tickers(items(session, watchlist.id)) == ["ZZZC", "ZZZA", "ZZZB"]
    assert tickers(items(session, other.id)) == ["ZZZC", "ZZZB", "ZZZA"]


def test_moving_gives_every_item_a_place_of_its_own(session: Session) -> None:
    watchlist = create_watchlist(session, "Made-up list", now=NOW)
    a, b, c = (money_data.instrument(session, ticker=ticker) for ticker in ("ZZZA", "ZZZB", "ZZZC"))
    for n, each in enumerate((a, b, c)):
        # Later ones were added later, and all three share one place.
        item = add_item(session, watchlist.id, each.id, now=NOW + timedelta(minutes=n))
        item.sort_order = 7
    session.flush()
    move_item(session, watchlist.id, b.id, -1)
    assert tickers(items(session, watchlist.id)) == ["ZZZB", "ZZZA", "ZZZC"]
    orders = session.scalars(
        select(WatchlistItem.sort_order).where(WatchlistItem.watchlist_id == watchlist.id)
    )
    assert sorted(orders) == [0, 1, 2]


def test_what_is_not_on_a_list_cannot_be_moved(session: Session) -> None:
    watchlist = create_watchlist(session, "Made-up list", now=NOW)
    share = money_data.instrument(session)
    with pytest.raises(WatchlistError) as caught:
        move_item(session, watchlist.id, share.id, 1)
    assert caught.value.message == f"{share.canonical_id} is not on Made-up list."
    with pytest.raises(WatchlistError) as caught:
        move_item(session, watchlist.id, 99, 1)
    assert caught.value.message == "That instrument is not stored."
    with pytest.raises(WatchlistError) as caught:
        move_item(session, watchlist.id + 1, share.id, 1)
    assert caught.value.message == "That watchlist is no longer there."
