"""The dividends received on a stock's page: confirming one with what arrived, ignoring
and restoring one, and adding one no source reported.

Every symbol, name, price, dividend and rate is made up. The clock stands at a Monday
afternoon.
"""

import re
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D
from html import unescape
from pathlib import Path
from typing import Any

import pytest
import time_machine
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.datalayer import DataLayer
from stocker.db.models import (
    CorporateAction,
    DividendEntry,
    Instrument,
    InstrumentSymbol,
    Transaction,
)
from stocker.main import create_app
from stocker.providers.fake import FakeProvider
from stocker.services import portfolios, user_settings

NOW = datetime(2026, 6, 15, 15, 0, tzinfo=UTC)
HX = {"HX-Request": "true"}
EX = date(2026, 3, 2)


@pytest.fixture(autouse=True)
def monday() -> Iterator[None]:
    # Before the application starts: its calendars are read from the clock's day.
    with time_machine.travel(NOW, tick=False):
        yield


def words(html: str) -> str:
    """What a page says, with its tags taken out and its spaces made single."""
    return " ".join(re.sub(r"<[^>]+>", " ", unescape(html)).split())


def part(html: str, name: str) -> str:
    """The section of a page with that id, tags and all."""
    start = html.index(f'<section id="{name}"')
    return html[start : html.index("</section>", start)]


def stock(
    db: sessionmaker[Session],
    symbol: str = "ZZZD",
    *,
    currency: str = "GBP",
    scale: int = 1,
    kind: str = "share",
    display: str = "GBP",
) -> int:
    with db.begin() as session:
        user_settings.set_display_currency(session, display)
        instrument = Instrument(
            kind=kind,
            mic="XLON",
            ticker=symbol,
            name="Made-up Dividend Co",
            quote_currency=currency,
            quote_unit_scale=scale,
            created_at=NOW,
        )
        session.add(instrument)
        session.flush()
        session.add(InstrumentSymbol(instrument_id=instrument.id, provider="fake", symbol=symbol))
        return instrument.id


def bought(
    db: sessionmaker[Session],
    instrument_id: int,
    quantity: str = "60",
    on: date = date(2025, 1, 10),
    broker: str = "Broker A",
) -> int:
    with db.begin() as session:
        portfolio = portfolios.find_portfolio(session, broker) or portfolios.create_portfolio(
            session, broker, now=NOW
        )
        session.add(
            Transaction(
                user_id=1,
                portfolio_id=portfolio.id,
                instrument_id=instrument_id,
                side="buy",
                trade_date=on,
                quantity=D(quantity),
                price=D("10"),
                fee_currency="GBP",
                paid_currency="GBP",
                created_at=NOW,
            )
        )
        return portfolio.id


def entry(
    db: sessionmaker[Session],
    instrument_id: int,
    portfolio_id: int,
    *,
    ex: date = EX,
    per_share: str = "0.43",
    shares: str = "60",
    currency: str = "GBP",
    total: str | None = None,
    status: str = "estimated",
    source: str = "auto",
    check: str | None = None,
    pay: date | None = None,
) -> int:
    """A dividend entry as a refresh, or the user, left it."""
    gross = D(per_share) * D(shares)
    with db.begin() as session:
        row = DividendEntry(
            portfolio_id=portfolio_id,
            instrument_id=instrument_id,
            ex_date=ex,
            pay_date=pay,
            currency=currency,
            per_share=D(per_share),
            shares_held=D(shares),
            gross_total=gross,
            tax_withheld=D(0),
            received_currency=currency,
            received_total=gross if total is None else D(total),
            source=source,
            status=status,
            unit_check=check,
            created_at=NOW,
            updated_at=NOW,
        )
        session.add(row)
        session.flush()
        return row.id


def reported(db: sessionmaker[Session], instrument_id: int, ex: date, amount: str) -> None:
    """A dividend as a source reported it, per share."""
    with db.begin() as session:
        session.add(
            CorporateAction(
                instrument_id=instrument_id,
                type="dividend",
                ex_date=ex,
                amount=D(amount),
                currency="GBP",
                source="fake",
                status="applied",
                detected_at=NOW,
            )
        )


