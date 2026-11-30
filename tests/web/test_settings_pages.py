"""The Settings page: one page of sections, each its own form, and what the install was
started with, shown and never changed.

Every symbol, name and price is made up. Times are in UTC.
"""

import re
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal as D
from html import unescape
from pathlib import Path

import pytest
from fastapi import FastAPI
from golden_dashboard import store_golden_dashboard
from httpx import AsyncClient
from sqlalchemy.orm import Session, sessionmaker
from test_access_gate import PLAIN, browser, sign_in

from stocker.config import Settings
from stocker.db.models import Instrument, Setting
from stocker.domain.exchanges import Exchange, ExchangeTable
from stocker.main import create_app
from stocker.providers.fake import FakeProvider
from stocker.services import pins, user_settings
from stocker.services.dividends import add_manual
from stocker.web import routes_settings, settings_view
from stocker.web.chrome import exchanges_followed, followed_mics

NOW = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)
HX = {"HX-Request": "true"}
# Long enough to be a key, and nothing a page would say by chance.
KEY = "k" * 40

LOOK = {"theme": "light", "time_zone": "UTC", "display": "USD"}
EVERY_SECTION = ("totals", "pins", "alerts", "watchlists", "portfolios")
SHOWS = {"sold_line": "1", "section": list(EVERY_SECTION)}

Pin = Callable[[str], int]


def text_of(html: str) -> str:
    """What a page says, with its tags taken out and its spaces brought together."""
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))


def section(html: str, element_id: str) -> str:
    """The section with ``element_id``, to where it closes."""
    assert f'<section id="{element_id}"' in html
    return html.split(f'<section id="{element_id}"', 1)[1].split("</section>", 1)[0]


def box(html: str, name: str, value: str = "1") -> str:
    """The checkbox or radio button that sends ``name`` as ``value``."""
    found = re.search(
        rf'<input type="(?:checkbox|radio)" name="{name}" value="{value}"[^>]*>', html
    )
    assert found is not None, (name, value)
    return found.group(0)


def ticked(html: str, name: str, value: str = "1") -> bool:
    return " checked" in box(html, name, value)


def stored(db: sessionmaker[Session], key: str) -> object:
    with db() as session:
        row = session.get(Setting, (1, key))
        return None if row is None else row.value


@pytest.fixture
def pin(db: sessionmaker[Session]) -> Pin:
    """Store a made-up share of the exchange ``mic``, pinned, so that the exchange is followed."""

    def add(mic: str) -> int:
        with db.begin() as session:
            instrument = Instrument(
                kind="share",
                mic=mic,
                ticker=f"ZZZ{mic}",
                name="Made-up",
                quote_currency="EUR",
                quote_unit_scale=1,
                created_at=NOW,
            )
            session.add(instrument)
            session.flush()
            pins.add_pin(session, instrument.id)
            return instrument.id

    return add


# --- the page, and where it is ---------------------------------------------------------------


async def test_the_nav_goes_to_settings_and_the_old_address_follows(client: AsyncClient) -> None:
    home = (await client.get("/alerts")).text
    assert '<a href="/settings">Settings</a>' in home
    assert "/settings/notifications" not in home
    r = await client.get("/settings/notifications")
    assert r.status_code == 308
    assert r.headers["location"] == "/settings#notifications"
    page = await client.get("/settings")
    assert page.status_code == 200
    assert '<a href="/settings" class="here" aria-current="page">Settings</a>' in page.text


def test_the_sections_are_the_eight_of_the_page_in_its_order() -> None:
    assert [(part.id, part.title) for part in settings_view.SECTIONS] == [
        ("look", "Look and times"),
        ("shows", "What the pages show"),
        ("alerts", "New alerts"),
        ("notifications", "Notifications"),
        ("sources", "Data sources"),
        ("access", "Access"),
        ("data", "Your data"),
        ("install", "This install"),
    ]
    # A section that is on the page is one of them.
    assert set(routes_settings.TEMPLATES) <= {part.id for part in settings_view.SECTIONS}


