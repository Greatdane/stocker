"""The first steps of a new stocker: four short pages at ``/setup``, offered from the
first page alone and only while nothing is stored that a person made or set.

Each step stores through what Settings stores through, can be skipped, and the last
one is the Settings page's own list of places and its own row for each source that
needs a key.
"""

import re
from collections.abc import AsyncIterator
from html import unescape
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker import key_check
from stocker.config import Settings
from stocker.db.models import Alert, Notifier, Portfolio, ProviderSetting, Setting
from stocker.main import create_app
from stocker.providers.base import KeyCheck, Provider
from stocker.providers.registry import ProviderSpec, load_registry
from stocker.services import provider_config, user_settings
from stocker.services.user_settings import SETUP_DONE_KEY

HX = {"HX-Request": "true"}
# What is typed for a key and for a password here. Made up.
TYPED = "made-up-value-1234567890"
PLAIN = "a made-up phrase"


@pytest.fixture(autouse=True)
def stocker_is_set_up() -> None:
    """Here the question is really asked: an empty stocker is offered its first steps."""


def text_of(html: str) -> str:
    """What a page says, with its tags taken out and its spaces brought together."""
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html))).strip()


def main_of(html: str) -> str:
    """The page's own part: what is between the frame's header and its footer."""
    return html.split('<main class="page">', 1)[1].split("</main>", 1)[0]


def field(html: str, name: str) -> str:
    """The tag of the one field called ``name``."""
    (found,) = re.findall(rf'<input[^>]*\sname="{name}"[^>]*>', html)
    return str(found)


def chosen(html: str, name: str) -> list[str]:
    """The values of the radio buttons called ``name`` that are chosen."""
    tags = re.findall(rf'<input[^>]*\sname="{name}"[^>]*>', html)
    return [
        value for tag in tags if " checked" in tag for value in re.findall(r'value="([^"]*)"', tag)
    ]


def settings_of(db: sessionmaker[Session]) -> dict[str, object]:
    with db() as session:
        return {row.key: row.value for row in session.scalars(select(Setting))}


def portfolios_of(db: sessionmaker[Session]) -> list[tuple[str, str]]:
    with db() as session:
        return [(row.name, row.cost_method) for row in session.scalars(select(Portfolio))]


# --- when it is offered -----------------------------------------------------------------------


async def test_the_first_page_of_an_empty_stocker_is_the_wizard(client: AsyncClient) -> None:
    response = await client.get("/")
    assert response.status_code == 303
    assert response.headers["location"] == "/setup"
    page = await client.get("/setup")
    assert page.status_code == 200
    assert "Step 1 of 4" in text_of(page.text)


async def test_no_other_page_is_taken_over(client: AsyncClient) -> None:
    for path in ("/holdings", "/settings", "/watchlists", "/alerts", "/notifications/log"):
        response = await client.get(path)
        assert response.status_code == 200, path


async def test_what_the_first_page_loads_for_itself_is_not_sent_there(client: AsyncClient) -> None:
    for path in ("/dashboard/pins", "/chrome/currency", "/notifications/bell", "/chrome/markets"):
        response = await client.get(path, headers=HX)
        assert response.status_code == 200, path


async def test_once_something_is_made_the_first_page_is_the_dashboard(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    with db.begin() as session:
        user_settings.set_theme(session, "dark")
    response = await client.get("/")
    assert response.status_code == 200
    # It can still be opened, at any time.
    assert (await client.get("/setup")).status_code == 200


async def test_with_a_password_the_steps_are_behind_it(settings: Settings) -> None:
    app = create_app(settings.model_copy(update={"password": PLAIN}))
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://localhost",
            headers={"Origin": "http://localhost"},
        ) as visitor,
    ):
        response = await visitor.get("/setup")
        assert response.status_code == 303
        assert response.headers["location"].startswith("/login")
        assert (await visitor.post("/setup/skip")).status_code == 401
        assert (await visitor.post("/setup/1", data={"display": "GBP"})).status_code == 401
        assert settings_of(app.state.session_factory).keys() == {"access_password_hash"}
        # The stored hash is stocker's own: once signed in, the first page is still the steps.
        signed_in = await visitor.post("/login", data={"password": PLAIN, "next": "/"})
        assert signed_in.status_code == 303
        first = await visitor.get("/")
        assert (first.status_code, first.headers["location"]) == (303, "/setup")
        assert (await visitor.get("/setup")).status_code == 200