def read(db: sessionmaker[Session], entry_id: int) -> DividendEntry:
    with db() as session:
        return session.get_one(DividendEntry, entry_id)


def every(db: sessionmaker[Session]) -> list[DividendEntry]:
    with db() as session:
        return list(session.scalars(select(DividendEntry).order_by(DividendEntry.id)))


@pytest.fixture
def held(db: sessionmaker[Session], fake_provider: FakeProvider) -> tuple[int, int]:
    """A share in pounds, 60 of it held since January 2025: the instrument and the portfolio."""
    fake_provider.set_quote("ZZZD", D("12"), "GBP")
    instrument_id = stock(db)
    return instrument_id, bought(db, instrument_id)


# --- the list ------------------------------------------------------------------------------


async def test_the_dividends_are_listed_newest_first_under_the_splits_with_their_total(
    client: AsyncClient, db: sessionmaker[Session], held: tuple[int, int]
) -> None:
    i, p = held
    entry(db, i, p, ex=date(2025, 9, 1), per_share="0.40", total="20.40", status="confirmed")
    with db.begin() as session:
        row = session.scalars(select(DividendEntry)).one()
        row.tax_withheld, row.pay_date = D("3.60"), date(2025, 9, 15)
    e = entry(db, i, p)
    page = (await client.get(f"/stocks/{i}")).text
    assert page.index('id="splits"') < page.index('id="dividends"')
    section = part(page, "dividends")
    text = words(section)
    newest = "2 Mar 2026 Broker A 60 at £0.43 £25.80 Estimated"
    older = "1 Sept 2025 Broker A 60 at £0.40 £20.40 tax withheld £3.60 paid 15 Sept 2025 Confirmed"
    assert text.index(newest) < text.index(older)
    assert "Dividends received: £46.20" in text and "(estimated)" not in text
    # One that counts can be confirmed or ignored, and one can be added.
    assert f'action="/dividends/{e}/confirm"' in section
    assert f'action="/dividends/{e}/ignore"' in section
    assert f'action="/dividends/{e}/restore"' not in section
    assert f'action="/stocks/{i}/dividends"' in section and "Add a dividend" in text
    assert 'hx-target="#dividends"' in section
    # The form to confirm opens with the estimate filled in, and its currency.
    form = section[section.index(f'action="/dividends/{e}/confirm"') :]
    assert 'name="received_total" type="text" inputmode="decimal" value="25.8"' in form
    assert 'name="received_currency" type="text" value="GBP"' in form


async def test_a_stock_with_no_dividend_says_so_and_has_no_total(
    client: AsyncClient, held: tuple[int, int]
) -> None:
    text = words(part((await client.get(f"/stocks/{held[0]}")).text, "dividends"))
    assert "No dividend of this is stored for you." in text
    assert "Dividends received:" not in text and "Add a dividend" in text


async def test_a_flagged_dividend_is_listed_marked_and_not_in_the_total_until_confirmed(
    client: AsyncClient, db: sessionmaker[Session], held: tuple[int, int]
) -> None:
    i, p = held
    entry(db, i, p, ex=date(2025, 9, 1), per_share="0.40")
    flagged = entry(db, i, p, per_share="43", check="too_large")
    text = words(part((await client.get(f"/stocks/{i}")).text, "dividends"))
    assert "2 Mar 2026 Broker A 60 at £43.00 £2,580.00 Estimated" in text
    assert "Check this amount: it is unusually large for the share price." in text
    assert "Dividends received: £24.00" in text
    # Said once, and with no command to type.
    sentence = (
        "Dividend entries left out of the dividends received, because their amount needs"
        " checking: 2 Mar 2026."
    )
    assert text.count(sentence) == 1 and "stocker dividend" not in text

    r = await client.post(
        f"/dividends/{flagged}/confirm", data={"received_total": "25.80"}, headers=HX
    )
    assert r.status_code == 200
    text = words(part(r.text, "dividends"))
    assert "Dividends received: £49.80" in text
    assert "needs checking" not in text and "Check this amount" not in text
    assert "2 Mar 2026 Broker A 60 at £43.00 £25.80 Confirmed" in text


