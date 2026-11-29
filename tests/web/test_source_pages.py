"""The Data sources section of Settings: a row for each source of the registry, its
switch, its key saved, forgotten and tried, and the credit a source asks for.

The application here runs on the registered sources, not the fake one: the fake's
registry has no source that needs a key and none with a credit. Nothing here asks a
source anything: trying a key is stood in for.
"""

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from decimal import Decimal
from html import unescape
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.orm import Session, sessionmaker

from stocker import datalayer, key_check
from stocker.config import Settings
from stocker.datalayer import DataLayer
from stocker.db.models import Alert, Instrument, InstrumentSymbol, ProviderSetting, QuoteCache
from stocker.domain.errors import ProviderUnavailable, RateLimited
from stocker.domain.types import Capability, QuoteBatch, QuoteRequest
from stocker.main import create_app
from stocker.providers.base import KeyCheck, ProbeOutcome, Provider
from stocker.providers.registry import ProviderSpec, load_registry
from stocker.scheduler.jobs import check_alerts_once
from stocker.services import provider_config, user_settings
from stocker.web import routes_sources
from stocker.web.pages import STATIC_DIR

HX = {"HX-Request": "true"}
SOURCES = "/settings/sources"
TEMPLATES = Path(STATIC_DIR).parent / "templates"
# What is typed for a key here. Made up; its last four characters are what may be shown.
TYPED = "made-up-value-1234567890"
OTHER = "another-made-up-value-4321"
CREDIT = "Rates By Exchange Rate API"
CREDIT_URL = "https://www.exchangerate-api.com"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """The registered sources (ruling 143a), and a passphrase, so a key is stored encrypted."""
    return Settings(
        data_dir=tmp_path / "data",
        provider="yfinance",
        scheduler_enabled=False,
        secret_key="a passphrase for this test",
    )


@pytest.fixture(autouse=True)
def no_keys_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever this machine has set is not this test's."""
    for spec in load_registry().all():
        monkeypatch.delenv(provider_config.api_key_variable(spec.id), raising=False)


@pytest.fixture
def keyed(data: DataLayer) -> ProviderSpec:
    """A source that needs a key and is switched on unless someone says otherwise."""
    return next(
        spec for spec in data.registry.all() if spec.requires_api_key and spec.enabled_by_default
    )


@pytest.fixture
def credited(data: DataLayer) -> ProviderSpec:
    """The source whose terms ask for a credit on the Settings page. Off until switched on."""
    return next(
        spec
        for spec in data.registry.all()
        if spec.credit is not None and spec.credit.where == "settings"
    )


@pytest.fixture
def free(data: DataLayer) -> ProviderSpec:
    """A source that needs no key and is on."""
    return next(
        spec
        for spec in data.registry.all()
        if not spec.requires_api_key and spec.enabled_by_default
    )


Trials = list[str]


@pytest.fixture
def tried(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Trials]:
    """Stand in for trying a key: say how each try ends, and get the list of those made."""

    def stand_in(
        outcomes: dict[Capability, ProbeOutcome] | None = None,
        *,
        refused: bool = False,
        error: BaseException | None = None,
        nothing: bool = False,
    ) -> Trials:
        made: Trials = []

        async def try_key(provider: Provider, spec: ProviderSpec) -> KeyCheck | None:
            made.append(spec.id)
            if error is not None:
                raise error
            if nothing:
                return None
            if refused:
                return KeyCheck(
                    key_refused=True, outcomes=dict.fromkeys(spec.capabilities, "refused")
                )
            return KeyCheck(key_refused=False, outcomes=outcomes or {})

        monkeypatch.setattr(key_check, "try_key", try_key)
        return made

    return stand_in


def text_of(html: str) -> str:
    """What a page says, with its tags taken out and its spaces brought together."""
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html))).strip()


def section(html: str) -> str:
    assert '<section id="sources"' in html
    return html.split('<section id="sources"', 1)[1].split("</section>", 1)[0]