# --- what each step shows ---------------------------------------------------------------------


async def test_dollars_are_chosen_already(client: AsyncClient) -> None:
    page = (await client.get("/setup")).text
    assert chosen(page, "display") == ["USD"]
    offered = re.findall(r'<input[^>]*\sname="display"[^>]*value="([A-Z]{3})"', page)
    assert offered == ["USD", "GBP", "EUR", "JPY"]
    assert 'value=""' in field(page, "other")
    assert "The currency totals are shown in" in text_of(page)


async def test_each_step_says_which_it_is_and_how_to_skip(client: AsyncClient) -> None:
    for step in (1, 2, 3):
        page = main_of((await client.get(f"/setup?step={step}")).text)
        said = text_of(page)
        assert f"Step {step} of 4" in said
        assert f'<a class="act" href="/setup?step={step + 1}"' in page
        assert "Skip this step" in said
        assert 'action="/setup/skip"' in page
        assert "Skip the rest" in said
        assert f'action="/setup/{step}"' in page
        assert "changed later in Settings" in said
    last = main_of((await client.get("/setup?step=4")).text)
    assert "Step 4 of 4" in text_of(last)
    assert 'action="/setup/4"' in last
    assert "Finish" in text_of(last)


async def test_the_time_zone_is_what_the_browser_reports_or_utc(client: AsyncClient) -> None:
    page = (await client.get("/setup?step=2")).text
    zone = field(page, "time_zone")
    assert 'value="UTC"' in zone
    assert (
        'x-init="$el.value = Intl.DateTimeFormat().resolvedOptions().timeZone || $el.value"' in zone
    )
    assert '<option value="Europe/London">' in page


