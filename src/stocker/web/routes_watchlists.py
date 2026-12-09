"""The Watchlists page: which list, a row for each stock on it, and the lists themselves.

Which list is shown and how its rows are sorted are the address's to say, so that each
is a link. "All" is every list's stocks, each once. Sorted no other way, the rows are in
the list's own order, and only then can a stock be moved earlier or later on it.

While a market one of the stocks trades on is open, the table asks for itself again
every ``Settings.page_refresh_seconds``, and what comes back is the table alone. Whether
a source is asked for a price again is still the quote service's to decide, and the
small charts never ask a source for anything (web/dashboard_view.py).

The lists are kept here: one is made, renamed and deleted, and a stock is put on one,
taken off it, and moved, and the note beside it changed. Each is a form that is sent
and answered, and nothing on the page changes before the server has said what it did.
What was done is answered with the page, read again from the database: to a form HTMX
sent, the page's own part, for the place of the old one; to any other, by sending the
browser back to the page. What is refused is answered with 422 and the page, the
sentence saying why in it. Each write is one transaction on a worker thread, made
before any price is asked for.

A stock is put on a list from the search, which is told the list (``then=watchlist:N``,
web/routes_search.py), with a note if one is typed there. The note is changed in a field
that opens in the stock's own row, on its list's page: under "All" it is only shown, with
the list it is from, since a stock can carry another note on each list. While a field is
open the table does not ask for itself again, so nothing takes the field's place. Taking
a stock off a list takes it off that list only, and deleting a list deletes no stock and
changes no other list.
"""

import asyncio
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response

from stocker.db.models import Instrument, Watchlist
from stocker.i18n import _, format_number, ngettext
from stocker.services import user_settings
from stocker.services.watchlists import (
    MAX_NAME_LENGTH,
    WatchlistError,
    add_item,
    create_watchlist,
    delete_watchlist,
    items,
    items_of,
    list_watchlists,
    move_item,
    remove_item,
    rename_watchlist,
    set_note,
)
from stocker.web.dashboard_view import SPARK_HEIGHT, SPARK_WIDTH, WatchRow, watch_rows
from stocker.web.pages import PathNumber, data_of, is_htmx, locale_of, render, see_other, writing

router = APIRouter()

# The ``id`` of the table's part of the page, which asks for itself again.
TABLE_ID = "watchlist-table"
# The longest note a stock on a list can carry, by whichever way it comes in.
MAX_NOTE_LENGTH = 200
# How the rows are sorted: "" is the list's own order.
Sort = Literal["", "name", "change", "away"]
_SORTS: tuple[Sort, ...] = ("name", "change", "away")
# The number of a list or of an instrument, as a form carries it.
_NUMBER = re.compile(r"[0-9]{1,18}", re.ASCII)
# A field of a form, as it was typed. One that was not sent is empty.
_Typed = Annotated[str, Form()]
# The list a page shows, as its address and its forms name it.
_ListQuery = Annotated[str, Query(alias="list")]
_ListField = Annotated[str, Form(alias="list")]


@dataclass(frozen=True)
class ListLine:
    """One watchlist as its line shows it, and what its form was last answered with."""

    id: int
    name: str
    # How many stocks are on it, written for the locale: for beside its name.
    count: str
    # The same, as a sentence: "3 stocks".
    holds: str
    # What the form that renames it shows: what is stored, or what was typed and refused.
    typed_name: str
    # Why the name typed was refused.
    error: str | None = None


@dataclass(frozen=True)
class NewList:
    """The form that makes a list: what was typed, and what was wrong with it."""

    name: str = ""
    error: str | None = None


@dataclass(frozen=True)
class NoteForm:
    """The field that changes one stock's note, open in its row."""

    instrument_id: int
    # What the field shows: what was typed and refused. None: the note that is stored.
    typed: str | None = None
    # Why what was typed was refused.
    error: str | None = None


@dataclass(frozen=True)
class _Asked:
    """What the database says before any price is asked for."""

    # Every list, in the order lists are shown.
    lines: tuple[ListLine, ...]
    display: str
    # The stocks to show a row for, in the order of the list, or of the lists.
    instruments: tuple[Instrument, ...]
    # The note kept with each, by its id, for those that have one, and the list it is
    # from: of a stock on several lists, the first note there is, in their order.
    notes: dict[int, tuple[str, int]]