def row(html: str, spec: ProviderSpec) -> str:
    """One source's row of the whole page, as far as the next row or the end of the list."""
    start = f'id="source-{spec.id}"'
    assert start in html, f"no row for {spec.id}"
    return re.split(r'id="source-[a-z0-9_]+"|<div class="order', html.split(start, 1)[1])[0]


def stored(db: sessionmaker[Session], spec: ProviderSpec) -> ProviderSetting | None:
    with db() as session:
        return session.get(ProviderSetting, spec.id)


async def save(
    client: AsyncClient, spec: ProviderSpec, typed: str = TYPED, *, htmx: bool = True
) -> str:
    r = await client.post(
        f"{SOURCES}/{spec.id}/key", data={"key": typed}, headers=HX if htmx else {}
    )
    assert r.status_code == 200, r.status_code
    return r.text


async def switch(client: AsyncClient, spec: ProviderSpec, on: bool) -> str:
    r = await client.post(
        f"{SOURCES}/{spec.id}/enabled", data={"on": "1" if on else "0"}, headers=HX
    )
    assert r.status_code == 200, r.status_code
    return r.text


# --- the list -------------------------------------------------------------------------------


async def test_every_source_of_the_registry_has_a_row(client: AsyncClient, data: DataLayer) -> None:
    html = section((await client.get("/settings")).text)
    specs = data.registry.all()
    assert len(specs) > 1
    assert re.findall(r'id="source-([a-z0-9_]+)"', html) == [spec.id for spec in specs]
    for spec in specs:
        said = text_of(row(html, spec))
        assert spec.display_name in said
        for capability in spec.capabilities:
            assert key_check.capability_words(capability) in said
    # And the page's own list of sections leads here.
    whole = (await client.get("/settings")).text
    assert '<a href="#sources">Data sources</a>' in whole


async def test_a_source_that_needs_no_key_has_no_field_for_one(
    client: AsyncClient, free: ProviderSpec
) -> None:
    html = row((await client.get("/settings")).text, free)
    assert 'name="key"' not in html
    assert "No key" not in text_of(html)
    assert "Try it" not in text_of(html)
    assert text_of(html).count("Switch off") == 1


async def test_the_order_sources_are_asked_in_is_shown_and_not_changed_here(
    client: AsyncClient, data: DataLayer, db: sessionmaker[Session]
) -> None:
    html = section((await client.get("/settings")).text)
    order = html.split('<div class="order', 1)[1]
    said = text_of(order)
    assert "Change it with “stocker providers chain”." in said
    with db() as session:
        chains = provider_config.load_chains(session, data.registry)
    for capability, ids in chains.default.items():
        names = " ".join(data.registry.get(one).display_name for one in ids)
        assert f"{key_check.capability_words(capability)} {names}" in said
    assert "<form" not in order and "<input" not in order and "<button" not in order


async def test_an_order_saved_for_one_exchange_is_shown_under_its_own_heading(
    client: AsyncClient, data: DataLayer, db: sessionmaker[Session], free: ProviderSpec
) -> None:
    capability = sorted(free.capabilities)[0]
    with db.begin() as session:
        provider_config.save_chain(session, data.registry, capability, [free.id], mic="XLON")
    await data.reload()
    order = section((await client.get("/settings")).text).split('<div class="order', 1)[1]
    assert "On XLON" in text_of(order)


# --- a key ----------------------------------------------------------------------------------


async def test_a_saved_key_is_sealed_and_shown_as_four_characters(
    client: AsyncClient,
    db: sessionmaker[Session],
    settings: Settings,
    keyed: ProviderSpec,
    tried: Callable[..., Trials],
) -> None:
    tried({"quote": "confirmed"})
    answer = await save(client, keyed)
    assert TYPED not in answer
    assert "A saved key ending …7890" in text_of(answer)
    saved = stored(db, keyed)
    assert saved is not None and saved.api_key_sealed is not None
    assert saved.api_key_sealed.startswith("fernet:")
    assert TYPED not in saved.api_key_sealed
    with db() as session:
        assert provider_config.api_key(session, settings, keyed.id) == TYPED
    # Nor on the page afterwards, nor when the form is sent without HTMX.
    page = (await client.get("/settings")).text
    assert TYPED not in page
    assert "A saved key ending …7890" in text_of(row(page, keyed))
    plain = await save(client, keyed, OTHER, htmx=False)
    assert OTHER not in plain and TYPED not in plain
    assert "A saved key ending …4321" in text_of(row(plain, keyed))


