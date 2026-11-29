"""Where notifications go (the notifier settings), where they show up in the app (the
bell), and the log of every one of them."""

import asyncio
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.db.models import NotificationLog, Notifier, NotifierKind
from stocker.db.session import LOCAL_USER_ID
from stocker.domain.errors import DeliveryError
from stocker.i18n import _, format_number, ngettext
from stocker.providers.notify.apprise_notifier import valid_apprise_address
from stocker.providers.notify.webhook_notifier import valid_webhook_address
from stocker.secrets import SecretError, mask, seal, unseal
from stocker.services import user_settings
from stocker.services.alert_dispatch import (
    IN_APP_CHANNEL,
    MAX_PLACE_ADDRESS_LENGTH,
    MAX_PLACE_NAME_LENGTH,
    redact,
)
from stocker.web import notifications_view, routes_settings
from stocker.web.pages import is_htmx, locale_of, render, see_other, stock_url, writing

router = APIRouter()

# Where the list and the form used to have a page of their own. They are a section of
# the Settings page now, and this address leads there.
SETTINGS_PATH = "/settings/notifications"
SECTION_PATH = "/settings#notifications"
NOTIFIERS_PATH = "/settings/notifiers"
DEFAULT_NTFY_SERVER = "https://ntfy.sh"
# As a file a place is brought in from is held to as well.
MAX_NAME_LENGTH = MAX_PLACE_NAME_LENGTH
MAX_ADDRESS_LENGTH = MAX_PLACE_ADDRESS_LENGTH
BELL_ENTRIES = 20
LOG_PATH = "/notifications/log"
# The event a response names when the count of unread notifications has changed. The
# bell in ``base.html`` asks for itself again on hearing it.
BELL_REFRESH = "bell-refresh"
# How many rows the log page shows, the newest.
LOG_ENTRIES = 200

_NTFY_TOPIC = re.compile(r"[A-Za-z0-9_-]{1,64}")
_HOST = re.compile(r"[A-Za-z0-9.-]{1,253}")
_EMAIL = re.compile(r"[^@\s,;<>]+@[^@\s,;<>]+")
# The token BotFather gives a bot, and the chat a bot writes to: its number, or the
# public name of a channel. ``fullmatch`` only: neither may hold a "/" or a "?".
_BOT_TOKEN = re.compile(r"[0-9]{6,12}:[A-Za-z0-9_-]{30,50}")
_CHAT_ID = re.compile(r"-?[0-9]{1,20}|@[A-Za-z0-9_]{5,32}")
# The kinds the form offers. A webhook is stored as one; every other is an Apprise address.
_KINDS = ("ntfy", "email", "telegram", "webhook", "apprise")
# An id, as it is sent: no longer than any that is one.
_ID = re.compile(r"[0-9]{1,9}")


@dataclass(frozen=True)
class NotifierRow:
    """One saved notifier as the list shows it. It never carries the address itself."""

    id: int
    name: str
    masked_address: str
    kind: NotifierKind = "apprise"
    # Set after "Send a test": whether it arrived, and the message to show.
    test_delivered: bool | None = None
    test_message: str | None = None


@dataclass(frozen=True)
class NotifierForm:
    """The "Add a place to send alerts" form. Only what is not secret is shown again."""

    name: str = ""
    kind: str = "ntfy"
    server: str = DEFAULT_NTFY_SERVER
    smtp_host: str = ""
    smtp_port: str = "587"
    smtp_user: str = ""
    email_from: str = ""
    email_to: str = ""
    # A Telegram chat's ID. The bot's token is a secret, and so is a webhook's address:
    # neither is here, so neither can be written into a page.
    chat_id: str = ""
    # Message by field name.
    errors: dict[str, str] = field(default_factory=dict)


def _row(notifier: Notifier, settings: Settings) -> NotifierRow:
    try:
        masked = mask(unseal(notifier.address_sealed, settings))
    except SecretError:
        masked = mask("")
    return NotifierRow(
        id=notifier.id, name=notifier.name, masked_address=masked, kind=notifier.kind
    )


