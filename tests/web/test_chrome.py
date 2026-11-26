"""What every page loads beside its own content: the markets row, the banners and the
display-currency switch.

Every opening time here is a fact about the exchange it names, checked against the
calendar library on 2026-11-19. Times are in UTC.
"""

import html
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import time_machine
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.orm import Session, sessionmaker

from stocker.datalayer import DataLayer
from stocker.db.models import Instrument, InstrumentSymbol, NotificationLog, Transaction
from stocker.db.models import Notifier as NotifierRow
from stocker.db.session import ensure_local_user
from stocker.domain.errors import ProviderUnavailable, RateLimited
from stocker.domain.exchanges import Exchange, ExchangeTable, load_exchange_table
from stocker.domain.types import Split
from stocker.providers.fake import FakeProvider
from stocker.providers.health import Health
from stocker.services import pins, portfolios, user_settings, watchlists
from stocker.services.calendars import CalendarService, ExchangeStatus
from stocker.services.instruments import instrument_refs
from stocker.services.splits import SPLIT_CAUSE
from stocker.web.chrome import (
    Banner,
    Market,
    banners,
    currency_options,
    followed_mics,
    local_path,
    markets,
)

NOW = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)
HTMX = {"HX-Request": "true"}
# A Friday afternoon in New York, after London has closed.
FRIDAY = datetime(2026, 3, 6, 16, 30, tzinfo=UTC)
TABLE = load_exchange_table()


class FixedClock:
    def now(self) -> datetime:
        return datetime(2025, 11, 1, tzinfo=UTC)


@pytest.fixture(scope="module")
def calendars() -> Iterator[CalendarService]:
    """One service for the tests that only ask: each calendar is read once for them all."""
    yield CalendarService(TABLE, None, FixedClock())


def sentences(statuses: list[ExchangeStatus], now: datetime) -> list[str]:
    return [m.sentence for m in markets(statuses, TABLE, now, locale="en_GB")]


def status(
    mic: str, state: Any, next_change: datetime | None = None, **more: Any
) -> ExchangeStatus:
    values = {"closes_early": False, "unknown": None, **more}
    return ExchangeStatus(mic=mic, state=state, next_change=next_change, **values)


Follow = Callable[..., int]


@pytest.fixture
def follow(db: sessionmaker[Session]) -> Follow:
    """Store an instrument and follow it: ``how`` is held, watched, pinned or nothing."""

    def add(
        mic: str | None,
        how: str = "pinned",
        *,
        kind: str = "share",
        currency: str = "EUR",
        paid: str | None = None,
    ) -> int:
        with db.begin() as session:
            instrument = Instrument(
                kind=kind,
                mic=mic,
                ticker=f"ZZZ{mic or 'C'}{how[:1].upper()}",
                name="Made-up",
                quote_currency=currency,
                quote_unit_scale=1,
                created_at=NOW,
            )
            session.add(instrument)
            session.flush()
            if how == "pinned":
                pins.add_pin(session, instrument.id)
            elif how == "watched":
                watchlist = watchlists.find_watchlist(
                    session, "Made-up list"
                ) or watchlists.create_watchlist(session, "Made-up list", now=NOW)
                watchlists.add_item(session, watchlist.id, instrument.id, now=NOW)
            elif how == "held":
                portfolio = portfolios.find_portfolio(
                    session, "Made-up account"
                ) or portfolios.create_portfolio(session, "Made-up account", now=NOW)
                session.add(
                    Transaction(
                        user_id=1,
                        portfolio_id=portfolio.id,
                        instrument_id=instrument.id,
                        side="buy",
                        trade_date=date(2026, 1, 2),
                        quantity=Decimal("3"),
                        price=Decimal("10"),
                        fee_currency=currency,
                        paid_currency=paid or currency,
                        created_at=NOW,
                    )
                )
            return instrument.id

    return add


# --- the markets row: the sentences --------------------------------------------------------


def test_the_soonest_change_comes_first(calendars: CalendarService) -> None:
    statuses = [calendars.status(mic, FRIDAY) for mic in ("XLON", "XNYS", "XTKS")]
    row = markets(statuses, TABLE, FRIDAY, locale="en_GB")
    # New York closes at 21:00; Tokyo opens at 00:00 on Monday and London at 08:00.
    assert [m.sentence for m in row] == [
        "New York open, closes in 4h 30m",
        "Tokyo closed, opens in 2d 7h",
        "London closed, opens in 2d 15h",
    ]
    assert row[0] == Market(mic="XNYS", open=True, sentence="New York open, closes in 4h 30m")
    assert [m.open for m in row] == [True, False, False]