async def test_the_field_for_a_key_is_never_filled_in(
    client: AsyncClient, keyed: ProviderSpec, tried: Callable[..., Trials]
) -> None:
    tried({"quote": "confirmed"})
    for html in (row((await client.get("/settings")).text, keyed), await save(client, keyed)):
        (field,) = re.findall(r'<input[^>]*name="key"[^>]*>', html)
        assert 'type="password"' in field
        assert 'autocomplete="off"' in field
        assert "value=" not in field


@pytest.mark.parametrize("typed", ["", "   ", "x" * 513, "two\nlines-of-made-up-text"])
async def test_a_refused_form_does_not_send_the_key_back(
    client: AsyncClient,
    db: sessionmaker[Session],
    keyed: ProviderSpec,
    tried: Callable[..., Trials],
    typed: str,
) -> None:
    made = tried({"quote": "confirmed"})
    for headers in (HX, {}):
        r = await client.post(f"{SOURCES}/{keyed.id}/key", data={"key": typed}, headers=headers)
        assert r.status_code == 422
        html = r.text if headers else row(r.text, keyed)
        if typed.strip():
            assert typed not in r.text and typed.strip()[:12] not in r.text
        (field,) = re.findall(r'<input[^>]*name="key"[^>]*>', html)
        assert "value=" not in field
        assert 'aria-invalid="true"' in field
        assert 'role="alert"' in html
    assert stored(db, keyed) is None
    assert made == []


async def test_a_key_sent_as_a_file_is_refused_without_repeating_any_of_it(
    client: AsyncClient, db: sessionmaker[Session], keyed: ProviderSpec
) -> None:
    r = await client.post(
        f"{SOURCES}/{keyed.id}/key",
        files={"key": ("a-made-up-name.txt", TYPED.encode(), "text/plain")},
        headers=HX,
    )
    assert r.status_code == 422
    assert TYPED not in r.text and "a-made-up-name" not in r.text
    assert stored(db, keyed) is None


async def test_saving_a_key_puts_the_source_to_work_without_a_restart(
    client: AsyncClient,
    data: DataLayer,
    db: sessionmaker[Session],
    keyed: ProviderSpec,
    tried: Callable[..., Trials],
) -> None:
    assert data.router.provider(keyed.id) is None
    # No chain names it until someone puts it in one.
    with db.begin() as session:
        for capability in ("quote", "search"):
            provider_config.save_chain(session, data.registry, capability, [keyed.id])
    made = tried({"quote": "confirmed", "search": "refused", "splits": "unchecked"})
    answer = text_of(await save(client, keyed))
    assert data.router.provider(keyed.id) is not None
    assert made == [keyed.id]
    # What the key can do, as `stocker providers key` says it, in words.
    assert f"Saved the key for {keyed.display_name}." in answer
    assert "It can do: prices now" in answer
    assert "Not allowed with this key: search" in answer
    assert "Could not be checked just now: splits" in answer
    # What could not be checked is not held against the key: only a refusal is.
    with db() as session:
        assert provider_config.probed(session, keyed.id) == frozenset({"quote", "splits"})
    # And the router goes by it at once.
    assert data.router.usable("quote") == (keyed.id,)
    assert data.router.usable("search") == ()