async def test_a_dividend_too_small_for_the_price_says_so(
    client: AsyncClient, db: sessionmaker[Session], held: tuple[int, int]
) -> None:
    i, p = held
    entry(db, i, p, per_share="0.0001", check="too_small")
    text = words(part((await client.get(f"/stocks/{i}")).text, "dividends"))
    assert "Check this amount: it is unusually small for the share price." in text
    # Nothing is counted, so no total stands there as if it were nothing.
    assert "Dividends received:" not in text


async def test_a_dividend_in_another_currency_is_shown_converted_and_estimated(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZD", D("12"), "GBP")
    i = stock(db, display="USD")
    p = bought(db, i)
    entry(db, i, p, total="21.93", status="confirmed", pay=date(2026, 3, 10))
    # The rate of the day it was paid, not of its ex-date.
    fake_provider.set_historical_rate("GBP", "USD", date(2026, 3, 10), D("1.30"))
    fake_provider.set_historical_rate("GBP", "USD", EX, D("9"))
    text = words(part((await client.get(f"/stocks/{i}")).text, "dividends"))
    assert "£21.93 ≈ US$28.51 (estimated)" in text
    assert "Dividends received: US$28.51 (estimated)" in text


async def test_a_dividend_at_a_rate_not_yet_final_says_so(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZD", D("12"), "GBP")
    i = stock(db, display="USD")
    p = bought(db, i)
    entry(db, i, p, ex=date(2026, 6, 15), total="21.93")
    fake_provider.set_historical_rate("GBP", "USD", date(2026, 6, 15), D("1.30"))
    text = words(part((await client.get(f"/stocks/{i}")).text, "dividends"))
    assert "£21.93 ≈ US$28.51 (estimated; a recent day's rate, not final)" in text
    assert "Dividends received: US$28.51 (estimated; a recent day's rate, not final)" in text


async def test_a_dividend_with_no_rate_is_listed_unconverted_and_named_as_left_out(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZD", D("12"), "GBP")
    i = stock(db, display="USD")
    p = bought(db, i)
    entry(db, i, p, total="21.93")
    text = words(part((await client.get(f"/stocks/{i}")).text, "dividends"))
    assert "2 Mar 2026 Broker A 60 at £0.43 £21.93 Estimated" in text
    assert "≈" not in text and "Dividends received:" not in text
    assert (
        "Dividend entries left out of the dividends received, because no source had an"
        " exchange rate into USD for their day when asked: 2 Mar 2026."
    ) in text


async def test_a_pence_share_has_its_dividend_per_share_in_pence_and_nothing_cut(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZP", D("0.742"), "GBP")
    i = stock(db, "ZZZP", scale=100)
    p = bought(db, i)
    entry(db, i, p, per_share="0.02345")
    # In dollars it is no price in pence, whatever the share is quoted in.
    entry(db, i, p, ex=date(2025, 9, 1), per_share="0.25", currency="USD", status="ignored")
    text = words(part((await client.get(f"/stocks/{i}")).text, "dividends"))
    assert "60 at 2.345p £1.41 Estimated" in text
    assert "60 at US$0.25 US$15.00 Ignored" in text


async def test_the_dividends_are_those_of_the_portfolio_the_page_shows(
    client: AsyncClient, db: sessionmaker[Session], held: tuple[int, int]
) -> None:
    i, a = held
    b = bought(db, i, "40", broker="Broker B")
    entry(db, i, a)
    entry(db, i, b, shares="40")
    text = words(part((await client.get(f"/stocks/{i}")).text, "dividends"))
    assert "Broker A 60 at £0.43" in text and "Broker B 40 at £0.43" in text
    assert "Dividends received: £43.00" in text
    page = (await client.get(f"/stocks/{i}?portfolio={b}")).text
    text = words(part(page, "dividends"))
    assert "60 at £0.43" not in text and "Broker B 40 at £0.43" in text
    assert "Dividends received: £17.20" in text
    assert f'name="portfolio" value="{b}"' in part(page, "dividends")
    # With scripts on, the switch brings the dividends along with the position.
    switched = (await client.get(f"/stocks/{i}/position?portfolio={b}", headers=HX)).text
    assert switched.lstrip().startswith('<section id="position"')
    assert 'hx-swap-oob="true"' in part(switched, "dividends")[:80]
    assert "Dividends received: £17.20" in words(part(switched, "dividends"))


# --- confirm -------------------------------------------------------------------------------


async def test_confirming_a_dividend_with_what_arrived_sticks(
    client: AsyncClient, db: sessionmaker[Session], held: tuple[int, int]
) -> None:
    i, p = held
    e = entry(db, i, p)
    r = await client.post(
        f"/dividends/{e}/confirm",
        data={"received_total": "21.93", "tax_withheld": "3.87", "pay_date": "2026-06-10"},
    )
    assert r.status_code == 303 and r.headers["location"] == f"/stocks/{i}#dividends"
    row = read(db, e)
    assert (row.status, row.received_total, row.tax_withheld) == (
        "confirmed",
        D("21.93"),
        D("3.87"),
    )
    assert (row.pay_date, row.received_currency) == (date(2026, 6, 10), "GBP")
    text = words(part((await client.get(f"/stocks/{i}")).text, "dividends"))
    assert "£21.93 tax withheld £3.87 paid 10 Jun 2026 Confirmed" in text


async def test_saving_the_estimate_as_it_stands_confirms_it_and_brings_the_position_along(
    client: AsyncClient, db: sessionmaker[Session], held: tuple[int, int]
) -> None:
    i, p = held
    e = entry(db, i, p)
    typed = {
        "received_total": "25.8",
        "received_currency": "GBP",
        "tax_withheld": "",
        "pay_date": "",
    }
    r = await client.post(f"/dividends/{e}/confirm", data=typed, headers=HX)
    assert r.status_code == 200
    row = read(db, e)
    assert (row.status, row.received_total, row.tax_withheld, row.pay_date) == (
        "confirmed",
        D("25.8"),
        D("0"),
        None,
    )
    assert r.text.lstrip().startswith('<section id="dividends"') and "<html" not in r.text
    assert "£25.80 Confirmed" in words(part(r.text, "dividends"))
    # The position counts dividends too: it comes with the answer, to its own place.
    assert 'hx-swap-oob="true"' in part(r.text, "position")[:80]
    assert "Dividends received: £25.80" in words(part(r.text, "position"))


async def test_a_dividend_can_be_confirmed_in_the_currency_it_arrived_in(
    client: AsyncClient, db: sessionmaker[Session], held: tuple[int, int]
) -> None:
    i, p = held
    e = entry(db, i, p)
    r = await client.post(
        f"/dividends/{e}/confirm",
        data={"received_total": "30", "received_currency": " eur "},
        headers=HX,
    )
    assert r.status_code == 200
    assert (read(db, e).received_currency, read(db, e).received_total) == ("EUR", D("30"))
    r = await client.post(
        f"/dividends/{e}/confirm",
        data={"received_total": "30", "received_currency": "GBX"},
        headers=HX,
    )
    assert r.status_code == 422
    assert "GBX is not a currency a dividend can be in" in words(r.text)
    assert read(db, e).received_currency == "EUR"


async def test_a_pay_date_before_the_ex_date_marks_its_field_and_changes_nothing(
    client: AsyncClient, db: sessionmaker[Session], held: tuple[int, int]
) -> None:
    i, p = held
    e = entry(db, i, p)
    typed = {"received_total": "21.93", "tax_withheld": "3.87", "pay_date": "2026-03-01"}
    r = await client.post(f"/dividends/{e}/confirm", data=typed, headers=HX)
    assert r.status_code == 422
    section = part(r.text, "dividends")
    assert "A dividend cannot be paid before its ex-date." in words(section)
    field = section[section.index('name="pay_date"') - 200 : section.index('name="pay_date"') + 200]
    assert 'aria-invalid="true"' in field and 'value="2026-03-01"' in field
    # The form is open, with what was typed still in it, and no other field is marked.
    assert "<details open" in section and 'value="21.93"' in section
    assert section.count('aria-invalid="true"') == 1
    assert 'id="position"' not in r.text
    row = read(db, e)
    assert (row.status, row.received_total, row.pay_date) == ("estimated", D("25.80"), None)
    # Without scripts the refusal is the page, with the same sentence in it.
    r = await client.post(f"/dividends/{e}/confirm", data=typed)
    assert r.status_code == 422 and "<html" in r.text
    assert "A dividend cannot be paid before its ex-date." in words(part(r.text, "dividends"))


async def test_what_is_no_amount_or_no_day_marks_its_own_field(
    client: AsyncClient, db: sessionmaker[Session], held: tuple[int, int]
) -> None:
    i, p = held
    e = entry(db, i, p)
    typed = {"received_total": "", "tax_withheld": "-1", "pay_date": "10/06/2026"}
    r = await client.post(f"/dividends/{e}/confirm", data=typed, headers=HX)
    assert r.status_code == 422
    section = part(r.text, "dividends")
    assert section.count('aria-invalid="true"') == 3
    assert words(section).count("Enter an amount, like 21.93.") == 2
    assert "Enter a date as year-month-day, like 2026-06-10." in words(section)
    assert read(db, e).status == "estimated"


async def test_an_amount_written_the_german_way_is_read_in_a_german_locale(
    tmp_path: Path,
) -> None:
    settings = Settings(
        data_dir=tmp_path / "data", provider="fake", scheduler_enabled=False, locale="de_DE"
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        db: sessionmaker[Session] = app.state.session_factory
        i = stock(db)
        e = entry(db, i, bought(db, i))
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://localhost",
            headers={"Origin": "http://localhost"},
        ) as client:
            # The estimate is filled in as a German types it.
            page = (await client.get(f"/stocks/{i}")).text
            assert 'name="received_total" type="text" inputmode="decimal" value="25,8"' in page
            r = await client.post(
                f"/dividends/{e}/confirm", data={"received_total": "21.93"}, headers=HX
            )
            assert r.status_code == 422 and read(db, e).status == "estimated"
            r = await client.post(
                f"/dividends/{e}/confirm",
                data={"received_total": "21,93", "tax_withheld": "3,87"},
                headers=HX,
            )
            assert r.status_code == 200
            row = read(db, e)
            assert (row.received_total, row.tax_withheld) == (D("21.93"), D("3.87"))


async def test_a_dividend_that_is_not_there_is_a_404(client: AsyncClient) -> None:
    for action in ("confirm", "ignore", "restore"):
        r = await client.post(f"/dividends/999/{action}", data={"received_total": "1"})
        assert r.status_code == 404


# --- ignore and restore --------------------------------------------------------------------


async def test_ignoring_and_restoring_a_dividend(
    client: AsyncClient,
    db: sessionmaker[Session],
    data: DataLayer,
    held: tuple[int, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    i, p = held
    reported(db, i, EX, "0.43")
    e = entry(db, i, p)
    asked: list[tuple[int, int | None]] = []
    real = data.dividends.refresh

    async def recording(ref: Any, portfolio_id: int | None = None) -> Any:
        asked.append((ref.instrument_id, portfolio_id))
        return await real(ref, portfolio_id)

    monkeypatch.setattr(data.dividends, "refresh", recording)

    r = await client.post(f"/dividends/{e}/ignore", headers=HX)
    assert r.status_code == 200 and read(db, e).status == "ignored"
    section = part(r.text, "dividends")
    assert "60 at £0.43 £25.80 Ignored" in words(section)
    assert "Dividends received:" not in words(section)
    assert f'action="/dividends/{e}/restore"' in section
    assert f'action="/dividends/{e}/ignore"' not in section
    assert f'action="/dividends/{e}/confirm"' not in section
    assert "Dividends received" not in words(part(r.text, "position"))
    assert asked == []

    # Ignored twice: refused with its sentence, and nothing changed.
    r = await client.post(f"/dividends/{e}/ignore", headers=HX)
    assert r.status_code == 422 and "is already ignored." in words(r.text)

    r = await client.post(f"/dividends/{e}/restore", headers=HX)
    assert r.status_code == 200 and read(db, e).status == "estimated"
    # An estimate again, so it is worked out again, for its own portfolio.
    assert asked == [(i, p)]
    text = words(part(r.text, "dividends"))
    assert "60 at £0.43 £25.80 Estimated" in text and "Dividends received: £25.80" in text

    r = await client.post(f"/dividends/{e}/restore", headers=HX)
    assert r.status_code == 422
    assert "is not ignored, so there is nothing to restore." in words(r.text)
    assert asked == [(i, p)]


async def test_a_restored_estimate_with_nothing_left_to_estimate_is_said_to_be_gone(
    client: AsyncClient, db: sessionmaker[Session], held: tuple[int, int]
) -> None:
    i, p = held
    # No source reports this dividend any more.
    e = entry(db, i, p, status="ignored")
    r = await client.post(f"/dividends/{e}/restore", headers=HX)
    assert r.status_code == 200 and every(db) == []
    text = words(part(r.text, "dividends"))
    assert (
        "That dividend was restored, and then removed: by the trades and the dividends"
        " stored now, there is nothing to estimate."
    ) in text
    assert "No dividend of this is stored for you." in text


async def test_a_restored_dividend_typed_by_hand_is_confirmed_again_and_nothing_is_asked(
    client: AsyncClient,
    db: sessionmaker[Session],
    data: DataLayer,
    held: tuple[int, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    i, p = held
    e = entry(db, i, p, status="ignored", source="manual")

    async def never(*args: Any, **more: Any) -> Any:
        raise AssertionError("nothing is worked out again for a dividend typed by hand")

    monkeypatch.setattr(data.dividends, "refresh", never)
    r = await client.post(f"/dividends/{e}/restore")
    assert r.status_code == 303 and read(db, e).status == "confirmed"


# --- one no source reported ----------------------------------------------------------------


def typed_dividend(portfolio_id: int, **changed: str) -> dict[str, str]:
    return {
        "portfolio_id": str(portfolio_id),
        "ex_date": "2025-09-01",
        "per_share": "0.40",
        "currency": "GBP",
        "received_total": "20.40",
        "received_currency": "",
        "tax_withheld": "3.60",
        "pay_date": "2025-09-15",
        **changed,
    }


async def test_a_dividend_added_by_hand_is_stored_confirmed_on_the_shares_held_that_day(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZD", D("12"), "GBP")
    i = stock(db)
    p = bought(db, i, "30")
    with db.begin() as session:
        for on, status in ((date(2025, 6, 2), "applied"), (date(2025, 7, 1), "ignored")):
            session.add(
                CorporateAction(
                    instrument_id=i,
                    type="split",
                    ex_date=on,
                    ratio_from=1,
                    ratio_to=2,
                    source="fake",
                    status=status,
                    detected_at=NOW,
                )
            )
    r = await client.post(f"/stocks/{i}/dividends", data=typed_dividend(p), headers=HX)
    assert r.status_code == 200
    (row,) = every(db)
    # 30 bought, and one split that applies before the ex-date: 60 held when it began.
    assert (row.shares_held, row.gross_total, row.per_share) == (D("60"), D("24"), D("0.40"))
    assert (row.source, row.status, row.unit_check) == ("manual", "confirmed", None)
    assert (row.received_total, row.received_currency, row.currency) == (D("20.40"), "GBP", "GBP")
    assert (row.tax_withheld, row.pay_date) == (D("3.60"), date(2025, 9, 15))
    assert (row.portfolio_id, row.instrument_id, row.ex_date) == (p, i, date(2025, 9, 1))
    section = part(r.text, "dividends")
    assert "60 at £0.40 £20.40 tax withheld £3.60 paid 15 Sept 2025 Confirmed" in words(section)
    assert "Dividends received: £20.40" in words(part(r.text, "position"))
    # The form is closed and empty again.
    assert "<details open" not in section and 'value="20.40"' not in section

    # Before the split the same holding was 30 shares; without scripts it is the page again.
    before = typed_dividend(p, ex_date="2025-03-03", pay_date="", tax_withheld="", currency="")
    r = await client.post(f"/stocks/{i}/dividends", data=before)
    assert r.status_code == 303 and r.headers["location"] == f"/stocks/{i}#dividends"
    row = every(db)[1]
    assert (row.shares_held, row.tax_withheld, row.pay_date, row.currency) == (
        D("30"),
        D("0"),
        None,
        "GBP",
    )


async def test_a_dividend_for_a_day_nothing_was_held_is_refused(
    client: AsyncClient, db: sessionmaker[Session], held: tuple[int, int]
) -> None:
    i, p = held
    empty = bought(db, i, "5", on=date(2026, 1, 5), broker="Broker B")
    # Bought on the ex-date itself is too late, and so is a portfolio that came later.
    for typed in (
        typed_dividend(p, ex_date="2025-01-10", pay_date=""),
        typed_dividend(p, ex_date="2024-12-02", pay_date=""),
        typed_dividend(empty),
    ):
        r = await client.post(f"/stocks/{i}/dividends", data=typed, headers=HX)
        assert r.status_code == 422, typed
        section = part(r.text, "dividends")
        assert "That portfolio held none of this when that day began" in words(section)
        field = section[
            section.index('name="ex_date"') - 200 : section.index('name="ex_date"') + 250
        ]
        assert 'aria-invalid="true"' in field
        assert "<details open" in section and 'value="20.40"' in section
    assert every(db) == []


async def test_a_dividend_on_a_day_that_has_one_already_is_refused_without_naming_a_command(
    client: AsyncClient, db: sessionmaker[Session], held: tuple[int, int]
) -> None:
    i, p = held
    entry(db, i, p, ex=date(2025, 9, 1), status="ignored")
    r = await client.post(f"/stocks/{i}/dividends", data=typed_dividend(p), headers=HX)
    assert r.status_code == 422
    text = words(part(r.text, "dividends"))
    assert "That portfolio already has a dividend of this on that day" in text
    assert "stocker dividend" not in r.text and len(every(db)) == 1


async def test_what_is_wrong_in_a_dividend_typed_by_hand_marks_its_field(
    client: AsyncClient, db: sessionmaker[Session], held: tuple[int, int]
) -> None:
    i, p = held
    url = f"/stocks/{i}/dividends"
    for typed, name, sentence in (
        (typed_dividend(p, per_share="abc"), "per_share", "Enter an amount, like 21.93."),
        (typed_dividend(p, received_total=""), "received_total", "Enter an amount, like 21.93."),
        (typed_dividend(p, tax_withheld="x"), "tax_withheld", "Enter an amount, like 21.93."),
        (typed_dividend(p, ex_date=""), "ex_date", "Enter a date as year-month-day"),
        (
            typed_dividend(p, ex_date="2026-07-01", pay_date=""),
            "ex_date",
            "cannot be in the future",
        ),
        (typed_dividend(p, pay_date="2025-08-01"), "pay_date", "cannot be paid before its ex-date"),
        (typed_dividend(p, currency="GBX"), "currency", "GBX is not a currency a dividend can be"),
        (typed_dividend(p, received_currency="zz"), "received_currency", "ZZ is not a currency"),
        (typed_dividend(999), "portfolio_id", "That portfolio is no longer there."),
        ({**typed_dividend(p), "portfolio_id": ""}, "portfolio_id", "Choose a portfolio."),
    ):
        r = await client.post(url, data=typed, headers=HX)
        assert r.status_code == 422, name
        section = part(r.text, "dividends")
        assert sentence in words(section), name
        assert section.count('aria-invalid="true"') == 1, name
        at = section.index(f'name="{name}"')
        assert 'aria-invalid="true"' in section[at - 250 : at + 300], name
    assert every(db) == []


async def test_the_form_for_a_dividend_names_the_portfolios_and_the_shares_currency(
    client: AsyncClient, db: sessionmaker[Session], held: tuple[int, int]
) -> None:
    i, p = held
    b = bought(db, i, "40", broker="Broker B")
    page = (await client.get(f"/stocks/{i}?portfolio={b}")).text
    form = part(page, "dividends")
    form = form[form.index(f'action="/stocks/{i}/dividends"') :]
    assert f'<option value="{p}">Broker A</option>' in form
    # The portfolio the page shows is the one offered first.
    assert f'<option value="{b}" selected>Broker B</option>' in form
    assert 'name="currency" type="text" value="GBP"' in form
    for name in ("ex_date", "per_share", "received_total", "received_currency", "tax_withheld"):
        assert f'name="{name}"' in form
    assert 'name="pay_date" type="date"' in form and 'name="ex_date" type="date"' in form