def test_exchanges_that_change_together_are_in_the_order_of_their_names() -> None:
    at = FRIDAY + timedelta(hours=1)
    row = [status(mic, "closed", at) for mic in ("XLON", "XFRA", "XETR", "XPAR")]
    assert sentences(row, FRIDAY) == [
        "Frankfurt closed, opens in 1h 00m",
        "Frankfurt (Xetra) closed, opens in 1h 00m",
        "London closed, opens in 1h 00m",
        "Paris closed, opens in 1h 00m",
    ]


def test_a_lunch_break_and_an_early_close_are_said(calendars: CalendarService) -> None:
    lunch = datetime(2026, 3, 2, 3, 0, tzinfo=UTC)
    assert sentences([calendars.status("XTKS", lunch)], lunch) == [
        "Tokyo on its break, reopens in 30m"
    ]
    # Christmas Eve, when London closes at 12:30.
    eve = datetime(2025, 12, 24, 10, 0, tzinfo=UTC)
    (london,) = markets([calendars.status("XLON", eve)], TABLE, eve, locale="en_GB")
    assert london.sentence == "London open, closes early in 2h 30m" and london.open


def test_a_break_is_not_open_and_a_holiday_is_named(calendars: CalendarService) -> None:
    lunch = datetime(2026, 3, 2, 3, 0, tzinfo=UTC)
    # The 2nd of March 2026 is a holiday in Seoul, in place of the 1st, a Sunday.
    row = markets(
        [calendars.status(mic, lunch) for mic in ("XKRX", "XTKS")], TABLE, lunch, locale="en_GB"
    )
    assert [(m.sentence, m.open) for m in row] == [
        ("Tokyo on its break, reopens in 30m", False),
        ("Seoul closed for a holiday, opens in 21h 00m", False),
    ]


def test_an_exchange_with_no_calendar_reads_unknown_and_sorts_last(
    calendars: CalendarService,
) -> None:
    past_the_end = datetime(2027, 12, 24, 10, 0, tzinfo=UTC)
    assert sentences([calendars.status("XLON", past_the_end)], past_the_end) == [
        "London: opening hours unknown, its calendar has run out"
    ]
    statuses = [calendars.status(mic, FRIDAY) for mic in ("XMUN", "XHAN", "XNYS")]
    row = markets(statuses, TABLE, FRIDAY, locale="en_GB")
    assert [(m.sentence, m.open) for m in row] == [
        ("New York open, closes in 4h 30m", True),
        ("Hanover: opening hours unknown", False),
        ("Munich: opening hours unknown", False),
    ]


def test_a_state_with_no_next_change_is_said_without_one() -> None:
    row = [
        status("XNYS", "open"),
        status("XLON", "open", closes_early=True),
        status("XTKS", "break"),
        status("XPAR", "closed"),
        status("XKRX", "holiday"),
    ]
    # In the order of their names, as none has a time to go by.
    assert sentences(row, FRIDAY) == [
        "London open, closes early",
        "New York open",
        "Paris closed",
        "Seoul closed for a holiday",
        "Tokyo on its break",
    ]


def test_an_exchange_goes_by_its_name_when_it_has_no_short_one_and_by_its_code_when_unknown() -> (
    None
):
    table = ExchangeTable(
        [
            Exchange(
                mic="XZZZ",
                name="Made-up Exchange",
                country="ZZ",
                timezone="UTC",
                currency="USD",
                calendar=None,
            )
        ]
    )
    row = markets(
        [status("XZZZ", "closed"), status("XQQQ", "unknown", unknown="no_calendar")],
        table,
        FRIDAY,
        locale="en_GB",
    )
    assert [m.sentence for m in row] == ["Made-up Exchange closed", "XQQQ: opening hours unknown"]


def test_a_change_that_is_due_this_second_is_not_a_negative_wait() -> None:
    assert sentences([status("XNYS", "open", FRIDAY - timedelta(seconds=1))], FRIDAY) == [
        "New York open, closes in 0m"
    ]


# --- the markets row: whose exchanges ------------------------------------------------------