async def test_a_time_zone_already_set_is_not_written_over_by_the_browsers(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    with db.begin() as session:
        user_settings.set_time_zone(session, "Asia/Tokyo")
    zone = field((await client.get("/setup?step=2")).text, "time_zone")
    assert 'value="Asia/Tokyo"' in zone
    assert "x-init" not in zone


async def test_the_third_step_starts_light_with_a_portfolio_to_make(client: AsyncClient) -> None:
    page = main_of((await client.get("/setup?step=3")).text)
    assert chosen(page, "theme") == ["light"]
    assert re.findall(r'<input[^>]*\sname="theme"[^>]*value="(\w+)"', page) == [
        "light",
        "dark",
        "system",
    ]
    assert 'value="My portfolio"' in field(page, "name")
    assert chosen(page, "cost_method") == ["fifo"]
    said = text_of(page)
    assert "As this device has it" in said
    assert "First in, first out" in said
    assert "Average cost" in said
    # Ruling 138: a file is brought only into a stocker with no portfolio in it.
    assert "Bringing in a stocker export? Leave the name empty." in said


async def test_cost_is_described_as_a_way_of_calculating(client: AsyncClient) -> None:
    said = text_of(main_of((await client.get("/setup?step=3")).text))
    assert "How cost is worked out" in said
    for word in ("tax", "Tax", "Section 104", "HMRC", "IRS"):
        assert word not in said


async def test_a_portfolio_there_already_is_not_offered_again(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    await client.post("/setup/3", data={"theme": "light", "name": "My portfolio"})
    page = main_of((await client.get("/setup?step=3")).text)
    assert 'value="My portfolio"' not in field(page, "name")
    # So saving the step again makes no second one and is not refused.
    again = await client.post("/setup/3", data={"theme": "dark", "name": "", "cost_method": "fifo"})
    assert again.status_code == 303
    assert portfolios_of(db) == [("My portfolio", "fifo")]


async def test_the_last_step_is_the_places_and_says_where_a_password_is_set(
    client: AsyncClient,
) -> None:
    page = main_of((await client.get("/setup?step=4")).text)
    assert 'id="notifiers-panel"' in page
    assert 'hx-post="/settings/notifiers"' in page
    assert '<a href="/settings#access"' in page
    link = re.search(r'<a href="/settings#access"[^>]*>(.*?)</a>', page, re.S)
    assert link is not None
    assert "password" in text_of(link[1])


async def test_step_four_offers_a_password_only_when_none_is_set(
    client: AsyncClient, settings: Settings
) -> None:
    """W-9: with a password set, there is nothing left to point at."""
    offer = "To ask for a password before these pages open, see Access in Settings."
    without = main_of((await client.get("/setup?step=4")).text)
    assert offer in text_of(without) and '<a href="/settings#access"' in without
    app = create_app(
        settings.model_copy(update={"data_dir": settings.data_dir / "locked", "password": PLAIN})
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://localhost",
            headers={"Origin": "http://localhost"},
        ) as visitor,
    ):
        assert (await visitor.post("/login", data={"password": PLAIN})).status_code == 303
        page = await visitor.get("/setup?step=4")
        assert page.status_code == 200
        with_one = main_of(page.text)
        # The same step, with its places and its way out.
        assert 'id="notifiers-panel"' in with_one and 'action="/setup/4"' in with_one
        assert "password" not in text_of(with_one)
        assert 'href="/settings#access"' not in with_one


# --- what each step stores --------------------------------------------------------------------


async def test_the_four_steps_store_what_was_chosen(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    first = await client.post("/setup/1", data={"display": "GBP", "other": ""})
    assert (first.status_code, first.headers["location"]) == (303, "/setup?step=2")
    assert settings_of(db) == {"display_currency": "GBP"}

    second = await client.post("/setup/2", data={"time_zone": "Europe/London"})
    assert (second.status_code, second.headers["location"]) == (303, "/setup?step=3")

    third = await client.post(
        "/setup/3", data={"theme": "dark", "name": " ISA ", "cost_method": "average"}
    )
    assert (third.status_code, third.headers["location"]) == (303, "/setup?step=4")
    assert SETUP_DONE_KEY not in settings_of(db)

    last = await client.post("/setup/4")
    assert (last.status_code, last.headers["location"]) == (303, "/")
    assert settings_of(db) == {
        "display_currency": "GBP",
        "time_zone": "Europe/London",
        "theme": "dark",
        SETUP_DONE_KEY: True,
    }
    assert portfolios_of(db) == [("ISA", "average")]
    with db() as session:
        # The steps never make an alert.
        assert session.scalars(select(Alert)).all() == []
    assert (await client.get("/")).status_code == 200


async def test_another_currency_can_be_typed(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    response = await client.post("/setup/1", data={"display": "USD", "other": " CHF "})
    assert response.status_code == 303
    assert settings_of(db) == {"display_currency": "CHF"}
    # It is shown as typed when the step is opened again.
    page = (await client.get("/setup")).text
    assert chosen(page, "display") == []
    assert 'value="CHF"' in field(page, "other")


async def test_skipping_a_step_stores_nothing_of_it(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    # Skipping is a link to the next step: asking for a page stores nothing.
    for step in (1, 2, 3, 4):
        assert (await client.get(f"/setup?step={step}")).status_code == 200
    assert settings_of(db) == {}
    assert portfolios_of(db) == []
    # A step skipped between two that were saved leaves only theirs.
    await client.post("/setup/1", data={"display": "EUR"})
    await client.post("/setup/3", data={"theme": "system", "name": ""})
    assert settings_of(db) == {"display_currency": "EUR", "theme": "system"}
    # Nothing was finished or skipped whole yet.
    with db() as session:
        assert session.get(Setting, (1, SETUP_DONE_KEY)) is None


async def test_skipping_the_rest_marks_it_done_and_goes_home(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    response = await client.post("/setup/skip")
    assert (response.status_code, response.headers["location"]) == (303, "/")
    assert settings_of(db) == {SETUP_DONE_KEY: True}
    assert portfolios_of(db) == []
    home = await client.get("/")
    assert home.status_code == 200


async def test_an_empty_portfolio_name_makes_none(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    response = await client.post(
        "/setup/3", data={"theme": "light", "name": "   ", "cost_method": "average"}
    )
    assert (response.status_code, response.headers["location"]) == (303, "/setup?step=4")
    assert portfolios_of(db) == []
    assert settings_of(db) == {"theme": "light"}


# --- what is refused --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path", ["/setup?step=5", "/setup?step=0", "/setup?step=-1", "/setup?step=two"]
)
async def test_a_step_out_of_range_is_404(client: AsyncClient, path: str) -> None:
    assert (await client.get(path)).status_code == 404


@pytest.mark.parametrize("path", ["/setup/0", "/setup/5", "/setup/two", "/setup/01"])
async def test_a_step_out_of_range_stores_nothing(
    client: AsyncClient, db: sessionmaker[Session], path: str
) -> None:
    response = await client.post(path, data={"display": "GBP", "time_zone": "Europe/London"})
    assert response.status_code == 404
    assert settings_of(db) == {}


@pytest.mark.parametrize(
    ("typed", "said"),
    [
        ({"display": "XXQ"}, "XXQ is not a currency totals can be shown in."),
        ({"display": "USD", "other": "gbp"}, "gbp is not a currency totals can be shown in."),
        ({"display": "USD", "other": "GBp"}, "GBp is not a currency totals can be shown in."),
        ({}, "Choose the currency totals are shown in."),
    ],
)
async def test_a_wrong_currency_is_refused_and_stays_on_its_step(
    client: AsyncClient, db: sessionmaker[Session], typed: dict[str, str], said: str
) -> None:
    response = await client.post("/setup/1", data=typed)
    assert response.status_code == 422
    page = main_of(response.text)
    assert "Step 1 of 4" in text_of(page)
    assert said in text_of(page)
    assert 'role="alert"' in page
    assert settings_of(db) == {}
    # Still a new stocker: nothing of the step was stored.
    assert (await client.get("/")).status_code == 303


async def test_a_currency_typed_wrongly_is_shown_as_text(client: AsyncClient) -> None:
    response = await client.post("/setup/1", data={"other": "<b>x</b>"})
    assert response.status_code == 422
    assert "<b>x</b>" not in response.text
    assert "&lt;b&gt;x&lt;/b&gt;" in response.text


async def test_a_wrong_time_zone_is_refused_and_stays_on_its_step(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    response = await client.post("/setup/2", data={"time_zone": "Mars/Olympus"})
    assert response.status_code == 422
    page = main_of(response.text)
    assert "Step 2 of 4" in text_of(page)
    assert "Enter a time zone this stocker knows, like Europe/London." in text_of(page)
    zone = field(page, "time_zone")
    # As it was typed, and not written over by what the browser reports.
    assert 'value="Mars/Olympus"' in zone
    assert "x-init" not in zone
    assert settings_of(db) == {}


@pytest.mark.parametrize(
    ("typed", "said"),
    [
        ({"theme": "neon", "name": "ISA", "cost_method": "fifo"}, "Choose light, dark"),
        ({"theme": "dark", "name": "ISA", "cost_method": "lifo"}, "lifo is not a way of working"),
        ({"theme": "dark", "name": "x" * 81, "cost_method": "fifo"}, "80 characters long at most"),
    ],
)
async def test_a_refused_third_step_stores_neither_the_theme_nor_a_portfolio(
    client: AsyncClient, db: sessionmaker[Session], typed: dict[str, str], said: str
) -> None:
    response = await client.post("/setup/3", data=typed)
    assert response.status_code == 422
    page = main_of(response.text)
    assert "Step 3 of 4" in text_of(page)
    assert said in text_of(page)
    assert settings_of(db) == {}
    assert portfolios_of(db) == []


async def test_a_name_that_is_taken_is_refused_with_the_theme_unstored(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    await client.post("/setup/3", data={"theme": "light", "name": "ISA", "cost_method": "fifo"})
    response = await client.post(
        "/setup/3", data={"theme": "dark", "name": "isa", "cost_method": "average"}
    )
    assert response.status_code == 422
    page = main_of(response.text)
    assert "There is already a portfolio called ISA." in text_of(page)
    # What was chosen is still chosen.
    assert chosen(page, "theme") == ["dark"]
    assert chosen(page, "cost_method") == ["average"]
    assert 'value="isa"' in field(page, "name")
    assert settings_of(db) == {"theme": "light"}
    assert portfolios_of(db) == [("ISA", "fifo")]


async def test_a_request_from_another_site_changes_nothing(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    elsewhere = {"Origin": "http://evil.example"}
    assert (await client.post("/setup/skip", headers=elsewhere)).status_code == 403
    assert (
        await client.post("/setup/1", data={"display": "GBP"}, headers=elsewhere)
    ).status_code == 403
    assert settings_of(db) == {}


# --- the last step: a place to send alerts, and keys -------------------------------------------


async def test_a_place_added_in_the_wizard_is_stored_and_not_sent_back(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    address = "https://hooks.example/made-up-path-123456"
    response = await client.post(
        "/settings/notifiers",
        data={"name": "Phone", "kind": "webhook", "address": address},
        headers=HX,
    )
    assert response.status_code == 200
    # The panel alone, to go where the wizard has it.
    assert response.text.lstrip().startswith('<div id="notifiers-panel">')
    assert "made-up-path" not in response.text
    with db() as session:
        (notifier,) = session.scalars(select(Notifier))
        assert (notifier.name, notifier.kind) == ("Phone", "webhook")
    page = (await client.get("/setup?step=4")).text
    assert "Phone" in text_of(main_of(page))
    assert "made-up-path" not in page
    # A place was made: the first page is the dashboard, though nothing was finished.
    assert (await client.get("/")).status_code == 200


@pytest.fixture
async def sourced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[FastAPI]:
    """The application on the registered sources (ruling 143a): some of them need a key."""
    for spec in load_registry().all():
        monkeypatch.delenv(provider_config.api_key_variable(spec.id), raising=False)
    settings = Settings(
        data_dir=tmp_path / "sourced",
        provider="yfinance",
        scheduler_enabled=False,
        secret_key="a passphrase for this test",
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        yield app


async def test_a_key_typed_in_the_wizard_is_sealed_and_not_sent_back(
    sourced: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    tried: list[str] = []

    async def try_key(provider: Provider, spec: ProviderSpec) -> KeyCheck | None:
        tried.append(spec.id)
        return KeyCheck(key_refused=False, outcomes=dict.fromkeys(spec.capabilities, "confirmed"))

    monkeypatch.setattr(key_check, "try_key", try_key)
    db: sessionmaker[Session] = sourced.state.session_factory
    keyed = [spec for spec in sourced.state.data.registry.all() if spec.requires_api_key]
    free = [spec for spec in sourced.state.data.registry.all() if not spec.requires_api_key]
    assert keyed and free
    async with AsyncClient(
        transport=ASGITransport(app=sourced),
        base_url="http://localhost",
        headers={"Origin": "http://localhost"},
    ) as visitor:
        page = main_of((await visitor.get("/setup?step=4")).text)
        # One field for each source that needs a key, and no row for one that needs none.
        for spec in keyed:
            assert f'id="source-{spec.id}"' in page
            assert f'hx-post="/settings/sources/{spec.id}/key"' in page
        for spec in free:
            assert f'id="source-{spec.id}"' not in page
        fields = re.findall(r'<input[^>]*\sname="key"[^>]*>', page)
        assert len(fields) == len(keyed)
        # Never filled in.
        assert all("value=" not in one for one in fields)

        spec = next(one for one in keyed if one.enabled_by_default)
        saved = await visitor.post(
            f"/settings/sources/{spec.id}/key", data={"key": TYPED}, headers=HX
        )
        assert saved.status_code == 200
        # The source's own row, to go where the wizard has it.
        assert saved.text.lstrip().startswith(f'<li class="row source-row" id="source-{spec.id}"')
        assert TYPED not in saved.text
        assert tried == [spec.id]
        with db() as session:
            row = session.get_one(ProviderSetting, spec.id)
            assert row.api_key_sealed is not None
            assert TYPED not in row.api_key_sealed
            assert provider_config.api_key(session, sourced.state.settings, spec.id) == TYPED

        again = (await visitor.get("/setup?step=4")).text
        assert TYPED not in again
        assert f"A saved key ending {provider_config.masked_key(TYPED)}" in text_of(again)

        # A key that is refused is not sent back either, and nothing replaces the saved one.
        refused = await visitor.post(
            f"/settings/sources/{spec.id}/key", data={"key": TYPED + "\n" + "x" * 600}, headers=HX
        )
        assert refused.status_code == 422
        assert TYPED not in refused.text
        with db() as session:
            assert provider_config.api_key(session, sourced.state.settings, spec.id) == TYPED
        # A key was saved: the first page is the dashboard.
        assert (await visitor.get("/")).status_code == 200