@dataclass(frozen=True)
class _Refused:
    """A change that was not made, and the sentence saying why."""

    message: str
    # The list whose name was refused, and the name as it was typed.
    list_id: int | None = None
    typed: str = ""


def _sort(sort: str) -> Sort:
    """``sort`` if it is a way of sorting the rows, else the list's own order."""
    return next((known for known in _SORTS if known == sort), "")


def address(list_id: int | None, sort: Sort = "", note: int | None = None) -> str:
    """Where the page of the list (None: all of them) is, with its rows sorted so.

    With ``note``, the page with the field open that changes that stock's note.
    """
    asked: dict[str, str] = {}
    if list_id is not None:
        asked["list"] = str(list_id)
    if sort:
        asked["sort"] = sort
    if note is not None:
        asked["note"] = str(note)
    return f"/watchlists?{urlencode(asked)}" if asked else "/watchlists"


def note_refusal(note: str, locale: str) -> str | None:
    """Why ``note`` cannot be kept, or None when it can. The spaces around it are not counted."""
    if len(note.strip()) <= MAX_NOTE_LENGTH:
        return None
    return _("Keep the note to {limit} characters or fewer.").format(
        limit=format_number(Decimal(MAX_NOTE_LENGTH), locale)
    )


def _line(watchlist: Watchlist, size: int, locale: str) -> ListLine:
    count = format_number(Decimal(size), locale)
    return ListLine(
        id=watchlist.id,
        name=watchlist.name,
        count=count,
        holds=ngettext("{count} stock", "{count} stocks", size).format(count=count),
        typed_name=watchlist.name,
    )


def _read(request: Request, list_id: int | None) -> _Asked | None:
    """For a worker thread: it reads the database. None for a list that is not there."""
    locale = locale_of(request)
    with request.app.state.session_factory() as session:
        stored = list_watchlists(session)
        if list_id is not None and list_id not in {row.id for row in stored}:
            return None
        on_each = {row.id: items_of(session, row.id) for row in stored}
        notes: dict[int, tuple[str, int]] = {}
        for row in stored if list_id is None else [session.get_one(Watchlist, list_id)]:
            for item in on_each[row.id]:
                # Of a stock on several lists, the first note there is, in their order.
                if item.note:
                    notes.setdefault(item.instrument_id, (item.note, row.id))
        return _Asked(
            lines=tuple(_line(row, len(on_each[row.id]), locale) for row in stored),
            display=user_settings.display_currency(session),
            instruments=tuple(items(session, list_id)),
            notes=notes,
        )


def _sorted(rows: list[WatchRow], sort: Sort) -> list[WatchRow]:
    """``rows`` sorted so. What has nothing to be sorted by comes last, as it came."""
    if sort == "name":
        return sorted(rows, key=lambda row: (row.name.casefold(), row.ticker))
    if sort == "change":
        # The biggest rise first.
        moved = [row for row in rows if row.day_move is not None]
        rest = [row for row in rows if row.day_move is None]
        return sorted(moved, key=lambda row: row.day_move or Decimal(0), reverse=True) + rest
    if sort == "away":
        # The nearest to its alert first, as every list of alerts has it
        # (``alert_view``): one that cannot be measured is as far as none at all.

        def distance(row: WatchRow) -> Decimal | None:
            return None if row.alert is None else row.alert.progress.to_go

        near = [row for row in rows if distance(row) is not None]
        rest = [row for row in rows if distance(row) is None]
        return sorted(near, key=lambda row: distance(row) or Decimal(0)) + rest
    return rows