def test_only_exchanges_of_what_is_held_watched_or_pinned(
    follow: Follow, db: sessionmaker[Session]
) -> None:
    follow("XMUN", "held")
    follow("XHAN", "watched")
    follow("XKUW", "pinned")
    follow("XMUN", "pinned")
    follow("XDFM", "stored and no more")
    follow(None, "pinned", kind="index")
    with db() as session:
        assert followed_mics(session) == ["XHAN", "XKUW", "XMUN"]


async def test_the_row_names_each_followed_exchange(client: AsyncClient, follow: Follow) -> None:
    follow("XMUN", "held")
    follow("XHAN", "watched")
    follow("XDFM", "stored and no more")
    r = await client.get("/chrome/markets")
    assert r.status_code == 200 and "<html" not in r.text
    assert r.text.count("<span>") == 2
    assert '<i class="dot"></i>Hanover: opening hours unknown' in r.text
    assert '<i class="dot"></i>Munich: opening hours unknown' in r.text
    assert "Dubai" not in r.text


async def test_the_row_says_what_the_calendar_says_at_this_moment(
    client: AsyncClient, follow: Follow
) -> None:
    # The clock is set before the first calendar is read: one is read from 30 days back.
    with time_machine.travel(FRIDAY, tick=False):
        follow("XNYS", "held")
        follow("XMUN", "pinned")
        r = await client.get("/chrome/markets")
    assert '<span><i class="dot open"></i>New York open, closes in 4h 30m</span>' in r.text
    assert r.text.index("New York") < r.text.index("Munich")


async def test_a_hidden_exchange_is_not_shown(
    client: AsyncClient, follow: Follow, db: sessionmaker[Session]
) -> None:
    follow("XMUN")
    follow("XHAN")
    with db.begin() as session:
        user_settings.set_hidden_exchanges(session, ["xmun"])
    with db() as session:
        assert followed_mics(session) == ["XHAN"]
    text = (await client.get("/chrome/markets")).text
    assert "Hanover" in text and "Munich" not in text


async def test_a_coin_is_never_in_the_markets_row(
    client: AsyncClient, follow: Follow, db: sessionmaker[Session]
) -> None:
    follow(None, "held", kind="crypto")
    # Whatever exchange it was stored with.
    follow("XMUN", "pinned", kind="crypto")
    with db() as session:
        assert followed_mics(session) == []
    assert (await client.get("/chrome/markets")).text == ""


async def test_nothing_followed_gives_an_empty_row(client: AsyncClient) -> None:
    r = await client.get("/chrome/markets")
    # Not even a space: the row takes no room while it is :empty.
    assert (r.status_code, r.text) == (200, "")


async def test_every_page_asks_for_its_furniture(client: AsyncClient) -> None:
    for path in ("/alerts", "/settings/notifications"):
        page = (await client.get(path)).text
        assert (
            '<div class="markets" id="markets" hx-get="/chrome/markets" '
            'hx-trigger="load, every 60s"></div>'
        ) in page
        assert (
            '<div id="banners" hx-get="/chrome/banners" hx-trigger="load, every 120s"></div>'
        ) in page
        assert '<div id="currency" hx-get="/chrome/currency" hx-trigger="load"></div>' in page


# --- the banners ---------------------------------------------------------------------------


def health(state: Any, blocked_until: datetime | None = None) -> Health:
    return Health(
        state=state,
        consecutive_failures=3,
        last_success_at=None,
        last_failure_at=NOW,
        last_error="ProviderUnavailable",
        blocked_until=blocked_until,
    )


def names(provider_id: str) -> str:
    return {"one": "Source One", "two": "Source Two", "three": "Source Three"}[provider_id]


def test_each_source_that_is_not_well_has_its_own_sentence(session: Session) -> None:
    board = {
        "two": health("backing_off", datetime(2026, 7, 3, 16, 35, tzinfo=UTC)),
        "one": health("failing"),
        "three": health("backing_off"),
        "four": health("ok"),
    }
    assert banners(session, board, names, locale="en_GB") == [
        Banner("health", "Source One is not answering, so prices may be old.", None),
        Banner("health", "Source Three asked us to wait. Prices may be old for a while.", None),
        # No time zone has been chosen, so the time is not passed off as the reader's own.
        Banner(
            "health",
            "Source Two asked us to wait until 16:35 UTC. Prices may be old until then.",
            None,
        ),
    ]