def load_rows(session_factory: sessionmaker[Session], settings: Settings) -> list[NotifierRow]:
    with session_factory() as session:
        notifiers = session.scalars(select(Notifier).order_by(Notifier.id)).all()
        return [_row(notifier, settings) for notifier in notifiers]


def _ntfy_address(server: str, topic: str, errors: dict[str, str]) -> str | None:
    parts = urlsplit(server)
    try:
        port = parts.port
    except ValueError:
        port = -1
    plain_server = (
        parts.scheme in ("http", "https")
        and parts.hostname is not None
        and _HOST.fullmatch(parts.hostname) is not None
        and port != -1
        and parts.username is None
        and parts.password is None
        and parts.path in ("", "/")
        and not parts.query
        and not parts.fragment
    )
    if not plain_server:
        errors["server"] = _("Enter the server's address, like https://ntfy.sh.")
    if not _NTFY_TOPIC.fullmatch(topic):
        errors["topic"] = _("Enter the topic name: letters, digits, hyphens and underscores only.")
    if "server" in errors or "topic" in errors:
        return None
    scheme = "ntfys" if parts.scheme == "https" else "ntfy"
    host = parts.hostname if port is None else f"{parts.hostname}:{port}"
    return f"{scheme}://{host}/{topic}"


def _email_address(
    host: str,
    port_text: str,
    user: str,
    password: str,
    sender: str,
    recipient: str,
    errors: dict[str, str],
) -> str | None:
    if not _HOST.fullmatch(host):
        errors["smtp_host"] = _("Enter the mail server's name, like smtp.example.com.")
    port = int(port_text) if port_text.isascii() and port_text.isdigit() else 0
    if not 1 <= port <= 65535:
        errors["smtp_port"] = _("Enter the mail server's port, like 587.")
    if not user:
        errors["smtp_user"] = _("Enter the user name for the mail server.")
    if not password:
        errors["smtp_password"] = _("Enter the password for the mail server.")
    if not _EMAIL.fullmatch(sender):
        errors["email_from"] = _("Enter the email address to send from.")
    if not _EMAIL.fullmatch(recipient):
        errors["email_to"] = _("Enter the email address to send to.")
    if errors:
        return None
    # Port 465 speaks TLS from the first byte; the other ports start plain and upgrade.
    mode = "ssl" if port == 465 else "starttls"
    return (
        f"mailtos://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}"
        f"?smtp={host}&from={quote(sender, safe='')}&to={quote(recipient, safe='')}&mode={mode}"
    )


def _telegram_address(token: str, chat_id: str, errors: dict[str, str]) -> str | None:
    if not _BOT_TOKEN.fullmatch(token):
        errors["bot_token"] = _("Enter the bot token BotFather gave you.")
    if not _CHAT_ID.fullmatch(chat_id):
        errors["chat_id"] = _("Enter the chat's ID: a number, or a name starting with @.")
    if "bot_token" in errors or "chat_id" in errors:
        return None
    return f"tgram://{token}/{chat_id}"


def _save_notifier(
    request: Request, settings: Settings, kind: NotifierKind, name: str, address: str
) -> None:
    """Store the notifier, its address sealed. For a plain ``def`` route."""
    sealed = seal(address, settings)
    with writing(request) as session:
        session.add(Notifier(user_id=LOCAL_USER_ID, kind=kind, name=name, address_sealed=sealed))


def _settings_page(
    request: Request,
    form: NotifierForm,
    status_code: int = 200,
    tested: NotifierRow | None = None,
) -> HTMLResponse:
    """The list and the form: in their panel for HTMX, in the whole Settings page otherwise.

    ``tested`` replaces its row to show a test's result. It reads the database: for a
    plain ``def`` route, or a worker thread.
    """
    state = request.app.state
    rows = load_rows(state.session_factory, state.settings)
    if tested is not None:
        rows = [tested if row.id == tested.id else row for row in rows]
    if is_htmx(request):
        return render(request, "_notifiers_panel.html", status_code, notifiers=rows, form=form)
    return routes_settings.settings_page(request, status_code, notifiers=rows, form=form)