async def test_a_key_the_source_refuses_is_kept_and_said_to_be_refused(
    client: AsyncClient,
    db: sessionmaker[Session],
    keyed: ProviderSpec,
    tried: Callable[..., Trials],
) -> None:
    tried(refused=True)
    answer = await save(client, keyed)
    said = text_of(answer)
    assert f"{keyed.display_name} refused the key. Check the key, then save it again." in said
    assert "It can do" not in said
    assert TYPED not in answer
    saved = stored(db, keyed)
    assert saved is not None and saved.api_key_sealed is not None
    # And the row goes on saying so, in the answer and on the page afterwards: never "ok".
    for html in (answer, row((await client.get("/settings")).text, keyed)):
        (state,) = re.findall(r'<span class="status">([^<]*)</span>', html)
        assert state == "can do nothing with this key"


async def test_a_try_that_learns_nothing_keeps_what_an_earlier_one_found(
    client: AsyncClient,
    data: DataLayer,
    db: sessionmaker[Session],
    keyed: ProviderSpec,
    tried: Callable[..., Trials],
) -> None:
    with db.begin() as session:
        provider_config.save_chain(session, data.registry, "history_daily", [keyed.id])
    tried({"quote": "confirmed", "history_daily": "refused"})
    await save(client, keyed)
    found = frozenset({"quote"})
    with db() as session:
        assert provider_config.probed(session, keyed.id) == found
    # The source is down, or resting: every try comes back unchecked.
    made = tried(dict.fromkeys(keyed.capabilities, "unchecked"))
    r = await client.post(f"{SOURCES}/{keyed.id}/try", headers=HX)
    assert r.status_code == 200 and made == [keyed.id]
    said = text_of(r.text)
    assert "Nothing could be checked just now. Try it again later." in said
    with db() as session:
        assert provider_config.probed(session, keyed.id) == found
    assert key_check.capability_words("history_daily") not in said
    assert data.router.usable("history_daily") == ()
    # A try that learns something does replace it.
    tried({"quote": "unchecked", "history_daily": "confirmed"})
    await client.post(f"{SOURCES}/{keyed.id}/try", headers=HX)
    with db() as session:
        assert provider_config.probed(session, keyed.id) == frozenset({"quote", "history_daily"})


@pytest.mark.parametrize(
    "error",
    [ProviderUnavailable("down, said with " + TYPED), RateLimited("slow down"), TimeoutError()],
)
async def test_a_try_that_fails_says_nothing_could_be_checked_and_keeps_the_key(
    client: AsyncClient,
    db: sessionmaker[Session],
    keyed: ProviderSpec,
    tried: Callable[..., Trials],
    error: BaseException,
) -> None:
    tried(error=error)
    answer = await save(client, keyed)
    assert "Nothing could be checked just now. Try it again later." in text_of(answer)
    assert TYPED not in answer
    saved = stored(db, keyed)
    assert saved is not None and saved.api_key_sealed is not None
    # Nothing was learnt, so nothing is stored about what the key can do.
    assert saved.capabilities is None