def test_a_time_to_wait_until_is_in_the_zone_that_was_chosen(session: Session) -> None:
    user_settings.set_time_zone(session, "Europe/London")
    board = {"two": health("backing_off", datetime(2026, 7, 3, 16, 35, tzinfo=UTC))}
    assert [b.sentence for b in banners(session, board, names, locale="en_GB")] == [
        "Source Two asked us to wait until 17:35. Prices may be old until then."
    ]


async def test_a_source_that_is_failing_is_named_in_the_banner(
    client: AsyncClient, app: FastAPI
) -> None:
    assert (await client.get("/chrome/banners")).text == ""
    for _ in range(3):
        app.state.data.health.failure("fake", ProviderUnavailable("made-up"))
    r = await client.get("/chrome/banners")
    assert r.status_code == 200 and "<html" not in r.text
    assert "Fake is not answering, so prices may be old." in r.text
    # A notice about a source is nothing to tick off.
    assert "Got it" not in r.text
    app.state.data.health.success("fake")
    assert (await client.get("/chrome/banners")).text == ""


async def test_a_source_that_is_not_in_use_is_not_in_the_banner(
    client: AsyncClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    app.state.data.health.failure("fake", RateLimited("made-up"))
    assert "Fake asked us to wait." in (await client.get("/chrome/banners")).text
    # The board keeps what it was told of a source that has since been switched off.
    monkeypatch.setattr(app.state.data.router, "provider", lambda provider_id: None)
    assert (await client.get("/chrome/banners")).text == ""


async def test_an_unread_split_notice_is_in_the_banner_until_it_is_seen(
    client: AsyncClient, db: sessionmaker[Session], add_entry: Callable[..., int]
) -> None:
    body = "Made-up plc split 4 for 1 on 2 Jan 2026. Your 3 shares are now 12."
    split = add_entry(cause=SPLIT_CAUSE, title="Made-up plc split 4 for 1", body=body, price=None)
    # One row for each place outside the app it was sent to: not shown a second time.
    add_entry(cause=SPLIT_CAUSE, channel="ntfy", body="Sent elsewhere <too>.", price=None)
    alert_fired = add_entry()

    r = await client.get("/chrome/banners")
    assert body in r.text and "Sent elsewhere" not in r.text and "rose to" not in r.text
    assert r.text.count("Got it") == 1
    assert 'action="/banners/splits/seen"' in r.text

    r = await client.post("/banners/splits/seen", headers=HTMX)
    assert (r.status_code, r.text) == (200, "")
    assert (await client.get("/chrome/banners")).text == ""
    with db() as session:
        # The row is still there, read; an alert that fired is for the bell to clear.
        seen = session.get(NotificationLog, split)
        assert seen is not None and seen.read_at is not None and seen.body == body
        fired = session.get(NotificationLog, alert_fired)
        assert fired is not None and fired.read_at is None


async def test_several_split_notices_have_one_button_and_keep_their_order(
    client: AsyncClient, add_entry: Callable[..., int]
) -> None:
    add_entry(cause=SPLIT_CAUSE, body="The later <one>.", price=None, sent_at=NOW)
    add_entry(
        cause=SPLIT_CAUSE, body="The earlier one.", price=None, sent_at=NOW - timedelta(days=1)
    )
    text = (await client.get("/chrome/banners")).text
    assert text.index("The earlier one.") < text.index("The later &lt;one&gt;.")
    assert text.count("Got it") == 1


async def test_seeing_the_splits_without_htmx_goes_back_to_a_page(
    client: AsyncClient, add_entry: Callable[..., int]
) -> None:
    add_entry(cause=SPLIT_CAUSE, body="A split.", price=None)
    r = await client.post("/banners/splits/seen")
    assert (r.status_code, r.headers["location"]) == (303, "/")
    assert (await client.get("/chrome/banners")).text == ""


async def test_mark_all_as_read_under_the_bell_clears_the_split_notices_too(
    client: AsyncClient, add_entry: Callable[..., int]
) -> None:
    add_entry(cause=SPLIT_CAUSE, body="A split.", price=None)
    await client.post("/notifications/read", headers=HTMX)
    assert (await client.get("/chrome/banners")).text == ""


async def a_held_stock_splits(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider, follow: Follow
) -> str:
    """Three shares of a made-up stock, held since January, split 4 for 1 yesterday, and
    stocker has just heard of it. Returns the sentence its notice should say."""
    instrument_id = follow(None, "held")
    yesterday = data.clock.now().date() - timedelta(days=1)
    with db.begin() as session:
        ticker = session.get_one(Instrument, instrument_id).ticker
        session.add(InstrumentSymbol(instrument_id=instrument_id, provider="fake", symbol=ticker))
        session.flush()
        ref = instrument_refs(session, [instrument_id])[instrument_id]
    fake_provider.set_splits(
        ticker, [Split(ex_date=yesterday, ratio_from=1, ratio_to=4, source="fake")]
    )
    synced = await data.splits.sync(ref)
    assert synced.notices == 1
    return f"{ticker} split 4 for 1 on "


async def test_the_notice_shows_in_the_banner_and_under_the_bell(
    client: AsyncClient,
    data: DataLayer,
    db: sessionmaker[Session],
    fake_provider: FakeProvider,
    follow: Follow,
) -> None:
    said = await a_held_stock_splits(data, db, fake_provider, follow)

    banner = (await client.get("/chrome/banners")).text
    assert said in banner and "Your 3 shares are now 12." in banner
    assert banner.count("Got it") == 1
    bell = (await client.get("/notifications/bell")).text
    assert 'data-unread="1"' in bell
    assert "Made-up split 4 for 1" in bell and "Your 3 shares are now 12." in bell
    # No notifier is saved: the notice is in the app alone.
    with db() as session:
        assert [row.channel for row in session.query(NotificationLog)] == ["in_app"]


async def test_the_banner_shows_the_notice_once_however_many_channels_it_went_to(
    client: AsyncClient,
    data: DataLayer,
    db: sessionmaker[Session],
    fake_provider: FakeProvider,
    follow: Follow,
) -> None:
    with db.begin() as session:
        ensure_local_user(session)
        for name in ("phone", "mail"):
            # Never unsealed: a sync leaves the notice waiting and sends nothing.
            session.add(NotifierRow(user_id=1, kind="apprise", name=name, address_sealed="sealed"))

    said = await a_held_stock_splits(data, db, fake_provider, follow)

    with db() as session:
        assert sorted(row.channel for row in session.query(NotificationLog)) == [
            "in_app",
            "mail",
            "phone",
        ]
    banner = (await client.get("/chrome/banners")).text
    assert banner.count(said) == 1 and banner.count("Got it") == 1
    bell = (await client.get("/notifications/bell")).text
    assert 'data-unread="1"' in bell and bell.count(said) == 1
    await client.post("/banners/splits/seen", headers=HTMX)
    assert (await client.get("/chrome/banners")).text == ""


# --- the display currency ------------------------------------------------------------------


def test_the_currencies_on_offer_are_those_in_use_and_four_everyone_knows(
    follow: Follow, db: sessionmaker[Session]
) -> None:
    with db() as session:
        assert currency_options(session) == ("USD", ["EUR", "GBP", "JPY"])
    follow("XMUN", "held", currency="SEK", paid="CHF")
    follow("XHAN", "held", currency="GBP")
    # Quoted in a currency nothing was traded in: not on offer.
    follow("XKUW", "pinned", currency="KWD")
    with db.begin() as session:
        user_settings.set_display_currency(session, "NOK")
    with db() as session:
        assert currency_options(session) == ("NOK", ["CHF", "EUR", "GBP", "JPY", "SEK", "USD"])


async def test_the_switch_offers_each_currency_once_and_comes_back_to_the_page_it_is_on(
    client: AsyncClient,
) -> None:
    r = await client.get(
        "/chrome/currency",
        headers={**HTMX, "HX-Current-URL": "http://localhost/alerts?show=fired#top"},
    )
    assert r.status_code == 200 and "<html" not in r.text
    assert '<form class="switch" method="post" action="/display-currency"' in r.text
    assert '<input type="hidden" name="next" value="/alerts?show=fired">' in r.text
    assert '<option value="USD" selected>Show in USD</option>' in r.text
    for code in ("EUR", "GBP", "JPY"):
        assert r.text.count(f'<option value="{code}">Show in {code}</option>') == 1
    assert r.text.count("<option") == 5
    assert '<option value="">Another currency</option>' in r.text
    assert 'name="other"' in r.text and 'maxlength="3"' in r.text


@pytest.mark.parametrize(
    "current_url", [None, "http://evil.example//evil.example", "nonsense", "http://[bad"]
)
async def test_the_switch_goes_home_when_it_cannot_tell_which_page_it_is_on(
    client: AsyncClient, current_url: str | None
) -> None:
    headers = {} if current_url is None else {"HX-Current-URL": current_url}
    r = await client.get("/chrome/currency", headers=headers)
    assert '<input type="hidden" name="next" value="/">' in r.text


async def test_changing_the_display_currency_sticks_and_goes_back_where_it_came_from(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    r = await client.post("/display-currency", data={"currency": "GBP", "next": "/holdings"})
    assert (r.status_code, r.headers["location"]) == (303, "/holdings")
    with db() as s:
        assert user_settings.display_currency(s) == "GBP"
    assert (
        '<option value="GBP" selected>Show in GBP</option>'
        in (await client.get("/chrome/currency")).text
    )


async def test_a_currency_that_is_not_listed_can_be_typed(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    r = await client.post(
        "/display-currency", data={"currency": "", "other": " NOK ", "next": "/alerts"}
    )
    assert (r.status_code, r.headers["location"]) == (303, "/alerts")
    with db() as s:
        assert user_settings.display_currency(s) == "NOK"


async def test_htmx_is_told_to_load_the_page_again_and_not_to_swap_it_into_the_bar(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    r = await client.post(
        "/display-currency", data={"currency": "JPY", "next": "/alerts"}, headers=HTMX
    )
    assert (r.status_code, r.headers["HX-Redirect"], r.text) == (204, "/alerts", "")
    with db() as s:
        assert user_settings.display_currency(s) == "JPY"


@pytest.mark.parametrize(
    ("code", "said"),
    [
        ("GBp", "GBp is not a currency figures can be shown in. Write a code like GBP or JPY."),
        ("XYZ1", "XYZ1 is not a currency figures can be shown in. Write a code like GBP or JPY."),
        ("<b>", "&lt;b&gt; is not a currency figures can be shown in. Write a code like GBP"),
        ("", "Write a currency code like GBP or JPY."),
    ],
)
async def test_a_code_that_is_not_a_currency_is_refused_and_nothing_changes(
    client: AsyncClient, db: sessionmaker[Session], code: str, said: str
) -> None:
    with db.begin() as s:
        user_settings.set_display_currency(s, "EUR")
    for data in ({"currency": code}, {"currency": "", "other": code}):
        r = await client.post("/display-currency", data={**data, "next": "/alerts"})
        assert r.status_code == 422
        assert said in r.text
        # The form again, with the page to go back to kept and the mistake marked.
        assert '<input type="hidden" name="next" value="/alerts">' in r.text
        assert 'aria-invalid="true"' in r.text and 'role="alert"' in r.text
        # What was typed is still in the box, to be put right.
        assert f'name="other" value="{html.escape(code)}"' in r.text
        with db() as s:
            assert user_settings.display_currency(s) == "EUR"


@pytest.mark.parametrize(
    "elsewhere",
    [
        "//evil.example",
        "https://evil.example",
        "/\\evil.example",
        "\\\\evil.example",
        "/alerts//evil.example",
        "alerts",
        "",
        "/alerts\r\nSet-Cookie: a=b",
        "javascript:alert(1)",
    ],
)
async def test_next_cannot_send_the_browser_elsewhere(client: AsyncClient, elsewhere: str) -> None:
    assert local_path(elsewhere) == "/"
    r = await client.post("/display-currency", data={"currency": "GBP", "next": elsewhere})
    assert (r.status_code, r.headers["location"]) == (303, "/")
    r = await client.post(
        "/display-currency", data={"currency": "GBP", "next": elsewhere}, headers=HTMX
    )
    assert r.headers["HX-Redirect"] == "/"


def test_a_path_on_this_site_is_kept_whole() -> None:
    assert local_path("/stocks/3?range=1y") == "/stocks/3?range=1y"
    assert local_path(None) == "/"


async def test_the_display_currency_is_not_changed_from_another_website(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    for path in ("/display-currency", "/banners/splits/seen"):
        r = await client.post(
            path, data={"currency": "GBP"}, headers={"Origin": "http://evil.example"}
        )
        assert r.status_code == 403
    with db() as s:
        assert user_settings.display_currency(s) == "USD"