@router.get(SETTINGS_PATH)
def notification_settings() -> RedirectResponse:
    """The old address of the list: for good, it is a section of the Settings page."""
    return RedirectResponse(SECTION_PATH, status_code=308)


@router.post(NOTIFIERS_PATH)
def create_notifier(
    request: Request,
    name: Annotated[str, Form()] = "",
    kind: Annotated[str, Form()] = "",
    server: Annotated[str, Form()] = "",
    topic: Annotated[str, Form()] = "",
    smtp_host: Annotated[str, Form()] = "",
    smtp_port: Annotated[str, Form()] = "",
    smtp_user: Annotated[str, Form()] = "",
    smtp_password: Annotated[str, Form()] = "",
    email_from: Annotated[str, Form()] = "",
    email_to: Annotated[str, Form()] = "",
    bot_token: Annotated[str, Form()] = "",
    chat_id: Annotated[str, Form()] = "",
    address: Annotated[list[str] | None, Form()] = None,
) -> Response:
    """Save a place to send alerts to. What is refused is said beside its field: 422.

    The form has two fields named ``address``, a webhook's and an Apprise one's, and
    a browser that runs no script sends both: the one that was filled in is taken.
    Nothing typed that is a secret (a password, a bot's token, either address) is
    written into the answer or into the log.
    """
    state = request.app.state
    settings: Settings = state.settings
    name = name.strip()
    filled = {one.strip() for one in address or () if one.strip()}
    typed_address = filled.pop() if len(filled) == 1 else ""
    # Why the address typed whole is refused before it is looked at, if it is. Two
    # that differ say nothing of which was meant: neither is taken.
    unusable: str | None = None
    if filled:
        unusable = _("Fill in one address only.")
    elif len(typed_address) > MAX_ADDRESS_LENGTH:
        unusable = _("Keep the address to {limit} characters or fewer.").format(
            limit=format_number(Decimal(MAX_ADDRESS_LENGTH), settings.locale)
        )
    errors: dict[str, str] = {}
    typed = NotifierForm(
        name=name,
        kind=kind if kind in _KINDS else "ntfy",
        server=server.strip() or DEFAULT_NTFY_SERVER,
        smtp_host=smtp_host.strip(),
        smtp_port=smtp_port.strip(),
        smtp_user=smtp_user.strip(),
        email_from=email_from.strip(),
        email_to=email_to.strip(),
        chat_id=chat_id.strip(),
        errors=errors,
    )

    built: str | None = None
    stored_as: NotifierKind = "apprise"
    if kind == "ntfy":
        built = _ntfy_address(server.strip(), topic.strip(), errors)
    elif kind == "email":
        built = _email_address(
            typed.smtp_host,
            typed.smtp_port,
            typed.smtp_user,
            smtp_password,
            typed.email_from,
            typed.email_to,
            errors,
        )
    elif kind == "telegram":
        built = _telegram_address(bot_token.strip(), typed.chat_id, errors)
    elif kind == "webhook":
        stored_as = "webhook"
        if unusable is not None:
            errors["webhook"] = unusable
        elif valid_webhook_address(typed_address):
            built = typed_address
        else:
            errors["webhook"] = _("Enter a web address starting with http:// or https://.")
    elif kind == "apprise":
        if unusable is not None:
            errors["apprise"] = unusable
        else:
            built = typed_address
    else:
        errors["kind"] = _("Choose ntfy, email, Telegram, a webhook or another Apprise address.")
    if stored_as == "apprise" and built is not None and not valid_apprise_address(built):
        built = None
        errors["address"] = _("Apprise doesn't know how to deliver to that address.")
    if not name or name == IN_APP_CHANNEL:
        errors["name"] = _("Give it a name, like Phone.")
    elif len(name) > MAX_NAME_LENGTH:
        errors["name"] = _("Keep the name to {limit} characters or fewer.").format(
            limit=format_number(Decimal(MAX_NAME_LENGTH), settings.locale)
        )

    if errors or built is None:
        return _settings_page(request, typed, 422)

    _save_notifier(request, settings, stored_as, name, built)
    if not is_htmx(request):
        return see_other(SECTION_PATH)
    return _settings_page(request, NotifierForm())