async def test_a_try_that_takes_too_long_is_given_up(
    client: AsyncClient,
    keyed: ProviderSpec,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def never(provider: Provider, spec: ProviderSpec) -> KeyCheck | None:
        await asyncio.sleep(3600)
        return None

    monkeypatch.setattr(key_check, "try_key", never)
    monkeypatch.setattr(routes_sources, "TRY_SECONDS", 0.05)
    answer = await save(client, keyed)
    assert "Nothing could be checked just now. Try it again later." in text_of(answer)


async def test_try_it_says_what_the_key_can_do_and_asks_once(
    client: AsyncClient,
    data: DataLayer,
    db: sessionmaker[Session],
    keyed: ProviderSpec,
    tried: Callable[..., Trials],
) -> None:
    with db.begin() as session:
        provider_config.save_chain(session, data.registry, "search", [keyed.id])
    tried({"quote": "confirmed"})
    await save(client, keyed)
    assert data.router.usable("search") == ()
    made = tried({"quote": "confirmed", "search": "confirmed"})
    r = await client.post(f"{SOURCES}/{keyed.id}/try", headers=HX)
    assert r.status_code == 200
    assert made == [keyed.id]
    said = text_of(r.text)
    assert "It can do: prices now search" in said
    assert "Saved the key" not in said
    assert TYPED not in r.text
    with db() as session:
        assert provider_config.probed(session, keyed.id) == frozenset({"quote", "search"})
    assert data.router.usable("search") == (keyed.id,)


async def test_try_it_with_nothing_to_try_asks_nobody(
    client: AsyncClient, keyed: ProviderSpec, free: ProviderSpec, tried: Callable[..., Trials]
) -> None:
    made = tried({"quote": "confirmed"})
    r = await client.post(f"{SOURCES}/{keyed.id}/try", headers=HX)
    assert r.status_code == 422
    assert f"{keyed.display_name} has no key to try." in text_of(r.text)
    r = await client.post(f"{SOURCES}/{free.id}/try", headers=HX)
    assert r.status_code == 422
    assert f"{free.display_name} needs no key." in text_of(r.text)
    assert made == []


async def test_a_key_saved_for_a_source_that_is_off_is_kept_and_not_tried(
    client: AsyncClient, data: DataLayer, keyed: ProviderSpec, tried: Callable[..., Trials]
) -> None:
    made = tried({"quote": "confirmed"})
    await switch(client, keyed, False)
    said = text_of(await save(client, keyed))
    assert f"Saved the key for {keyed.display_name}." in said
    assert f"{keyed.display_name} is switched off. Switch it on to use the key." in said
    assert made == []
    assert data.router.provider(keyed.id) is None
    r = await client.post(f"{SOURCES}/{keyed.id}/try", headers=HX)
    assert r.status_code == 200
    assert made == []


async def test_a_source_with_no_way_to_try_a_key_says_it_was_not_tried(
    client: AsyncClient, keyed: ProviderSpec, tried: Callable[..., Trials]
) -> None:
    tried(nothing=True)
    said = text_of(await save(client, keyed))
    assert "It was not tried: there is nothing to try it on." in said


async def test_forgetting_a_key_takes_the_source_out(
    client: AsyncClient,
    data: DataLayer,
    db: sessionmaker[Session],
    keyed: ProviderSpec,
    tried: Callable[..., Trials],
) -> None:
    tried({"quote": "confirmed"})
    await save(client, keyed)
    assert data.router.provider(keyed.id) is not None
    r = await client.delete(f"{SOURCES}/{keyed.id}/key", headers=HX)
    assert r.status_code == 200
    said = text_of(r.text)
    assert f"Forgot the key for {keyed.display_name}." in said
    assert "No key" in said and "needs a key" in said
    assert "Forget the key" not in said
    assert data.router.provider(keyed.id) is None
    saved = stored(db, keyed)
    assert saved is not None and saved.api_key_sealed is None and saved.capabilities is None


async def test_a_key_from_the_environment_is_named_by_its_variable_and_not_shown(
    client: AsyncClient,
    data: DataLayer,
    db: sessionmaker[Session],
    keyed: ProviderSpec,
    monkeypatch: pytest.MonkeyPatch,
    tried: Callable[..., Trials],
) -> None:
    variable = provider_config.api_key_variable(keyed.id)
    monkeypatch.setenv(variable, TYPED)
    await data.reload()
    page = (await client.get("/settings")).text
    assert TYPED not in page and TYPED[-4:] not in page
    html = row(page, keyed)
    assert f"A key from the environment ({variable})" in text_of(html)
    # It is set where stocker is started: nothing here saves over it or forgets it.
    assert 'name="key"' not in html
    assert "Forget the key" not in text_of(html)
    made = tried({"quote": "confirmed"})
    r = await client.post(f"{SOURCES}/{keyed.id}/key", data={"key": OTHER}, headers=HX)
    assert r.status_code == 422
    assert OTHER not in r.text and TYPED not in r.text
    assert variable in text_of(r.text)
    r = await client.delete(f"{SOURCES}/{keyed.id}/key", headers=HX)
    assert r.status_code == 422
    assert stored(db, keyed) is None
    assert made == []
    # It can be tried, and the answer shows none of it.
    r = await client.post(f"{SOURCES}/{keyed.id}/try", headers=HX)
    assert r.status_code == 200 and made == [keyed.id]
    assert TYPED not in r.text and TYPED[-4:] not in r.text


async def test_a_saved_key_that_cannot_be_read_says_so_and_can_be_replaced(
    client: AsyncClient,
    db: sessionmaker[Session],
    keyed: ProviderSpec,
    tried: Callable[..., Trials],
) -> None:
    with db.begin() as session:
        session.add(
            ProviderSetting(
                provider=keyed.id,
                api_key_sealed="fernet:not-something-this-passphrase-opens",
                options={},
                updated_at=datetime(2026, 3, 4, tzinfo=UTC),
            )
        )
    html = row((await client.get("/settings")).text, keyed)
    assert "A key is saved, but it cannot be read." in text_of(html)
    assert 'name="key"' in html and "Forget the key" in text_of(html)
    tried({"quote": "confirmed"})
    assert "A saved key ending …7890" in text_of(await save(client, keyed))


async def test_a_key_is_in_no_log_line(
    client: AsyncClient,
    keyed: ProviderSpec,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tried: Callable[..., Trials],
) -> None:
    caplog.set_level(logging.DEBUG)
    tried({"quote": "confirmed"})
    await save(client, keyed)
    await save(client, keyed, htmx=False)
    await client.post(f"{SOURCES}/{keyed.id}/try", headers=HX)
    tried(refused=True)
    await save(client, keyed)
    tried(error=ProviderUnavailable("down"))
    await client.post(f"{SOURCES}/{keyed.id}/try", headers=HX)
    await client.post(f"{SOURCES}/{keyed.id}/key", data={"key": "x" * 600}, headers=HX)
    await client.delete(f"{SOURCES}/{keyed.id}/key", headers=HX)
    monkeypatch.setenv(provider_config.api_key_variable(keyed.id), OTHER)
    await client.post(f"{SOURCES}/{keyed.id}/key", data={"key": TYPED}, headers=HX)
    await client.get("/settings")
    logged = caplog.text + "".join(str(record.args) for record in caplog.records)
    for secret in (TYPED, OTHER, "x" * 40):
        assert secret not in logged


# --- the switch -----------------------------------------------------------------------------


async def test_switching_a_source_off_and_on(
    client: AsyncClient, data: DataLayer, db: sessionmaker[Session], free: ProviderSpec
) -> None:
    assert data.router.provider(free.id) is not None
    off = text_of(await switch(client, free, False))
    assert "switched off" in off and "Switch on" in off
    assert data.router.provider(free.id) is None
    with db() as session:
        assert provider_config.is_enabled(session, data.registry, free.id) is False
    on = text_of(await switch(client, free, True))
    assert "switched off" not in on and "Switch off" in on
    assert data.router.provider(free.id) is not None
    # Without HTMX the browser is sent back to the section.
    r = await client.post(f"{SOURCES}/{free.id}/enabled", data={"on": "0"})
    assert r.status_code == 303 and r.headers["location"] == "/settings#sources"
    assert data.router.provider(free.id) is None


@pytest.mark.parametrize("sent", [{}, {"on": ""}, {"on": "yes"}, {"on": "true"}])
async def test_a_switch_that_says_neither_on_nor_off_changes_nothing(
    client: AsyncClient, data: DataLayer, free: ProviderSpec, sent: dict[str, str]
) -> None:
    r = await client.post(f"{SOURCES}/{free.id}/enabled", data=sent, headers=HX)
    assert r.status_code == 422
    assert data.router.provider(free.id) is not None


async def test_a_source_that_needs_a_key_says_so_until_it_has_one(
    client: AsyncClient,
    data: DataLayer,
    db: sessionmaker[Session],
    keyed: ProviderSpec,
    tried: Callable[..., Trials],
) -> None:
    first = text_of(row((await client.get("/settings")).text, keyed))
    assert "needs a key" in first and "No key" in first
    # It can always be switched on (ruling 143b): it is the key that is missing.
    await switch(client, keyed, False)
    said = text_of(await switch(client, keyed, True))
    assert "needs a key" in said
    with db() as session:
        assert provider_config.is_enabled(session, data.registry, keyed.id) is True
    assert data.router.provider(keyed.id) is None
    tried({"quote": "confirmed"})
    after = text_of(await save(client, keyed))
    assert "needs a key" not in after and "No key" not in after
    assert data.router.provider(keyed.id) is not None


async def test_a_source_that_is_not_well_says_so_in_the_banners_words(
    client: AsyncClient, data: DataLayer, db: sessionmaker[Session], free: ProviderSpec
) -> None:
    for _ in range(3):
        data.health.failure(free.id, ProviderUnavailable("down"))
    said = text_of(row((await client.get("/settings")).text, free))
    assert "failing" in said
    assert f"{free.display_name} is not answering, so prices may be old." in said
    # A wait is said in the zone the pages go by.
    with db.begin() as session:
        user_settings.set_time_zone(session, "Asia/Tokyo")
    data.health.success(free.id)
    until = datetime(2099, 3, 4, 15, 0, tzinfo=UTC)
    data.health.failure(free.id, RateLimited("slow down"), blocked_until=until)
    said = text_of(row((await client.get("/settings")).text, free))
    assert f"{free.display_name} asked us to wait until 00:00." in said
    assert "resting until" in said and "00:00" in said


# --- the credit -----------------------------------------------------------------------------


async def test_the_credit_shows_only_while_its_source_is_on(
    client: AsyncClient, data: DataLayer, credited: ProviderSpec
) -> None:
    assert data.router.provider(credited.id) is None
    page = (await client.get("/settings")).text
    assert CREDIT not in page and CREDIT_URL not in page
    on = await switch(client, credited, True)
    link = f'<a href="{CREDIT_URL}" rel="noopener noreferrer">{CREDIT}</a>'
    assert link in on
    assert link in row((await client.get("/settings")).text, credited)
    off = await switch(client, credited, False)
    assert CREDIT not in off and CREDIT_URL not in off
    page = (await client.get("/settings")).text
    assert CREDIT not in page and CREDIT_URL not in page


def test_no_template_names_a_source() -> None:
    specs = load_registry().all()
    assert len(specs) > 3
    for path in sorted(TEMPLATES.rglob("*.html")):
        source = path.read_text(encoding="utf-8")
        for spec in specs:
            assert spec.display_name not in source, f"{path.name} names {spec.display_name}"
            assert not re.search(rf"\b{re.escape(spec.id)}\b", source), (
                f"{path.name} names {spec.id}"
            )
            if spec.credit is not None:
                assert spec.credit.text not in source and spec.credit.url not in source


# --- what is not there ----------------------------------------------------------------------


async def test_an_unknown_source_is_404(client: AsyncClient, tried: Callable[..., Trials]) -> None:
    made = tried({"quote": "confirmed"})
    for unknown in ("nobody", "fake", "NOBODY", "a.b", "%2e%2e"):
        base = f"{SOURCES}/{unknown}"
        assert (
            await client.post(base + "/key", data={"key": TYPED}, headers=HX)
        ).status_code == 404
        assert (await client.delete(base + "/key", headers=HX)).status_code == 404
        assert (
            await client.post(base + "/enabled", data={"on": "1"}, headers=HX)
        ).status_code == 404
        r = await client.post(base + "/try", headers=HX)
        assert r.status_code == 404
        assert TYPED not in r.text
    assert made == []


async def test_a_change_from_another_site_is_refused(
    app: FastAPI, data: DataLayer, free: ProviderSpec
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost",
        headers={"Origin": "http://elsewhere.example"},
    ) as other:
        r = await other.post(f"{SOURCES}/{free.id}/enabled", data={"on": "0"})
        assert r.status_code == 403
    assert data.router.provider(free.id) is not None


# --- beside the alert check -----------------------------------------------------------------


@pytest.fixture
async def fake_app(tmp_path: Path) -> AsyncIterator[FastAPI]:
    """The application on the fake provider, which a check can be run against."""
    app = create_app(Settings(data_dir=tmp_path / "fake", provider="fake", scheduler_enabled=False))
    async with app.router.lifespan_context(app):
        yield app


async def test_reloading_beside_a_running_check_loses_no_quote(
    fake_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = fake_app.state
    layer: DataLayer = state.data
    fake = layer.fake
    assert fake is not None
    factory: sessionmaker[Session] = state.session_factory
    now = state.clock.now()
    with factory.begin() as session:
        session.add(
            Instrument(
                id=1,
                kind="share",
                ticker="ZZZE",
                name="Made-up",
                quote_currency="EUR",
                quote_unit_scale=1,
                created_at=now,
            )
        )
        session.flush()
        session.add(InstrumentSymbol(instrument_id=1, provider=fake.id, symbol="ZZZE"))
        session.add(
            Alert(
                user_id=1,
                instrument_id=1,
                direction="rises_to",
                threshold=Decimal("76"),
                original_threshold=Decimal("76"),
                status="active",
                note="",
                created_at=now,
            )
        )
    fake.set_quote("ZZZE", Decimal("80"), "EUR")

    asked = asyncio.Event()
    answer = asyncio.Event()
    quotes = fake.get_quotes

    async def slow(requests: list[QuoteRequest]) -> QuoteBatch:
        asked.set()
        await answer.wait()
        return await quotes(requests)

    monkeypatch.setattr(fake, "get_quotes", slow)
    check = asyncio.create_task(
        check_alerts_once(factory, layer.quotes, state.settings, state.clock)
    )
    await asyncio.wait_for(asked.wait(), 5)
    # The check is waiting for its quote. The source is switched off under it, twice
    # over at once, and on again: each reload reads what is stored when its turn comes.
    with factory.begin() as session:
        provider_config.set_enabled(session, layer.registry, fake.id, False, now)
    await asyncio.gather(layer.reload(), layer.reload())
    assert layer.router.provider(fake.id) is None
    answer.set()
    result = await asyncio.wait_for(check, 5)
    assert (result.checked, result.fired, result.failures) == (1, 1, 0)
    with factory() as session:
        assert session.query(QuoteCache).filter_by(instrument_id=1).count() == 1
    with factory.begin() as session:
        provider_config.set_enabled(session, layer.registry, fake.id, True, now)
    await layer.reload()
    assert layer.router.provider(fake.id) is fake
    again = await check_alerts_once(factory, layer.quotes, state.settings, state.clock)
    assert again.failures == 0


async def test_two_reloads_at_once_end_on_what_is_stored_last(
    fake_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reload that read before a change must not be applied after one that read after it."""
    layer: DataLayer = fake_app.state.data
    fake = layer.fake
    assert fake is not None
    factory: sessionmaker[Session] = fake_app.state.session_factory
    now = fake_app.state.clock.now()
    wire = datalayer._wire
    first_read = asyncio.Event()
    loop = asyncio.get_running_loop()
    calls = 0

    def slow_first(*args: object) -> object:
        nonlocal calls
        calls += 1
        mine = calls
        wiring = wire(*args)  # type: ignore[arg-type]
        if mine == 1:
            loop.call_soon_threadsafe(first_read.set)
            # Held up after reading, as a slow disk would hold it.
            time.sleep(0.2)
        return wiring

    monkeypatch.setattr(datalayer, "_wire", slow_first)
    early = asyncio.create_task(layer.reload())
    await asyncio.wait_for(first_read.wait(), 5)
    with factory.begin() as session:
        provider_config.set_enabled(session, layer.registry, fake.id, False, now)
    await layer.reload()
    await early
    assert layer.router.provider(fake.id) is None