async def _page(
    request: Request,
    list_id: int | None,
    sort: Sort,
    *,
    strict: bool = False,
    part: bool = False,
    status_code: int = 200,
    form: NewList | None = None,
    refused: _Refused | None = None,
    noting: NoteForm | None = None,
) -> HTMLResponse:
    """The page of the list (None: all of them), read from the database now.

    A list that is not there is a 404 when ``strict``, and otherwise the page of all of
    them: a page that was on a list since deleted has nothing else to show. ``part`` is
    the page's own part alone, for HTMX to put in the place of the old one.

    ``form`` is the form that makes a list as it was refused, and ``refused`` a change
    that was not made. With either the lists are shown unfolded, as they are when
    there is none yet. ``noting`` is the field that changes a stock's note, open in its
    row: only on a list of its own, and only for a stock that is on it. While it is open
    the table does not ask for itself again.
    """
    asked = await asyncio.to_thread(_read, request, list_id)
    if asked is None:
        if strict:
            raise HTTPException(status_code=404)
        list_id = None
        asked = await asyncio.to_thread(_read, request, None)
        if asked is None:  # pragma: no cover - all of the lists are always there
            raise HTTPException(status_code=404)
    lines = tuple(
        ListLine(line.id, line.name, line.count, line.holds, refused.typed, refused.message)
        if refused is not None and refused.list_id == line.id
        else line
        for line in asked.lines
    )
    problem = None
    if refused is not None and not any(line.error for line in lines):
        # Not of a name that is still there to be typed again: said above the rows.
        problem = refused.message
    if noting is not None and (
        list_id is None or all(each.id != noting.instrument_id for each in asked.instruments)
    ):
        # There is no row for the field to open in. Why a note was refused is still said.
        problem = problem or noting.error
        noting = None
    by_id = {line.id: line for line in lines}
    template = "_watchlists_page.html" if part else "watchlists.html"
    shown: dict[str, Any] = {
        "section": "watchlists",
        "lines": lines,
        "list_id": list_id,
        "shown": next((line for line in lines if line.id == list_id), None),
        "sort": sort,
        "sorts": _SORTS,
        "address": address,
        # What the page shows, for a form or a button to say with what it sends.
        "showing": urlencode(
            {"list": "" if list_id is None else list_id, **({"sort": sort} if sort else {})}
        ),
        "form": form or NewList(),
        "problem": problem,
        "max_name": MAX_NAME_LENGTH,
        "max_note": MAX_NOTE_LENGTH,
        "noting": noting,
        # Under "All", the list each note is from.
        "note_from": {
            instrument_id: by_id[from_id]
            for instrument_id, (_text, from_id) in asked.notes.items()
            if list_id is None
        },
        # With no list yet, the form that makes one is the page's whole point.
        "managing": not lines or form is not None or any(line.error for line in lines),
        "rows": (),
    }
    if not asked.instruments:
        return render(request, template, status_code, **shown)
    data = data_of(request)
    rows = _sorted(
        await watch_rows(
            data,
            asked.instruments,
            {instrument_id: note for instrument_id, (note, _from) in asked.notes.items()},
            asked.display,
            locale=locale_of(request),
        ),
        sort,
    )
    table: dict[str, Any] = {
        **shown,
        "rows": rows,
        # The places are the list's own: only in its own order can one be changed.
        "movable": list_id is not None and not sort,
        # Never with a field open: what came back would take the field's place.
        "refresh": request.app.state.settings.page_refresh_seconds
        if noting is None and any(row.moving for row in rows)
        else None,
        "spark_width": SPARK_WIDTH,
        "spark_height": SPARK_HEIGHT,
    }
    if strict and is_htmx(request) and request.headers.get("HX-Target") == TABLE_ID:
        # The table asked for itself again: the table alone.
        return render(request, "_watchlist_table.html", **table)
    return render(request, template, status_code, **table)


@router.get("/watchlists")
async def watchlists_page(
    request: Request, list_id: _ListQuery = "", sort: str = "", note: str = ""
) -> HTMLResponse:
    """The stocks on one list, or on all. A 404 for a list that is not there.

    ``note`` is the stock whose note is to be changed: the field for it is open in its row.
    """
    if list_id and not _NUMBER.fullmatch(list_id):
        raise HTTPException(status_code=404)
    return await _page(
        request,
        int(list_id) if list_id else None,
        _sort(sort),
        strict=True,
        noting=NoteForm(int(note)) if _NUMBER.fullmatch(note) else None,
    )


# --- the changes ---------------------------------------------------------------------------


