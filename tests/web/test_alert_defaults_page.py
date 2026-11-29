"""The "New alerts" section of Settings: what the form for a new alert starts with.

Every symbol and price is made up.
"""

import re
from collections.abc import Callable
from decimal import Decimal as D
from html import unescape

import pytest
from httpx import AsyncClient
from sqlalchemy import inspect
from sqlalchemy.orm import Session, sessionmaker

from stocker.db.models import Alert, Instrument, Setting
from stocker.services import user_settings
from stocker.services.user_settings import AlertDefaults

HX = {"HX-Request": "true"}
SAVE = "/settings/alerts"
KEY = "alert_defaults"
TYPED = {"after_fire": "keep", "margin": "2.5", "cooldown": "90"}
TOO_FAR = "How far back the price has to move is from 0 to 50 percent."
TOO_LONG = "The time between two alerts is from 0 to 10080 minutes, which is a week."


def text_of(html: str) -> str:
    """What a page says, with its tags taken out and its spaces brought together."""
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))


def section(html: str) -> str:
    """The section of new alerts, to where it closes."""
    assert '<section id="alerts"' in html
    return html.split('<section id="alerts"', 1)[1].split("</section>", 1)[0]


def field(html: str, name: str) -> str:
    """The text field that sends ``name``."""
    found = re.search(rf'<input [^>]*name="{name}"[^>]*>', html)
    assert found is not None, name
    return found.group(0)


def chosen(html: str) -> str:
    """Which of the two choices of what happens after a firing is ticked."""
    ticked = re.findall(r'<input type="radio" name="after_fire" value="(\w+)"[^>]* checked', html)
    assert len(ticked) == 1, ticked
    return str(ticked[0])


def stored(db: sessionmaker[Session]) -> object:
    with db() as session:
        row = session.get(Setting, (1, KEY))
        return None if row is None else row.value


def every_column(db: sessionmaker[Session]) -> list[dict[str, object]]:
    """Every alert there is, each as every column of its row."""
    columns = [column.key for column in inspect(Alert).mapper.column_attrs]
    with db() as session:
        return [
            {key: getattr(alert, key) for key in columns}
            for alert in session.query(Alert).order_by(Alert.id)
        ]