async def test_the_page_has_every_section_in_order(client: AsyncClient) -> None:
    html = (await client.get("/settings")).text
    built = [part for part in settings_view.SECTIONS if part.id in routes_settings.TEMPLATES]
    assert {"look", "shows", "notifications", "install"} <= {part.id for part in built}
    assert re.findall(r'<section id="([a-z]+)"', html) == [part.id for part in built]
    # The list at the top leads to each, in the same order, and to nothing that is not there.
    jump = html.split('<nav class="jump"', 1)[1].split("</nav>", 1)[0]
    assert re.findall(r'<a href="#([a-z]+)">([^<]+)</a>', jump) == [
        (part.id, part.title) for part in built
    ]
    for part in built:
        assert f'<h2 id="{part.id}-title">{part.title}</h2>' in section(html, part.id)
    assert html.index('<nav class="jump"') < html.index("<section")
    # The notifications panel is in its section, whole.
    assert 'id="notifiers-panel"' in section(html, "notifications")
    assert "Add a place to send alerts" in section(html, "notifications")


async def test_each_setting_shows_what_is_stored(
    client: AsyncClient, db: sessionmaker[Session], pin: Pin
) -> None:
    html = (await client.get("/settings")).text
    # Nothing set: every default.
    assert ticked(html, "theme", "light") and not ticked(html, "theme", "dark")
    assert not ticked(html, "up_is_red")
    assert re.search(r'<input [^>]*name="time_zone"[^>]*value="UTC"', html)
    assert '<option value="USD" selected>' in html
    assert not ticked(html, "count_dividends") and ticked(html, "sold_line")
    assert not ticked(html, "paid_gain")
    assert all(ticked(html, "section", name) for name in EVERY_SECTION)

    pin("XMUN")
    pin("XHAN")
    with db.begin() as session:
        user_settings.set_theme(session, "system")
        user_settings.set_up_is_red(session, True)
        user_settings.set_time_zone(session, "Europe/Berlin")
        user_settings.set_display_currency(session, "JPY")
        user_settings.set_count_dividends_in_gains(session, True)
        user_settings.set_hide_sold_line(session, True)
        user_settings.set_show_paid_gain(session, True)
        user_settings.set_section_shown(session, "pins", False)
        user_settings.set_hidden_exchanges(session, ["XMUN"])
    html = (await client.get("/settings")).text
    assert ticked(html, "theme", "system") and not ticked(html, "theme", "light")
    assert ticked(html, "up_is_red")
    assert re.search(r'<input [^>]*name="time_zone"[^>]*value="Europe/Berlin"', html)
    assert '<option value="JPY" selected>' in html and '<option value="USD">' in html
    assert ticked(html, "count_dividends") and not ticked(html, "sold_line")
    assert ticked(html, "paid_gain")
    assert not ticked(html, "section", "pins") and ticked(html, "section", "totals")
    assert ticked(html, "exchange", "XHAN") and not ticked(html, "exchange", "XMUN")
    said = text_of(section(html, "shows"))
    assert "Hanover" in said and "Munich" in said
    assert "Off: dividends are listed on their own line. On: they are part of every gain." in said


async def test_the_time_zone_field_offers_every_zone_this_machine_knows(
    client: AsyncClient,
) -> None:
    html = (await client.get("/settings")).text
    zones = html.split("<datalist", 1)[1].split("</datalist>")[0]
    offered = re.findall(r'<option value="([^"]+)">', zones)
    assert offered == sorted(offered) and len(offered) > 300
    assert "Asia/Tokyo" in offered and "UTC" in offered
    assert all(user_settings.is_time_zone(zone) for zone in offered)


# --- look and times --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "value", "reads"),
    [
        ("theme", "dark", lambda s: user_settings.theme(s) == "dark"),
        ("theme", "system", lambda s: user_settings.theme(s) == "system"),
        ("up_is_red", "1", lambda s: user_settings.up_is_red(s) is True),
        ("time_zone", "Asia/Tokyo", lambda s: user_settings.time_zone(s) == "Asia/Tokyo"),
        ("display", "GBP", lambda s: user_settings.display_currency(s) == "GBP"),
    ],
)
async def test_saving_the_look_stores_it(
    client: AsyncClient,
    db: sessionmaker[Session],
    field: str,
    value: str,
    reads: Callable[[Session], bool],
) -> None:
    with db() as session:
        assert not reads(session)
    r = await client.post("/settings/look", data={**LOOK, field: value})
    assert r.status_code == 303 and r.headers["location"] == "/settings#look"
    with db() as session:
        assert reads(session)
        # And nothing else moved.
        assert (user_settings.theme(session) == "light") == (field != "theme")
        assert user_settings.up_is_red(session) == (field == "up_is_red")
        assert (user_settings.time_zone(session) == "UTC") == (field != "time_zone")
        assert (user_settings.display_currency(session) == "USD") == (field != "display")