def _notifier_id(typed: str) -> int:
    """The id in a path. A 404 for what is no id."""
    if not _ID.fullmatch(typed):
        raise HTTPException(status_code=404)
    return int(typed)


def _load_for_test(
    session_factory: sessionmaker[Session], settings: Settings, notifier_id: int
) -> tuple[NotifierRow, str | None] | None:
    """The notifier's row and its address; no address if it cannot be unsealed."""
    with session_factory() as session:
        notifier = session.get(Notifier, notifier_id)
        if notifier is None:
            return None
        try:
            address: str | None = unseal(notifier.address_sealed, settings)
        except SecretError:
            address = None
        return _row(notifier, settings), address


@router.post(NOTIFIERS_PATH + "/{notifier_id}/test")
async def send_test(request: Request, notifier_id: str) -> HTMLResponse:
    """Send a test to one saved place, and say beside it what came of it.

    A test is not an alert: nothing is written to the log of notifications. Nothing
    is logged at all, and what is said of a failure has the address taken out of it.
    """
    state = request.app.state
    settings: Settings = state.settings
    found = await run_in_threadpool(
        _load_for_test, state.session_factory, settings, _notifier_id(notifier_id)
    )
    if found is None:
        raise HTTPException(status_code=404)
    row, address = found

    delivered = False
    if address is None:
        message = _("The saved address can't be read with the secret key Stocker has now.")
    else:
        title, body = _("Test from stocker"), _("This is a test from stocker.")
        # A webhook is sent a document, as it is for an alert; a push is sent the words.
        payload: dict[str, Any] | None = None
        if row.kind == "webhook":
            payload = {"event": "test", "title": title, "body": body, "link": None}
        try:
            notifier = state.data.build_notifier(row.kind, row.name, address)
            await asyncio.wait_for(
                notifier.send(title, body, payload=payload), settings.notify_timeout_seconds
            )
        except DeliveryError as error:
            message = redact(str(error), address)
        except TimeoutError:
            message = _("It did not answer in time.")
        else:
            delivered = True
            message = _("Delivered.")

    tested = NotifierRow(
        id=row.id,
        name=row.name,
        masked_address=row.masked_address,
        kind=row.kind,
        test_delivered=delivered,
        test_message=message,
    )
    if is_htmx(request):
        return render(request, "_notifier_row.html", notifier=tested)
    return await run_in_threadpool(_settings_page, request, NotifierForm(), 200, tested)


@router.delete(NOTIFIERS_PATH + "/{notifier_id}")
def delete_notifier(request: Request, notifier_id: str) -> Response:
    """Delete one saved place. What the log says was sent to it stays; what was still
    waiting to be sent to it is given up when its turn comes."""
    found = _notifier_id(notifier_id)
    with writing(request) as session:
        notifier = session.get(Notifier, found)
        if notifier is None:
            raise HTTPException(status_code=404)
        session.delete(notifier)
    return Response(status_code=200)


@dataclass(frozen=True)
class BellLine:
    """One notification as the bell lists it."""

    title: str
    body: str
    sent_at: datetime
    unread: bool
    # The page of the stock it is about. None when it is about none that is known.
    url: str | None


def _bell_asked_again(answer: HTMLResponse) -> HTMLResponse:
    """``answer``, also telling the page that what the bell shows has changed."""
    answer.headers["HX-Trigger"] = BELL_REFRESH
    return answer


def _bell(request: Request) -> HTMLResponse:
    """The bell: how many notifications are unread, and the newest of them all."""
    with request.app.state.session_factory() as session:
        unread = notifications_view.unread_count(session)
        entries = notifications_view.recent(session, limit=BELL_ENTRIES)
        zone = user_settings.time_zone(session)
    lines = [
        BellLine(
            title=entry.title,
            body=entry.body,
            sent_at=entry.sent_at,
            unread=not entry.read,
            url=None if entry.instrument_id is None else stock_url(entry.instrument_id),
        )
        for entry in entries
    ]
    return render(
        request, "_bell.html", unread=Decimal(unread), entries=lines, zone=zone, log_url=LOG_PATH
    )