def _shown(list_id: str, sort: str) -> tuple[int | None, Sort]:
    """What the page a form came from was showing, as the form carries it."""
    return (int(list_id) if _NUMBER.fullmatch(list_id) else None, _sort(sort))


def _still_there(request: Request, list_id: int | None) -> int | None:
    """For a worker thread: ``list_id`` if it is stored, and None, for all of them, if not."""
    if list_id is None:
        return None
    with request.app.state.session_factory() as session:
        return None if session.get(Watchlist, list_id) is None else list_id


async def _changed(request: Request, list_id: int | None, sort: Sort) -> Response:
    """Answer a change that was made with the page, read back after it.

    A list that is no longer there is not shown again, nor left in the address: the
    page is then of all of them.
    """
    list_id = await asyncio.to_thread(_still_there, request, list_id)
    where = address(list_id, sort)
    if not is_htmx(request):
        return see_other(where)
    page = await _page(request, list_id, sort, part=True)
    page.headers["HX-Push-Url"] = where
    return page


async def _not_made(
    request: Request, list_id: int | None, sort: Sort, refused: _Refused
) -> HTMLResponse:
    """Answer a change that was not made: the page as it is, saying why."""
    return await _page(
        request, list_id, sort, part=is_htmx(request), status_code=422, refused=refused
    )


def _create(request: Request, name: str) -> int | str:
    """For a worker thread: the one write that makes a list. Its id, or why it was not made."""
    try:
        with writing(request) as session:
            return create_watchlist(session, name, now=data_of(request).clock.now()).id
    except WatchlistError as error:
        return error.message


@router.post("/watchlists")
async def make_list(
    request: Request,
    name: _Typed = "",
    list_id: _ListField = "",
    sort: _Typed = "",
) -> Response:
    """Make a list, and show it: a stock is put on it next."""
    shown, sorted_by = _shown(list_id, sort)
    made = await asyncio.to_thread(_create, request, name)
    if isinstance(made, int):
        return await _changed(request, made, "")
    return await _page(
        request,
        shown,
        sorted_by,
        part=is_htmx(request),
        status_code=422,
        form=NewList(name=name, error=made),
    )


def _rename(request: Request, watchlist_id: int, name: str) -> _Refused | None:
    """For a worker thread: the one write that renames a list."""
    with writing(request) as session:
        if session.get(Watchlist, watchlist_id) is None:
            return _Refused(_("That watchlist is no longer there."))
        try:
            rename_watchlist(session, watchlist_id, name)
        except WatchlistError as error:
            # Refused before anything was written.
            return _Refused(error.message, list_id=watchlist_id, typed=name)
    return None


@router.post("/watchlists/{watchlist_id}")
async def rename(
    request: Request,
    watchlist_id: PathNumber,
    name: _Typed = "",
    list_id: _ListField = "",
    sort: _Typed = "",
) -> Response:
    """Give a list another name."""
    shown, sorted_by = _shown(list_id, sort)
    refused = await asyncio.to_thread(_rename, request, watchlist_id, name)
    if refused is None:
        return await _changed(request, shown, sorted_by)
    return await _not_made(request, shown, sorted_by, refused)


def _delete(request: Request, watchlist_id: int) -> None:
    """For a worker thread: the one write that deletes a list. A 404 for one not there."""
    with writing(request) as session:
        if session.get(Watchlist, watchlist_id) is None:
            raise HTTPException(status_code=404)
        delete_watchlist(session, watchlist_id)


@router.delete("/watchlists/{watchlist_id}")
async def delete(
    request: Request,
    watchlist_id: PathNumber,
    list_id: _ListQuery = "",
    sort: str = "",
) -> Response:
    """Delete a list. The stocks on it stay stored, and stay on every other list."""
    shown, sorted_by = _shown(list_id, sort)
    await asyncio.to_thread(_delete, request, watchlist_id)
    return await _changed(request, shown, sorted_by)


def _add(request: Request, watchlist_id: int, instrument_id: int, note: str) -> _Refused | None:
    """For a worker thread: the one write that puts a stock on a list. One already on
    it stays as it is, its note and its place as well."""
    try:
        with writing(request) as session:
            add_item(session, watchlist_id, instrument_id, note, now=data_of(request).clock.now())
    except WatchlistError as error:
        return _Refused(error.message)
    return None