async def test_saving_the_time_zone_alone_answers_its_part_saying_saved(
    client: AsyncClient,
) -> None:
    r = await client.post("/settings/look", data={**LOOK, "time_zone": "Asia/Tokyo"}, headers=HX)
    assert r.status_code == 200 and "<html" not in r.text and "HX-Redirect" not in r.headers
    assert r.text.lstrip().startswith('<div id="settings-look"')
    assert "Saved." in text_of(r.text)
    assert re.search(r'<input [^>]*name="time_zone"[^>]*value="Asia/Tokyo"', r.text)
    # The page itself does not say so again.
    assert "Saved." not in text_of((await client.get("/settings")).text)


@pytest.mark.parametrize("zone", ["Mars/Olympus", "", "  ", "Europe", "../etc/passwd"])
async def test_a_time_zone_that_is_none_is_refused_beside_its_field(
    client: AsyncClient, db: sessionmaker[Session], zone: str
) -> None:
    typed = {**LOOK, "theme": "dark", "up_is_red": "1", "display": "GBP", "time_zone": zone}
    for headers in (HX, {}):
        r = await client.post("/settings/look", data=typed, headers=headers)
        assert r.status_code == 422
        assert ("<html" in r.text) == (not headers)
        look = r.text if headers else section(r.text, "look")
        field = look.split('for="settings-time-zone"', 1)[1].split("</div>", 1)[0]
        assert 'aria-invalid="true"' in field
        assert "Enter a time zone this stocker knows, like Europe/London." in text_of(field)
        assert "Saved." not in text_of(r.text)
        # What was chosen beside it is still chosen, and nothing of it was stored.
        assert ticked(look, "theme", "dark") and ticked(look, "up_is_red")
        assert '<option value="GBP" selected>' in look
    for key in ("theme", "up_is_red", "time_zone", "display_currency"):
        assert stored(db, key) is None


@pytest.mark.parametrize(
    ("field", "value", "sentence"),
    [
        ("theme", "sepia", "Choose light, dark, or as this device has it."),
        ("theme", "", "Choose light, dark, or as this device has it."),
        ("display", "GBp", "GBp is not a currency totals can be shown in."),
        ("display", "", "Choose the currency totals are shown in."),
    ],
)
async def test_a_theme_or_a_currency_that_is_none_is_refused(
    client: AsyncClient, db: sessionmaker[Session], field: str, value: str, sentence: str
) -> None:
    typed = {**LOOK, "time_zone": "Asia/Tokyo", field: value}
    r = await client.post("/settings/look", data=typed, headers=HX)
    assert r.status_code == 422 and sentence in text_of(r.text)
    for key in ("theme", "up_is_red", "time_zone", "display_currency"):
        assert stored(db, key) is None


@pytest.mark.parametrize(
    "changed", [{"theme": "dark"}, {"up_is_red": "1"}, {"display": "GBP"}, {"theme": "system"}]
)
async def test_a_change_of_theme_asks_for_the_whole_page_again(
    client: AsyncClient, changed: dict[str, str]
) -> None:
    r = await client.post("/settings/look", data={**LOOK, **changed}, headers=HX)
    assert (r.status_code, r.text) == (204, "")
    assert r.headers["HX-Redirect"] == "/settings#look"
    # Going to an address that differs only after the # loads nothing: the page is
    # told to load itself again as well.
    assert r.headers["HX-Refresh"] == "true"
    css = (await client.get("/chrome/look.css")).text
    assert bool(css) == ("display" not in changed)
    # The same sent again changes nothing, and asks for no page.
    again = await client.post("/settings/look", data={**LOOK, **changed}, headers=HX)
    assert again.status_code == 200 and "Saved." in text_of(again.text)


# --- what the pages show ---------------------------------------------------------------------