async def test_the_form_shows_what_is_stored_and_the_defaults_when_nothing_is(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    html = (await client.get("/settings")).text
    assert '<a href="#alerts">New alerts</a>' in html
    part = section(html)
    assert chosen(part) == "spend"
    assert 'value="2"' in field(part, "margin")
    assert 'value="60"' in field(part, "cooldown")
    said = text_of(part)
    for wording in (
        "After it fires",
        "Spent once",
        "Keep alerting",
        "How far back before it can fire again",
        "At least this long between two firings",
        "This is what the form for a new alert starts with. No alert you already have is changed.",
    ):
        assert wording in said, wording
    # Reading the page stores nothing.
    assert stored(db) is None

    with db.begin() as session:
        user_settings.set_alert_defaults(session, AlertDefaults("keep", D("7.25"), 1440))
    part = section((await client.get("/settings")).text)
    assert chosen(part) == "keep"
    assert 'value="7.25"' in field(part, "margin")
    assert 'value="1440"' in field(part, "cooldown")


async def test_saving_stores_them_as_the_command_does(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    r = await client.post(SAVE, data=TYPED, headers=HX)
    assert r.status_code == 200 and "<html" not in r.text
    assert '<p class="said" role="status">Saved.</p>' in r.text
    assert chosen(r.text) == "keep"
    assert 'value="2.5"' in field(r.text, "margin")
    assert 'value="90"' in field(r.text, "cooldown")
    # H7, and exactly what ``stocker settings alert-defaults`` leaves.
    assert stored(db) == {"after_fire": "keep", "rearm_margin_pct": "2.5", "cooldown_minutes": 90}
    with db() as session:
        assert user_settings.alert_defaults(session) == AlertDefaults("keep", D("2.5"), 90)


async def test_saving_without_htmx_goes_back_to_the_section(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    r = await client.post(SAVE, data=TYPED)
    assert r.status_code == 303
    assert r.headers["location"] == "/settings#alerts"
    assert stored(db) == {"after_fire": "keep", "rearm_margin_pct": "2.5", "cooldown_minutes": 90}


@pytest.mark.parametrize(
    ("margin", "cooldown", "kept"),
    [("0", "0", ("0", 0)), ("50", "10080", ("50", 10080)), ("0.5", "1", ("0.5", 1))],
)
async def test_a_margin_and_a_wait_of_nothing_are_taken(
    client: AsyncClient,
    db: sessionmaker[Session],
    margin: str,
    cooldown: str,
    kept: tuple[str, int],
) -> None:
    r = await client.post(
        SAVE, data={"after_fire": "keep", "margin": margin, "cooldown": cooldown}, headers=HX
    )
    assert r.status_code == 200
    assert stored(db) == {
        "after_fire": "keep",
        "rearm_margin_pct": kept[0],
        "cooldown_minutes": kept[1],
    }


@pytest.mark.parametrize(
    ("margin", "cooldown", "beside", "sentence"),
    [
        ("50.01", "60", "margin", TOO_FAR),
        ("-1", "60", "margin", "Enter an amount, like 21.93."),
        ("abc", "60", "margin", "Enter an amount, like 21.93."),
        ("NaN", "60", "margin", "Enter an amount, like 21.93."),
        ("2", "10081", "cooldown", TOO_LONG),
        ("2", "1.5", "cooldown", "Enter a whole number of minutes, like 60."),
        ("2", "-5", "cooldown", "Enter a whole number of minutes, like 60."),
        ("2", "9" * 5000, "cooldown", "Enter a whole number of minutes, like 60."),
    ],
)
@pytest.mark.parametrize("htmx", [True, False])
async def test_what_is_out_of_range_is_refused_beside_its_field_and_stores_nothing(
    client: AsyncClient,
    db: sessionmaker[Session],
    margin: str,
    cooldown: str,
    beside: str,
    sentence: str,
    htmx: bool,
) -> None:
    with db.begin() as session:
        user_settings.set_alert_defaults(session, AlertDefaults("spend", D(3), 30))
    before = stored(db)
    r = await client.post(
        SAVE,
        data={"after_fire": "keep", "margin": margin, "cooldown": cooldown},
        headers=HX if htmx else {},
    )
    assert r.status_code == 422
    assert ("<html" in r.text) != htmx
    part = r.text if htmx else section(r.text)
    assert f'<p class="error" id="settings-alerts-{beside}-error" role="alert">{sentence}</p>' in (
        part
    )
    assert part.count('role="alert"') == 1
    assert 'aria-invalid="true"' in field(part, beside)
    other = "cooldown" if beside == "margin" else "margin"
    assert "aria-invalid" not in field(part, other)
    # The rest is as it was typed, and nothing says it was saved.
    assert chosen(part) == "keep"
    assert f'value="{cooldown if other == "cooldown" else margin}"' in field(part, other)
    assert "Saved." not in part
    assert stored(db) == before


async def test_both_fields_wrong_are_both_said(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    r = await client.post(
        SAVE, data={"after_fire": "keep", "margin": "51", "cooldown": "x"}, headers=HX
    )
    assert r.status_code == 422
    assert TOO_FAR in r.text
    assert "Enter a whole number of minutes, like 60." in r.text
    assert stored(db) is None


@pytest.mark.parametrize("after_fire", ["", "sometimes"])
async def test_a_choice_that_is_neither_is_refused(
    client: AsyncClient, db: sessionmaker[Session], after_fire: str
) -> None:
    r = await client.post(
        SAVE, data={"after_fire": after_fire, "margin": "2", "cooldown": "60"}, headers=HX
    )
    assert r.status_code == 422
    assert "Choose Spent once or Keep alerting." in r.text
    assert stored(db) is None


async def test_a_field_left_empty_stays_as_it_was(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    # As the command leaves what it is not given.
    with db.begin() as session:
        user_settings.set_alert_defaults(session, AlertDefaults("spend", D(3), 30))
    r = await client.post(
        SAVE, data={"after_fire": "keep", "margin": " ", "cooldown": ""}, headers=HX
    )
    assert r.status_code == 200
    assert 'value="3"' in field(r.text, "margin")
    assert 'value="30"' in field(r.text, "cooldown")
    assert stored(db) == {"after_fire": "keep", "rearm_margin_pct": "3", "cooldown_minutes": 30}


async def test_what_was_typed_is_escaped_when_it_is_shown_again(client: AsyncClient) -> None:
    r = await client.post(
        SAVE,
        data={"after_fire": "keep", "margin": '"><script>x</script>', "cooldown": "60"},
        headers=HX,
    )
    assert r.status_code == 422
    assert "<script>" not in r.text


async def test_no_stored_alert_is_changed_by_new_defaults(
    client: AsyncClient, db: sessionmaker[Session], add_alert: Callable[..., int]
) -> None:
    add_alert(threshold="76")
    add_alert(threshold="60", direction="falls_to", status="fired")
    add_alert(threshold="90", status="paused", note="mine")
    before = every_column(db)
    assert len(before) == 3

    assert (await client.post(SAVE, data=TYPED, headers=HX)).status_code == 200
    assert (
        await client.post(
            SAVE, data={"after_fire": "spend", "margin": "0", "cooldown": "0"}, headers=HX
        )
    ).status_code == 200

    assert every_column(db) == before


async def test_the_form_for_a_new_alert_starts_with_them(
    client: AsyncClient, add_stock: Callable[..., Instrument]
) -> None:
    stock = add_stock("ZZZE")
    await client.post(SAVE, data=TYPED, headers=HX)
    r = await client.get(f"/alerts/form?instrument_id={stock.id}&where=stock", headers=HX)
    assert r.status_code == 200
    assert chosen(r.text) == "keep"
    assert 'value="2.5"' in field(r.text, "margin")
    assert 'value="90"' in field(r.text, "cooldown")


async def test_saving_from_another_site_is_refused(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    r = await client.post(SAVE, data=TYPED, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    assert stored(db) is None