@router.post("/watchlists/{watchlist_id}/items")
async def add_stock(
    request: Request, watchlist_id: PathNumber, instrument_id: _Typed = "", note: _Typed = ""
) -> Response:
    """Put a stored instrument on the list, with a note beside it, and show the list."""
    if not _NUMBER.fullmatch(instrument_id):
        raise HTTPException(status_code=422)
    too_long = note_refusal(note, locale_of(request))
    if too_long is not None:
        refused: _Refused | None = _Refused(too_long)
    else:
        refused = await asyncio.to_thread(_add, request, watchlist_id, int(instrument_id), note)
    if refused is None:
        return await _changed(request, watchlist_id, "")
    return await _not_made(request, watchlist_id, "", refused)


def _note(request: Request, watchlist_id: int, instrument_id: int, note: str) -> _Refused | None:
    """For a worker thread: the one write that changes the note beside a stock on a list."""
    try:
        with writing(request) as session:
            set_note(session, watchlist_id, instrument_id, note)
    except WatchlistError as error:
        return _Refused(error.message)
    return None


@router.post("/watchlists/{watchlist_id}/items/{instrument_id}/note")
async def note_stock(
    request: Request,
    watchlist_id: PathNumber,
    instrument_id: PathNumber,
    note: _Typed = "",
    sort: _Typed = "",
) -> Response:
    """Keep the note beside a stock on the list, in the place of the one it had.

    An empty note takes it away. One that is too long is refused with 422, the field
    still open in the row with what was typed and the sentence beside it.
    """
    sorted_by = _sort(sort)
    too_long = note_refusal(note, locale_of(request))
    if too_long is not None:
        return await _page(
            request,
            watchlist_id,
            sorted_by,
            part=is_htmx(request),
            status_code=422,
            noting=NoteForm(instrument_id, typed=note, error=too_long),
        )
    refused = await asyncio.to_thread(_note, request, watchlist_id, instrument_id, note)
    if refused is None:
        return await _changed(request, watchlist_id, sorted_by)
    return await _not_made(request, watchlist_id, sorted_by, refused)


def _remove(request: Request, watchlist_id: int, instrument_id: int) -> _Refused | None:
    """For a worker thread: the one write that takes a stock off a list, and off no other."""
    try:
        with writing(request) as session:
            remove_item(session, watchlist_id, instrument_id)
    except WatchlistError as error:
        return _Refused(error.message)
    return None


@router.delete("/watchlists/{watchlist_id}/items/{instrument_id}")
async def remove_stock(
    request: Request, watchlist_id: PathNumber, instrument_id: PathNumber, sort: str = ""
) -> Response:
    """Take a stock off the list. It stays stored, and on every other list it is on."""
    sorted_by = _sort(sort)
    refused = await asyncio.to_thread(_remove, request, watchlist_id, instrument_id)
    if refused is None:
        return await _changed(request, watchlist_id, sorted_by)
    return await _not_made(request, watchlist_id, sorted_by, refused)


def _move(
    request: Request, watchlist_id: int, instrument_id: int, by: Literal[-1, 1]
) -> _Refused | None:
    """For a worker thread: the one write that moves a stock one place on its list."""
    try:
        with writing(request) as session:
            move_item(session, watchlist_id, instrument_id, by)
    except WatchlistError as error:
        return _Refused(error.message)
    return None


@router.post("/watchlists/{watchlist_id}/items/{instrument_id}/move")
async def move_stock(
    request: Request, watchlist_id: PathNumber, instrument_id: PathNumber, by: _Typed = ""
) -> Response:
    """Move a stock one place on the list: earlier with ``by`` -1, later with 1."""
    if by not in ("-1", "1"):
        raise HTTPException(status_code=422)
    refused = await asyncio.to_thread(
        _move, request, watchlist_id, instrument_id, -1 if by == "-1" else 1
    )
    if refused is None:
        return await _changed(request, watchlist_id, "")
    return await _not_made(request, watchlist_id, "", refused)