async def test_counting_dividends_is_off_until_ticked_and_changes_the_gain_shown(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    with db.begin() as session:
        user_settings.set_display_currency(session, "GBP")
        ids = store_golden_dashboard(session, fake_provider, provider="fake")
        add_manual(
            session,
            portfolio_id=ids.a,
            instrument_id=ids.zzze,
            ex_date=date(2025, 6, 2),
            currency="GBP",
            per_share=D(1),
            shares_held=D(20),
            received_total=D(20),
            now=datetime(2026, 1, 2, tzinfo=UTC),
        )

    def totals(html: str) -> str:
        return text_of(html.split('id="totals"', 1)[1].split("</section>")[0])

    assert not ticked((await client.get("/settings")).text, "count_dividends")
    before = totals((await client.get("/holdings")).text)
    # The golden gain, £510.00, and the £20.00 of dividends on a line of its own.
    assert "£510.00" in before and "£530.00" not in before
    assert "Dividends received £20.00" in before and "counted in the gains above" not in before

    r = await client.post("/settings/shows", data={**SHOWS, "count_dividends": "1"}, headers=HX)
    assert r.status_code == 200 and "Saved." in text_of(r.text)
    assert ticked(r.text, "count_dividends")
    after = totals((await client.get("/holdings")).text)
    # 510.00 + 20.00 = 530.00.
    assert "£530.00" in after and "£510.00" not in after
    assert "Dividends received £20.00 counted in the gains above" in after

    await client.post("/settings/shows", data=SHOWS, headers=HX)
    assert totals((await client.get("/holdings")).text) == before


async def test_hiding_an_exchange_takes_it_off_the_markets_row(
    client: AsyncClient, db: sessionmaker[Session], pin: Pin
) -> None:
    pin("XMUN")
    pin("XHAN")
    row = (await client.get("/chrome/markets")).text
    assert "Munich" in row and "Hanover" in row
    listed = {"listed": ["XHAN", "XMUN"]}
    r = await client.post("/settings/shows", data={**SHOWS, **listed, "exchange": ["XHAN"]})
    assert r.status_code == 303 and r.headers["location"] == "/settings#shows"
    assert stored(db, "hidden_exchanges") == ["XMUN"]
    row = (await client.get("/chrome/markets")).text
    assert "Munich" not in row and "Hanover" in row


async def test_a_hidden_exchange_is_still_listed_to_be_shown_again(
    client: AsyncClient, db: sessionmaker[Session], pin: Pin
) -> None:
    pin("XMUN")
    pin("XHAN")
    with db.begin() as session:
        user_settings.set_hidden_exchanges(session, ["XMUN"])
    with db() as session:
        assert followed_mics(session) == ["XHAN"]
        assert exchanges_followed(session) == ["XHAN", "XMUN"]
    shows = section((await client.get("/settings")).text, "shows")
    assert not ticked(shows, "exchange", "XMUN") and ticked(shows, "exchange", "XHAN")
    assert shows.count('name="listed"') == 2
    assert "Show in the markets row" in text_of(shows)

    listed = {"listed": ["XHAN", "XMUN"]}
    await client.post("/settings/shows", data={**SHOWS, **listed, "exchange": ["XHAN", "XMUN"]})
    assert stored(db, "hidden_exchanges") == []
    assert "Munich" in (await client.get("/chrome/markets")).text


async def test_with_only_a_coin_followed_the_page_does_not_say_nothing_is_followed(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    # A coin is pinned: something is followed, and it trades on no exchange.
    with db.begin() as session:
        coin = Instrument(
            kind="crypto",
            mic="CRYPTO",
            ticker="ZZZ-USD",
            name="Made-up",
            quote_currency="USD",
            quote_unit_scale=1,
            created_at=NOW,
        )
        session.add(coin)
        session.flush()
        pins.add_pin(session, coin.id)
    said = text_of(section((await client.get("/settings")).text, "shows"))
    assert "Nothing is held, watched or pinned yet" not in said
    assert (
        "Nothing held, watched or pinned here trades on an exchange, so there is no "
        "exchange to show."
    ) in said


async def test_an_exchange_followed_no_longer_is_dropped_on_the_next_save(
    client: AsyncClient, db: sessionmaker[Session], pin: Pin
) -> None:
    pin("XMUN")
    gone = pin("XHAN")
    with db.begin() as session:
        user_settings.set_hidden_exchanges(session, ["XHAN", "XMUN"])
        pins.remove_pin(session, gone)
    shows = section((await client.get("/settings")).text, "shows")
    assert "Hanover" not in text_of(shows) and "Munich" in text_of(shows)
    await client.post("/settings/shows", data={**SHOWS, "listed": ["XMUN"]})
    assert stored(db, "hidden_exchanges") == ["XMUN"]


async def test_an_exchange_followed_since_the_page_was_read_is_not_hidden_by_a_save(
    client: AsyncClient, db: sessionmaker[Session], pin: Pin
) -> None:
    pin("XMUN")
    # The form was read when only Munich was followed; Hanover came after, and one
    # hidden before the page knew of it stays hidden.
    pin("XHAN")
    pin("XKUW")
    with db.begin() as session:
        user_settings.set_hidden_exchanges(session, ["XKUW"])
    await client.post("/settings/shows", data={**SHOWS, "listed": ["XMUN"], "exchange": ["XMUN"]})
    assert stored(db, "hidden_exchanges") == ["XKUW"]
    with db() as session:
        assert followed_mics(session) == ["XHAN", "XMUN"]


async def test_hiding_a_dashboard_section_here_hides_it_there(client: AsyncClient) -> None:
    home = (await client.get("/")).text
    assert 'id="portfolios"' in home and 'id="totals"' in home
    kept = [name for name in EVERY_SECTION if name not in ("portfolios", "totals")]
    r = await client.post("/settings/shows", data={**SHOWS, "section": kept}, headers=HX)
    assert r.status_code == 200
    assert not ticked(r.text, "section", "portfolios") and ticked(r.text, "section", "alerts")
    home = (await client.get("/")).text
    assert 'id="portfolios"' not in home and 'id="totals"' not in home
    assert 'id="alerts"' in home
    await client.post("/settings/shows", data=SHOWS)
    assert 'id="portfolios"' in (await client.get("/")).text


async def test_an_unticked_box_is_stored_as_off(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    with db.begin() as session:
        user_settings.set_up_is_red(session, True)
        user_settings.set_count_dividends_in_gains(session, True)
        user_settings.set_show_paid_gain(session, True)
    # A form sends nothing for a box that is not ticked.
    r = await client.post("/settings/look", data=LOOK)
    assert r.status_code == 303
    r = await client.post("/settings/shows", data={})
    assert r.status_code == 303
    with db() as session:
        assert user_settings.up_is_red(session) is False
        assert user_settings.count_dividends_in_gains(session) is False
        assert user_settings.show_paid_gain(session) is False
        # "Show the line for shares you sold", unticked, hides it.
        assert user_settings.hide_sold_line(session) is True
        assert user_settings.hidden_sections(session) == frozenset(EVERY_SECTION)
    html = (await client.get("/settings")).text
    assert not ticked(html, "sold_line") and not ticked(html, "section", "totals")


async def test_a_section_the_dashboard_does_not_have_is_passed_over(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    r = await client.post("/settings/shows", data={"section": ["totals", "nonsense", "pins"]})
    assert r.status_code == 303
    assert stored(db, "hidden_sections") == ["alerts", "portfolios", "watchlists"]


async def test_the_paid_gain_ticked_here_is_what_the_holdings_page_has(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    await client.post("/settings/shows", data={**SHOWS, "paid_gain": "1"})
    with db() as session:
        assert user_settings.show_paid_gain(session) is True
        assert user_settings.hide_sold_line(session) is False


# --- this install ----------------------------------------------------------------------------


def rows(install: settings_view.Install) -> dict[str, str]:
    """What each variable's row says, by the variable."""
    return {variable: value for _what, variable, value in install.rows}


def test_this_install_says_each_thing_in_words(settings: Settings) -> None:
    said = rows(settings_view.install(settings, password_set=False))
    assert list(said) == [
        "STOCKER_PUBLIC_URL",
        "STOCKER_ALLOWED_HOSTS",
        "STOCKER_ALERT_INTERVAL_SECONDS",
        "STOCKER_PAGE_REFRESH_SECONDS",
        "STOCKER_SECRET_KEY",
        "STOCKER_PASSWORD",
        "STOCKER_DATA_DIR",
        "",
    ]
    assert said["STOCKER_PUBLIC_URL"] == (
        "Not set: a link in a push is left out, and a webhook's link is a path."
    )
    # The fixture runs no scheduler.
    assert said["STOCKER_ALERT_INTERVAL_SECONDS"] == (
        "Alerts are not checked by this stocker (STOCKER_SCHEDULER_ENABLED is off)."
    )
    assert said["STOCKER_SECRET_KEY"] == (
        "Saved keys and addresses are not encrypted. They are as safe as the data "
        "folder's permissions keep them."
    )
    assert said["STOCKER_DATA_DIR"] == str(Path(settings.data_dir).resolve())
    assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+\S*", said[""])

    told = settings.model_copy(
        update={
            "public_url": "https://stocks.example.net",
            "allowed_hosts": ["stocks.example.net", "nas.lan"],
            "scheduler_enabled": True,
            "secret_key": KEY,
            "password_hash": "made-up",
        }
    )
    said = rows(settings_view.install(told, password_set=True))
    assert said["STOCKER_PUBLIC_URL"] == "https://stocks.example.net"
    assert said["STOCKER_ALLOWED_HOSTS"] == "stocks.example.net, nas.lan"
    assert "every 2 minutes" in said["STOCKER_ALERT_INTERVAL_SECONDS"]
    assert "every 2 minutes" in said["STOCKER_PAGE_REFRESH_SECONDS"]
    assert said["STOCKER_SECRET_KEY"] == "Saved keys and addresses are encrypted."
    # The variable that set it is the one named.
    assert "STOCKER_PASSWORD_HASH" in said and "STOCKER_PASSWORD" not in said
    assert KEY not in str(said) and "made-up" not in str(said)


@pytest.mark.parametrize(
    ("seconds", "words"),
    [
        (60, "every 1 minute."),
        (120, "every 2 minutes."),
        (3600, "every 60 minutes."),
        (30, "every 30 seconds."),
        (90, "every 90 seconds."),
        (61, "every 61 seconds."),
    ],
)
def test_an_interval_is_in_whole_minutes_when_it_is_one(
    settings: Settings, seconds: int, words: str
) -> None:
    told = settings.model_copy(
        update={
            "scheduler_enabled": True,
            "alert_interval_seconds": seconds,
            "page_refresh_seconds": seconds,
        }
    )
    said = rows(settings_view.install(told, password_set=False))
    assert said["STOCKER_ALERT_INTERVAL_SECONDS"] == f"Alerts are checked {words}"
    assert said["STOCKER_PAGE_REFRESH_SECONDS"] == (
        f"An open page asks for its prices again {words}"
    )


async def test_this_install_names_each_variable_and_shows_no_secret(settings: Settings) -> None:
    told = settings.model_copy(update={"secret_key": KEY, "password": PLAIN})
    app: FastAPI = create_app(told)
    async with app.router.lifespan_context(app), browser(app) as client:
        r = await client.get("/settings", headers=sign_in(app))
        assert r.status_code == 200
        install = section(r.text, "install")
        for variable in (
            "STOCKER_PUBLIC_URL",
            "STOCKER_ALLOWED_HOSTS",
            "STOCKER_ALERT_INTERVAL_SECONDS",
            "STOCKER_PAGE_REFRESH_SECONDS",
            "STOCKER_SECRET_KEY",
            "STOCKER_PASSWORD",
            "STOCKER_DATA_DIR",
        ):
            assert f"<code>{variable}</code>" in install
        said = text_of(install)
        assert "Saved keys and addresses are encrypted." in said
        assert "A password is set" in said
        assert str(Path(told.data_dir).resolve()) in said
        # Only whether each is set: neither value, anywhere on the page.
        assert KEY not in r.text and PLAIN not in unescape(r.text)
        # Read only: nothing in it is a field or a form.
        assert "<input" not in install and "<form" not in install


async def test_this_install_says_so_when_there_is_no_password(client: AsyncClient) -> None:
    said = text_of(section((await client.get("/settings")).text, "install"))
    assert "No password is set" in said
    assert "Saved keys and addresses are not encrypted." in said


def test_an_exchange_stocker_does_not_know_is_listed_by_its_code(session: Session) -> None:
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
    for mic in ("XZZZ", "XQQQ"):
        instrument = Instrument(
            kind="share",
            mic=mic,
            ticker=f"ZZZ{mic}",
            name="Made-up",
            quote_currency="USD",
            quote_unit_scale=1,
            created_at=NOW,
        )
        session.add(instrument)
        session.flush()
        pins.add_pin(session, instrument.id)
    user_settings.set_hidden_exchanges(session, ["XQQQ"])
    shows = settings_view.shows(session, table)
    assert shows.exchanges == [("XZZZ", "Made-up Exchange", True), ("XQQQ", "XQQQ", False)]
    assert (shows.count_dividends, shows.sold_line, shows.paid_gain) == (False, True, False)
    assert shows.sections == dict.fromkeys(EVERY_SECTION, True)
