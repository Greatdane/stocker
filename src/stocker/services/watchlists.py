"""Named watchlists: made, renamed and deleted, and what is put on them and dropped.

A watchlist is a name and the instruments on it, in an order. Any kind of instrument
can be watched, an index or a currency pair as well as a share. One instrument can be
on several lists, and on each list once: putting it on a list it is already on changes
nothing. There is no list that is always there: no watchlist at all is a valid state.

Each function takes a session and reads or writes on the calling thread; the caller
commits. What cannot be done is refused with ``WatchlistError``, before anything is
written. Deleting a list deletes what was on it and no instrument.
"""

from datetime import datetime
from typing import Literal

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from stocker.db.models import Instrument, Watchlist, WatchlistItem
from stocker.db.session import LOCAL_USER_ID, ensure_local_user
from stocker.i18n import _

MAX_NAME_LENGTH = 80


class WatchlistError(ValueError):
    """What was asked of a watchlist cannot be done. ``message`` is a sentence for the user."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def list_watchlists(session: Session) -> list[Watchlist]:
    """Every watchlist, by its place in the order and then by name."""
    rows = session.scalars(select(Watchlist).where(Watchlist.user_id == LOCAL_USER_ID))
    return sorted(rows, key=lambda row: (row.sort_order, row.name.casefold(), row.name))


def find_watchlist(session: Session, name: str) -> Watchlist | None:
    """The watchlist called ``name`` as it was typed, whatever its capitals."""
    wanted = name.strip().casefold()
    for row in list_watchlists(session):
        if row.name.casefold() == wanted:
            return row
    return None


def create_watchlist(session: Session, name: str, *, now: datetime) -> Watchlist:
    """Store a new, empty watchlist. The spaces around its name are not kept.

    Raises ``WatchlistError`` for a name that is empty, longer than
    ``MAX_NAME_LENGTH`` or already used, whatever its capitals.
    """
    ensure_local_user(session)
    watchlist = Watchlist(
        user_id=LOCAL_USER_ID, name=_free_name(session, name, None), created_at=now
    )
    session.add(watchlist)
    session.flush()
    return watchlist


def rename_watchlist(session: Session, watchlist_id: int, name: str) -> Watchlist:
    """Give the watchlist another name. Refused as ``create_watchlist`` refuses a name."""
    watchlist = _stored(session, watchlist_id)
    watchlist.name = _free_name(session, name, watchlist_id)
    session.flush()
    return watchlist


def delete_watchlist(session: Session, watchlist_id: int) -> None:
    """Delete the watchlist and what was on it. No instrument is deleted.

    An instrument that was on it stays stored, and stays on every other list it is on.
    """
    watchlist = _stored(session, watchlist_id)
    # Said in so many words, so that the session knows these rows are gone as well.
    session.execute(delete(WatchlistItem).where(WatchlistItem.watchlist_id == watchlist_id))
    session.delete(watchlist)
    session.flush()


def add_item(
    session: Session, watchlist_id: int, instrument_id: int, note: str = "", *, now: datetime
) -> WatchlistItem:
    """Put the instrument at the end of the watchlist, with ``note`` beside it.

    An instrument already on the list stays as it is, its note and its place as well,
    and is returned: that is no error. Raises ``WatchlistError`` when the watchlist
    or the instrument is not stored.
    """
    _stored(session, watchlist_id)
    if session.get(Instrument, instrument_id) is None:
        raise WatchlistError(_("That instrument is not stored."))
    item = session.get(WatchlistItem, (watchlist_id, instrument_id))
    if item is not None:
        return item
    last = session.scalar(
        select(func.max(WatchlistItem.sort_order)).where(WatchlistItem.watchlist_id == watchlist_id)
    )
    item = WatchlistItem(
        watchlist_id=watchlist_id,
        instrument_id=instrument_id,
        sort_order=0 if last is None else last + 1,
        note=note.strip(),
        added_at=now,
    )
    session.add(item)
    session.flush()
    return item


def set_note(session: Session, watchlist_id: int, instrument_id: int, note: str) -> WatchlistItem:
    """Keep ``note`` beside the instrument on this watchlist, in the place of the one it had.

    The spaces around it are not kept, and an empty one takes the note away. Its note
    on any other list stays as it is. Raises ``WatchlistError`` when the watchlist is
    not stored, or the instrument is not on it.
    """
    item = _item(session, watchlist_id, instrument_id)
    item.note = note.strip()
    session.flush()
    return item


def remove_item(session: Session, watchlist_id: int, instrument_id: int) -> None:
    """Take the instrument off the watchlist. The instrument itself stays stored.

    Raises ``WatchlistError`` when the watchlist is not stored, or the instrument is
    not on it.
    """
    session.delete(_item(session, watchlist_id, instrument_id))
    session.flush()


def move_item(session: Session, watchlist_id: int, instrument_id: int, by: Literal[-1, 1]) -> None:
    """Move the instrument one place on the watchlist: earlier with -1, later with 1.

    It changes places with its neighbour. One that is at that end already stays
    where it is: that is no error. No other list's order changes. Raises
    ``WatchlistError`` when the watchlist is not stored, or the instrument is not on it.
    """
    _item(session, watchlist_id, instrument_id)
    on_it = items_of(session, watchlist_id)
    place = next(n for n, item in enumerate(on_it) if item.instrument_id == instrument_id)
    other = place + (1 if by > 0 else -1)
    if not 0 <= other < len(on_it):
        return
    on_it[place], on_it[other] = on_it[other], on_it[place]
    # Every place is written anew, so two items that shared one no longer do.
    for n, item in enumerate(on_it):
        item.sort_order = n
    session.flush()


def items_of(session: Session, watchlist_id: int) -> list[WatchlistItem]:
    """What is on the watchlist, in its order: the first put there first."""
    _stored(session, watchlist_id)
    return list(
        session.scalars(
            select(WatchlistItem)
            .where(WatchlistItem.watchlist_id == watchlist_id)
            .order_by(WatchlistItem.sort_order, WatchlistItem.added_at, WatchlistItem.instrument_id)
        )
    )


def items(session: Session, watchlist_id: int | None = None) -> list[Instrument]:
    """The instruments on the watchlist, in its order.

    With no watchlist named, those on any list, each of them once: in the order of
    the lists, and where it first comes. Raises ``WatchlistError`` for a watchlist
    that is not stored.
    """
    lists = [row.id for row in list_watchlists(session)] if watchlist_id is None else [watchlist_id]
    ids: dict[int, None] = {}
    for each in lists:
        ids.update(dict.fromkeys(item.instrument_id for item in items_of(session, each)))
    if not ids:
        return []
    stored = {
        instrument.id: instrument
        for instrument in session.scalars(select(Instrument).where(Instrument.id.in_(ids)))
    }
    return [stored[instrument_id] for instrument_id in ids]


def watched_instrument_ids(session: Session) -> set[int]:
    """Every instrument that is on any watchlist."""
    return set(session.scalars(select(WatchlistItem.instrument_id).distinct()))


def _item(session: Session, watchlist_id: int, instrument_id: int) -> WatchlistItem:
    """The instrument's place on the watchlist, or a ``WatchlistError`` saying what is missing."""
    watchlist = _stored(session, watchlist_id)
    item = session.get(WatchlistItem, (watchlist_id, instrument_id))
    if item is None:
        instrument = session.get(Instrument, instrument_id)
        if instrument is None:
            raise WatchlistError(_("That instrument is not stored."))
        raise WatchlistError(
            _("{instrument} is not on {name}.").format(
                instrument=instrument.canonical_id or instrument.ticker, name=watchlist.name
            )
        )
    return item


def _stored(session: Session, watchlist_id: int) -> Watchlist:
    watchlist = session.get(Watchlist, watchlist_id)
    if watchlist is None:
        raise WatchlistError(_("That watchlist is no longer there."))
    return watchlist


def _free_name(session: Session, name: str, own_id: int | None) -> str:
    """``name`` without the spaces around it, if the watchlist ``own_id`` may have it."""
    name = name.strip()
    if not name:
        raise WatchlistError(_("A watchlist needs a name."))
    if len(name) > MAX_NAME_LENGTH:
        raise WatchlistError(
            _("A watchlist's name can be {most} characters long at most.").format(
                most=MAX_NAME_LENGTH
            )
        )
    holder = find_watchlist(session, name)
    if holder is not None and holder.id != own_id:
        raise WatchlistError(
            _("There is already a watchlist called {name}.").format(name=holder.name)
        )
    return name