@router.get("/notifications/bell")
def bell(request: Request) -> HTMLResponse:
    return _bell(request)


@router.post("/notifications/read")
def mark_all_read(request: Request) -> Response:
    """Mark every notification written into the app as read.

    The answer to HTMX is the bell, read again, and it says ``bell-refresh``: the bell
    of the page listens for that, so its count is right at once wherever on the page
    the request came from.
    """
    with writing(request) as session:
        session.execute(
            update(NotificationLog)
            .where(NotificationLog.channel == IN_APP_CHANNEL, NotificationLog.read_at.is_(None))
            .values(read_at=request.app.state.clock.now())
        )
    if not is_htmx(request):
        return see_other("/alerts")
    return _bell_asked_again(_bell(request))


# --- the notification log ------------------------------------------------------------------


def _entry_id(typed: str) -> int | None:
    """An id as it is sent. None for what is none."""
    return int(typed) if _ID.fullmatch(typed.strip()) else None


def _log(
    request: Request, status_code: int = 200, *, said: str | None = None, problem: str | None = None
) -> HTMLResponse:
    """The log, read again: its list alone for HTMX, in the whole page otherwise.

    ``said`` is what a delete just did; ``problem`` is why one was refused.
    """
    with request.app.state.session_factory() as session:
        rows = notifications_view.log_rows(
            session,
            limit=LOG_ENTRIES,
            locale=locale_of(request),
            now=request.app.state.clock.now(),
            zone=user_settings.time_zone(session),
        )
        total = notifications_view.log_size(session)
    template = "_log_rows.html" if is_htmx(request) else "notification_log.html"
    return render(
        request,
        template,
        status_code,
        rows=rows,
        shown=Decimal(len(rows)),
        total=Decimal(total),
        said=said,
        problem=problem,
    )


@router.get(LOG_PATH)
def notification_log(request: Request) -> HTMLResponse:
    """Every notification, each place it went and what came of it, the newest first."""
    return _log(request)


# Before the address of one entry: "delete" is no entry's id.
@router.post(LOG_PATH + "/delete")
def delete_entries(
    request: Request,
    ids: Annotated[list[str] | None, Form()] = None,
    every: Annotated[str, Form(alias="all")] = "",
) -> Response:
    """Delete the entries that are ticked, or every entry (``all=1``). No alert is
    touched: an entry only says what an alert did.

    An entry still waiting to be sent is not sent once it is deleted. With none
    ticked nothing is deleted: 422, and the sentence saying so beside the button. An
    id of no entry, and of one deleted meanwhile, is passed over.
    """
    everything = every == "1"
    ticked = {found for typed in ids or () if (found := _entry_id(typed)) is not None}
    if not everything and not ticked:
        return _log(request, 422, problem=_("Select at least one entry."))
    with writing(request) as session:
        wanted = delete(NotificationLog)
        if not everything:
            wanted = wanted.where(NotificationLog.id.in_(ticked))
        count: int = session.execute(wanted).rowcount  # type: ignore[attr-defined]
    if not is_htmx(request):
        return see_other(LOG_PATH)
    if everything:
        said = _("Every entry was deleted.")
    elif count:
        said = ngettext(
            "{count} entry was deleted.", "{count} entries were deleted.", count
        ).format(count=format_number(Decimal(count), locale_of(request)))
    else:
        said = _("Those entries were deleted already.")
    return _bell_asked_again(_log(request, said=said))


@router.delete(LOG_PATH + "/{entry_id}")
def delete_entry(request: Request, entry_id: str) -> Response:
    """Delete one entry of the log, and no alert. A 404 for one that is not there, so
    that a delete sent twice brings nothing back."""
    found = _entry_id(entry_id)
    if found is None:
        raise HTTPException(status_code=404)
    with writing(request) as session:
        entry = session.get(NotificationLog, found)
        if entry is None:
            raise HTTPException(status_code=404)
        session.delete(entry)
    if is_htmx(request):
        return _bell_asked_again(_log(request, said=_("The entry was deleted.")))
    return Response(status_code=200)
