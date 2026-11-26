"""A day of alerts end to end, on a clock that is moved: design §13 step 6's "done when".

Wednesday 4 March 2026. Six stocks on three markets, each with one alert typed into the
form the evening before, as a person would do it in a browser: a rise, a fall, a rise
that keeps alerting, a move within a day, a fall of a share quoted in pence, and a rise
that follows what the shares held cost. The clock is then moved through the day, a price
is told to the fake provider at each step, stamped with the clock's time, and the alert
check is run as the scheduler runs it. One webhook is saved; what answers for it fails
its first call. The times and the figures are those of "The golden alerts" in the plan,
worked by hand. Every symbol, name, price and rate is made up.

New York (``XNYS``) trades 14:30 to 21:00 UTC that day, Frankfurt (``XETR``) and London
(``XLON``) 08:00 to 16:30 UTC.
"""

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal as D
from html import unescape
from pathlib import Path
from typing import Any

import httpx
import pytest
import time_machine
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.datalayer import DataLayer
from stocker.db.models import Alert, Instrument, NotificationLog
from stocker.domain.errors import ProviderUnavailable
from stocker.domain.types import SearchHit, Split, SymbolInfo
from stocker.providers.fake import FakeProvider
from stocker.scheduler.jobs import CheckResult, FailureLog, check_and_deliver
from stocker.services.outbox import saved_notifiers

# The evening before, while New York is still open: when the alerts are typed.
EVENING = datetime(2026, 3, 3, 20, 0, tzinfo=UTC)
DAY = date(2026, 3, 4)
HX = {"HX-Request": "true"}
HOOK = "https://ha.example/api/webhook/s3cr3t-t0ken?key=qu3ry"
# No part of the webhook's address may be seen anywhere once it is typed.
HOOK_PARTS = ("s3cr3t", "ha.example", "qu3ry")

# The three markets, as the fake provider names them: a user's own exchange table in
# the data directory, as in ``test_acceptance_screens.py``. London is here for the share
# quoted in pence (pre-flight ruling 124).
FAKE_EXCHANGES = """
[XETR]
name = "Xetra"
short_name = "Frankfurt (Xetra)"
country = "DE"
timezone = "Europe/Berlin"
currency = "EUR"
calendar = "XETR"
[XETR.symbols.fake]
format = "{ticker}"
exchange_codes = ["FAKE-DE"]

[XLON]
name = "London Stock Exchange"
short_name = "London"
country = "GB"
timezone = "Europe/London"
currency = "GBP"
calendar = "XLON"
[XLON.symbols.fake]
format = "{ticker}"
exchange_codes = ["FAKE-UK"]

[XNYS]
name = "New York Stock Exchange"
short_name = "New York"
country = "US"
timezone = "America/New_York"
currency = "USD"
calendar = "XNYS"
[XNYS.symbols.fake]
format = "{ticker}"
exchange_codes = ["FAKE-US"]
"""

# (symbol, name, currency, units of the quote in one of the currency, the fake's code
# for its exchange, the MIC that code means, the price the evening before as the source
# quotes it, its previous close)
STOCKS = (
    ("ZZZU", "Made-up Rise Co", "USD", 1, "FAKE-US", "XNYS", "395", "395"),
    ("ZZZS", "Made-up Split Co", "USD", 1, "FAKE-US", "XNYS", "330", "330"),
    ("ZZZK", "Made-up Keep Co", "USD", 1, "FAKE-US", "XNYS", "398", "398"),
    ("ZZZD", "Made-up Day Co", "USD", 1, "FAKE-US", "XNYS", "100", "100"),
    ("ZZZP", "Made-up Penny Co", "GBP", 100, "FAKE-UK", "XLON", "74.2", "74.2"),
    ("ZZZE", "Made-up Euro Co", "EUR", 1, "FAKE-DE", "XETR", "55", "55"),
)
# What each is quoted in, as its source names it: pence for the share quoted in pence.
QUOTED_IN = {
    "ZZZU": "USD",
    "ZZZS": "USD",
    "ZZZK": "USD",
    "ZZZD": "USD",
    "ZZZP": "GBp",
    "ZZZE": "EUR",
}

# The first words of each firing's message, in the order they are made.
OPENED = "ZZZU opened at US$412.00, past your US$400.00 target."
KEPT = "ZZZK rose to US$401.00, at or above your target of US$400.00."
MOVED = "ZZZD is down 5.1% today, at US$94.90. Your alert is for a move of 5% in a day."
SPLIT_FELL = "ZZZS fell to US$99.00, at or below your target of US$100.00."
PENNY_FELL = "ZZZP fell to 69p, at or below your target of 70p."
FOLLOWED = "ZZZE rose to €72.50, at or above €72.00, which is 20% above your cost."
KEPT_AGAIN = "ZZZK rose to US$402.00, at or above your target of US$400.00."

# The causes that are an alert firing: a split's notice is none.
FIRINGS = ("target_reached", "opened_past", "moved_in_a_day")


@pytest.fixture
def clock() -> Iterator[time_machine.Traveller]:
    """The clock, standing at the evening before from before the application starts:
    its calendars are read from the clock's day. This file's own (ruling 31)."""
    with time_machine.travel(EVENING, tick=False) as traveller:
        yield traveller


@pytest.fixture
def settings(tmp_path: Path, clock: time_machine.Traveller) -> Settings:
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    (data_dir / "exchanges.toml").write_text(FAKE_EXCHANGES, encoding="utf-8")
    return Settings(data_dir=data_dir, provider="fake", scheduler_enabled=False)


def text_of(html: str) -> str:
    """What a page says: scripts and tags taken out, and spaces brought together."""
    html = re.sub(r"<script\b.*?</script>", " ", html, flags=re.DOTALL)
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))


def named(text: str, pattern: str) -> int:
    """The id that ``text``, a page or an address, names by ``pattern``: one group of digits."""
    found = re.search(pattern, text)
    assert found, pattern
    return int(found[1])


@dataclass
class Hook:
    """What answers for the webhook: it fails the first call made to it, or as many
    as it is told to, and records every one."""

    # How many of the first calls are answered with a failure.
    failing: int = 1
    # Each call, answered or not: the address posted to, and the JSON it carried.
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def answer(self, request: httpx.Request) -> httpx.Response:
        # A number that is not whole is read as a decimal, never a float.
        self.calls.append((str(request.url), json.loads(request.content, parse_float=D)))
        return httpx.Response(500 if len(self.calls) <= self.failing else 200)

    @property
    def arrived(self) -> list[dict[str, Any]]:
        """The payloads that were answered with success, in order."""
        return [payload for _address, payload in self.calls[self.failing :]]


@dataclass(frozen=True)
class Seen:
    """What a step of the day left behind, read once its check was over."""

    result: CheckResult
    # The Alerts page: all of it in words, and the row of each alert, by its symbol.
    alerts: str
    rows: dict[str, str]
    # The notification log, in words.
    log: str
    # ``GET /api/v1/notifications``: the newest first.
    api: list[dict[str, Any]]
    # The bell's list, in words.
    bell: str
    # How many calls had been made to the webhook by then, failed ones too.
    calls: int

    @property
    def fired(self) -> list[str]:
        """The message of each alert firing so far, the oldest first."""
        return [entry["body"] for entry in reversed(self.api) if entry["cause"] in FIRINGS]


@dataclass
class World:
    """The running application with what the day is played on."""

    client: AsyncClient
    db: sessionmaker[Session]
    data: DataLayer
    settings: Settings
    fake: FakeProvider
    clock: time_machine.Traveller
    hook: Hook
    failure_log: FailureLog = field(default_factory=FailureLog)
    # The stored stocks and their alerts, by symbol.
    stocks: dict[str, int] = field(default_factory=dict)
    alerts: dict[str, int] = field(default_factory=dict)
    portfolio: int = 0
    # What the form answered when a price for the pence share was typed in pence.
    asked: str = ""
    # Each step by its time, "14:31".
    seen: dict[str, Seen] = field(default_factory=dict)

    def at(self, time: str) -> None:
        """Move the clock to ``time`` ("14:31", UTC) on the day."""
        hour, minute = time.split(":")
        self.clock.move_to(
            datetime(DAY.year, DAY.month, DAY.day, int(hour), int(minute), tzinfo=UTC)
        )

    def price(self, symbol: str, price: str, prev_close: str) -> None:
        """Have the source quote ``symbol`` at ``price``, stamped with the clock's time."""
        self.fake.set_quote(symbol, D(price), QUOTED_IN[symbol], prev_close=D(prev_close))

    async def buy(self, symbol: str, quantity: str, price: str) -> None:
        """A buy typed into the trade form and sent, as a browser with no scripts sends
        it: today, paid for in the stock's own currency, with no fees."""
        form = {
            "portfolio_id": str(self.portfolio),
            "instrument_id": str(self.stocks[symbol]),
            "side": "buy",
            "trade_date": self.data.clock.now().date().isoformat(),
            "quantity": quantity,
            "price": price,
        }
        r = await self.client.post("/trades", data=form)
        assert r.status_code == 303, text_of(r.text)

    async def alert(self, symbol: str, **typed: str) -> None:
        """An alert typed into the form of the stock's page and saved."""
        form = {"instrument_id": str(self.stocks[symbol]), "where": "stock", **typed}
        r = await self.client.post("/alerts", data=form, headers=HX)
        assert r.status_code == 200, text_of(r.text)
        with self.db() as session:
            self.alerts[symbol] = session.scalars(
                select(Alert.id).where(Alert.instrument_id == self.stocks[symbol])
            ).one()

    async def step(self, time: str) -> Seen:
        """Run the alert check as the scheduler does, and read what it left behind."""
        result = await check_and_deliver(
            self.data, self.settings, self.data.clock, failure_log=self.failure_log
        )
        page = (await self.client.get("/alerts")).text
        rows = {
            symbol: text_of(
                page.split(f'id="alert-row-{alert_id}"', 1)[1].split("</tr>", 1)[0].split(">", 1)[1]
            )
            for symbol, alert_id in self.alerts.items()
        }
        api = (await self.client.get("/api/v1/notifications")).json()
        seen = Seen(
            result=result,
            alerts=text_of(page),
            rows=rows,
            log=text_of((await self.client.get("/notifications/log")).text),
            api=api,
            bell=text_of((await self.client.get("/notifications/bell", headers=HX)).text),
            calls=len(self.hook.calls),
        )
        self.seen[time] = seen
        return seen


@pytest.fixture
async def world(
    client: AsyncClient,
    db: sessionmaker[Session],
    data: DataLayer,
    settings: Settings,
    fake_provider: FakeProvider,
    clock: time_machine.Traveller,
    monkeypatch: pytest.MonkeyPatch,
) -> World:
    """The application as it stands the evening before: the six stocks stored from a
    search, one portfolio, the webhook saved, and nothing typed yet."""
    hook = Hook()
    w = World(client, db, data, settings, fake_provider, clock, hook)
    hits = []
    for symbol, name, currency, scale, code, _mic, price, prev_close in STOCKS:
        w.fake.set_info(
            symbol,
            SymbolInfo(
                symbol=symbol,
                name=name,
                kind="share",
                currency=currency,
                unit_scale=scale,
                exchange_code=code,
                base_asset=None,
            ),
        )
        hits.append(
            SearchHit(
                symbol=symbol,
                name=name,
                kind="share",
                exchange_code=code,
                exchange_name=None,
                source="fake",
            )
        )
        w.price(symbol, price, prev_close)
    w.fake.set_search("made-up", hits)
    for base, quote, rate in (
        ("EUR", "GBP", "0.90"),
        ("USD", "GBP", "0.75"),
        ("EUR", "USD", "1.20"),
    ):
        w.fake.set_rate(base, quote, D(rate))

    found = await client.get("/search", params={"q": "made-up"})
    assert found.text.count('action="/stocks/open"') == len(STOCKS)
    for symbol, _name, _currency, scale, _code, mic, _price, _prev in STOCKS:
        r = await client.post("/stocks/open", data={"provider": "fake", "symbol": symbol})
        assert r.status_code == 303
        w.stocks[symbol] = named(r.headers["location"], r"/stocks/(\d+)")
        with db() as session:
            stored = session.get_one(Instrument, w.stocks[symbol])
            assert (stored.mic, stored.quote_unit_scale) == (mic, scale)

    r = await client.post("/portfolios", data={"name": "Broker A", "cost_method": "average"})
    assert r.status_code in (200, 303), text_of(r.text)
    w.portfolio = named(
        (await client.get("/holdings")).text, r'href="/holdings\?portfolio=(\d+)"[^>]*>Broker A'
    )

    r = await client.post(
        "/settings/notifiers", data={"name": "House", "kind": "webhook", "address": HOOK}
    )
    assert r.status_code in (200, 303), text_of(r.text)
    # Ruling 123: the saved notifiers, over a transport that records and sends nothing.
    monkeypatch.setattr(
        data,
        "notifier_for",
        saved_notifiers(
            db, settings, httpx.AsyncClient(transport=httpx.MockTransport(hook.answer))
        ),
    )
    return w


async def played(w: World) -> World:
    """The whole day, from the alerts typed the evening before to the last firing."""
    # --- 3 March, 20:00: the six alerts, typed ---
    await w.alert("ZZZU", direction="rises_to", price="400", after_fire="spend")
    await w.alert("ZZZS", direction="falls_to", price="300", after_fire="spend")
    await w.alert(
        "ZZZK", direction="rises_to", price="400", after_fire="keep", margin="2", cooldown="60"
    )
    await w.alert("ZZZD", direction="moves", percent="5", after_fire="spend")
    # Typed in pence, the form asks; typed in pounds, as every price is, it saves: 70p.
    r = await w.client.post(
        "/alerts",
        data={
            "instrument_id": str(w.stocks["ZZZP"]),
            "where": "stock",
            "direction": "falls_to",
            "price": "70",
        },
        headers=HX,
    )
    assert r.status_code == 200
    w.asked = text_of(r.text)
    await w.alert("ZZZP", direction="falls_to", price="0.70", after_fire="spend")
    await w.buy("ZZZE", "20", "50")
    await w.alert("ZZZE", direction="rises_to", follow="1", follow_pct="20", after_fire="spend")
    await w.step("evening")

    # --- 4 March ---
    w.at("13:00")
    await w.buy("ZZZE", "20", "70")
    await w.step("13:00")

    # A minute before New York opens the source already has a price past the target.
    w.at("14:29")
    w.price("ZZZU", "412", "395")
    await w.step("14:29")

    # The same price, made a minute after the open.
    w.at("14:31")
    w.price("ZZZU", "412", "395")
    await w.step("14:31")

    w.at("14:32")
    await w.step("14:32")

    w.at("14:33")
    w.price("ZZZU", "415", "395")
    await w.step("14:33")

    # A 3-for-1 that takes effect today, which the source says now and no sooner; its
    # previous close is still on the old share basis.
    w.at("14:40")
    w.fake.set_splits("ZZZS", [Split(ex_date=DAY, ratio_from=1, ratio_to=3, source="fake")])
    w.price("ZZZS", "110", "330")
    await w.step("14:40")

    w.at("14:45")
    w.price("ZZZK", "401", "398")
    w.price("ZZZD", "94.90", "100")
    await w.step("14:45")

    w.at("14:47")
    w.price("ZZZK", "395", "398")
    await w.step("14:47")

    w.at("14:49")
    w.price("ZZZK", "405", "398")
    await w.step("14:49")

    w.at("14:50")
    w.price("ZZZS", "99", "330")
    w.price("ZZZE", "61", "55")
    await w.step("14:50")

    w.at("14:51")
    w.price("ZZZK", "391.99", "398")
    await w.step("14:51")

    w.at("14:53")
    w.price("ZZZK", "402", "398")
    await w.step("14:53")

    w.at("15:00")
    r = await w.client.post(f"/alerts/{w.alerts['ZZZP']}/pause", headers=HX)
    assert r.status_code == 200
    w.price("ZZZP", "69", "74.2")
    await w.step("15:00")

    w.at("15:02")
    r = await w.client.post(f"/alerts/{w.alerts['ZZZP']}/resume", headers=HX)
    assert r.status_code == 200
    await w.step("15:02")

    w.at("15:10")
    w.price("ZZZE", "72.50", "55")
    await w.step("15:10")

    w.at("15:45")
    w.price("ZZZK", "402", "398")
    await w.step("15:45")
    return w


def said(step: Seen, *expected: str) -> None:
    """Assert that the alert firings so far are ``expected``, in order: each message
    begins with the words given, and goes on to say where its price is from."""
    assert len(step.fired) == len(expected), step.fired
    for body, words in zip(step.fired, expected, strict=True):
        assert body.startswith(words + " Price from Fake at "), body


async def test_the_golden_day_of_alerts(world: World, db: sessionmaker[Session]) -> None:
    w = await played(world)
    seen = w.seen

    # The evening before: six alerts, none of them due. London and Frankfurt had closed.
    evening = seen["evening"]
    assert len(evening.rows) == 6 and evening.api == []
    assert (evening.result.fired, evening.result.closed) == (0, 2)
    # G18: a price that looks typed in pence is asked about, and nothing is stored for it.
    assert "£70.00 a share is far above its latest price of £0.742. Did you mean £0.70?" in w.asked
    assert "Buy 70p 74.2p" in evening.rows["ZZZP"]
    assert "5% in a day" in evening.rows["ZZZD"]
    # G15: 20 bought at €50, and 20% above that.
    assert "Sell €60.00, 20% above your cost" in evening.rows["ZZZE"]
    # G16: 20 more at €70 make the cost €60 a share.
    assert "Sell €72.00, 20% above your cost" in seen["13:00"].rows["ZZZE"]

    # 14:29, a minute before the open: the price is past the target, and nothing fires.
    early = seen["14:29"]
    assert (early.result.fired, early.result.closed) == (0, 1)
    assert early.api == [] and "Fired" not in early.rows["ZZZU"]

    # 14:31, G24: the same price, now a session's. The webhook fails its first call.
    said(seen["14:31"], OPENED)
    assert seen["14:31"].result.fired == 1 and seen["14:31"].calls == 1
    assert (
        "House Failed, trying again at 14:32: DeliveryError: The webhook answered 500."
        in seen["14:31"].log
    )
    assert "Fired 4 Mar 2026, 14:31 UTC" in seen["14:31"].rows["ZZZU"]
    # 14:32, G27's first step: tried again a minute later, and it arrives.
    assert seen["14:32"].calls == 2 and w.hook.calls[0] == w.hook.calls[1]
    assert "House Delivered" in seen["14:32"].log and "Failed" not in seen["14:32"].log
    # 14:33: it fired once and is spent, whatever the price does.
    said(seen["14:33"], OPENED)
    assert seen["14:33"].result.fired == 0 and seen["14:33"].calls == 2
    assert "Fired 4 Mar 2026, 14:31 UTC" in seen["14:33"].rows["ZZZU"]
    assert "Switch back on" in seen["14:33"].rows["ZZZU"]

    # 14:40, G10: a third of the price is the split and no fall. The target is moved to
    # a third, nothing fires, and the bell says what happened.
    split = seen["14:40"]
    said(split, OPENED)
    assert "Buy US$100.00 US$110.00" in split.rows["ZZZS"] and "Fired" not in split.rows["ZZZS"]
    assert "Made-up Split Co split 3 for 1" in split.bell
    assert "ZZZS split 3 for 1 on 4 Mar 2026. 1 alert target was moved." in split.bell
    assert split.api[0]["cause"] == "split_applied" and split.api[0]["alert_id"] is None

    # 14:45, G7 and G14: fifteen minutes in, so "rose to" and not "opened at".
    said(seen["14:45"], OPENED, KEPT, MOVED)
    # G5 and G7: it waits for US$392.00, through 395 and 405, until 391.99 arms it.
    waits = "Fired 4 Mar 2026, 14:45 UTC; waits for the price to go back past US$392.00"
    for time in ("14:45", "14:47", "14:49", "14:50"):
        assert waits in seen[time].rows["ZZZK"], time
        assert seen[time].result.armed == 0, time
    assert seen["14:51"].result.armed == 1
    for time in ("14:51", "14:53", "15:10"):
        assert "waits" not in seen[time].rows["ZZZK"], time
    # 14:53: armed and past its target, and 8 minutes after it fired: the cooldown is 60.
    said(seen["14:53"], OPENED, KEPT, MOVED, SPLIT_FELL)
    assert seen["14:53"].result.fired == 0

    # 14:50: the split share at 99 is at or below its moved target. €61 is short of €72.
    said(seen["14:50"], OPENED, KEPT, MOVED, SPLIT_FELL)
    assert "Fired" not in seen["14:50"].rows["ZZZE"] and "€11.00" in seen["14:50"].rows["ZZZE"]

    # 15:00: paused, with a price past its target. 15:02: resumed, and it fires on it.
    said(seen["15:00"], OPENED, KEPT, MOVED, SPLIT_FELL)
    assert "Buy 70p Paused" in seen["15:00"].rows["ZZZP"]
    said(seen["15:02"], OPENED, KEPT, MOVED, SPLIT_FELL, PENNY_FELL)
    # 15:10: the followed cost.
    said(seen["15:10"], OPENED, KEPT, MOVED, SPLIT_FELL, PENNY_FELL, FOLLOWED)
    # 15:45: sixty minutes after 14:45, the alert that keeps alerting fires again.
    end = seen["15:45"]
    said(end, OPENED, KEPT, MOVED, SPLIT_FELL, PENNY_FELL, FOLLOWED, KEPT_AGAIN)
    assert waits.replace("14:45", "15:45") in end.rows["ZZZK"]

    # The end of the day: 7 firings and 1 split's notice in the app, the newest first.
    assert len(end.api) == 8 and len(end.fired) == 7
    assert [entry["id"] for entry in end.api] == sorted(
        (entry["id"] for entry in end.api), reverse=True
    )
    assert [entry["sent_at"] for entry in end.api] == sorted(
        (entry["sent_at"] for entry in end.api), reverse=True
    )
    # A price is a string as stored, in the major unit: 69p is "0.69".
    penny = next(entry for entry in end.api if entry["symbol"] == "ZZZP")
    assert (penny["price"], penny["target"], penny["currency"]) == ("0.69", "0.70", "GBP")
    # Every one of them reached the webhook, the first at its second try.
    with db() as session:
        sent = session.scalars(
            select(NotificationLog)
            .where(NotificationLog.channel == "House")
            .order_by(NotificationLog.id)
        ).all()
        assert [(row.delivered, row.attempts) for row in sent] == [(True, 2), *[(True, 1)] * 7]
    assert end.log.count("House Delivered") == 8 and "Failed" not in end.log
    assert [address for address, _payload in w.hook.calls] == [HOOK] * 9
    arrived = w.hook.arrived
    assert [payload["event"] for payload in arrived] == ["alert", "split", *["alert"] * 6]
    assert [payload["body"] for payload in arrived] == [
        entry["body"] for entry in reversed(end.api)
    ]
    first = arrived[0]
    assert (first["cause"], first["price"], first["target"]) == ("opened_past", "412", "400")
    assert first["stock"] == {"symbol": "ZZZU", "name": "Made-up Rise Co", "currency": "USD"}
    assert first["alert"] == {
        "id": w.alerts["ZZZU"],
        "kind": "price",
        "direction": "rises_to",
        "percent": None,
    }
    assert first["link"] == f"/stocks/{w.stocks['ZZZU']}"
    moved = next(payload for payload in arrived if payload["cause"] == "moved_in_a_day")
    assert (moved["alert"]["percent"], moved["target"], moved["price"]) == ("5", None, "94.90")
    followed = next(payload for payload in arrived if payload["stock"]["symbol"] == "ZZZE")
    assert (followed["alert"]["kind"], followed["alert"]["percent"]) == ("pct_cost", "20")
    assert (followed["target"], followed["price"]) == ("72", "72.50")
    # No part of the webhook's address is on a page or in the API.
    for step in seen.values():
        for part in HOOK_PARTS:
            assert part not in step.log and part not in step.alerts
            assert part not in json.dumps(step.api)


async def test_every_alert_kind_fired_once_and_only_when_it_should(
    world: World, db: sessionmaker[Session]
) -> None:
    w = await played(world)
    with db() as session:
        fired = session.execute(
            select(NotificationLog.alert_id, NotificationLog.sent_at, NotificationLog.cause)
            .where(NotificationLog.channel == "in_app", NotificationLog.cause.in_(FIRINGS))
            .order_by(NotificationLog.id)
        ).all()
    symbol_of = {alert_id: symbol for symbol, alert_id in w.alerts.items()}
    when: dict[str, list[str]] = {symbol: [] for symbol in w.alerts}
    causes: dict[str, set[str]] = {symbol: set() for symbol in w.alerts}
    for alert_id, sent_at, cause in fired:
        when[symbol_of[alert_id]].append(sent_at.replace(tzinfo=UTC).strftime("%d %H:%M"))
        causes[symbol_of[alert_id]].add(cause)
    assert when == {
        "ZZZU": ["04 14:31"],
        "ZZZS": ["04 14:50"],
        "ZZZK": ["04 14:45", "04 15:45"],
        "ZZZD": ["04 14:45"],
        "ZZZP": ["04 15:02"],
        "ZZZE": ["04 15:10"],
    }
    assert causes == {
        "ZZZU": {"opened_past"},
        "ZZZS": {"target_reached"},
        "ZZZK": {"target_reached"},
        "ZZZD": {"moved_in_a_day"},
        "ZZZP": {"target_reached"},
        "ZZZE": {"target_reached"},
    }
    # Each run of the check counted what it fired, and no run fired anything else.
    assert {time: step.result.fired for time, step in w.seen.items() if step.result.fired} == {
        "14:31": 1,
        "14:45": 2,
        "14:50": 1,
        "15:02": 1,
        "15:10": 1,
        "15:45": 1,
    }
    assert all(step.result.failures == 0 for step in w.seen.values())
    # What each alert is left as: spent, or switched on and waiting to be armed again.
    with db() as session:
        left = {
            symbol: session.get_one(Alert, alert_id).status for symbol, alert_id in w.alerts.items()
        }
        assert not session.get_one(Alert, w.alerts["ZZZK"]).armed
    assert left == {
        "ZZZU": "fired",
        "ZZZS": "fired",
        "ZZZK": "active",
        "ZZZD": "fired",
        "ZZZP": "fired",
        "ZZZE": "fired",
    }


async def test_an_alert_held_for_its_splits_fires_after_an_hour_and_says_so(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G28: the splits cannot be fetched from 14:40 on. Held at 15:38, 58 minutes in;
    at 15:40 the hour is up, and the alert fires on the price alone and says so."""
    w = world

    async def no_splits(symbol: str, since: date | None = None) -> list[Split]:
        raise ProviderUnavailable("down")

    monkeypatch.setattr(w.fake, "get_splits", no_splits)
    await w.alert("ZZZU", direction="rises_to", price="400", after_fire="spend")

    # Every ten minutes or sooner: a longer gap between two checks is a new wait.
    for time in ("14:40", "14:50", "15:00", "15:10", "15:20", "15:30", "15:38"):
        w.at(time)
        w.price("ZZZU", "401", "395")
        held = await w.step(time)
        assert (held.result.fired, held.result.failures) == (0, 1), time
        assert held.api == [] and "Fired" not in held.rows["ZZZU"], time

    w.at("15:40")
    w.price("ZZZU", "401", "395")
    fired = await w.step("15:40")
    assert (fired.result.fired, fired.result.failures) == (1, 0)
    (body,) = fired.fired
    assert body == (
        "ZZZU rose to US$401.00, at or above your target of US$400.00. "
        "Price from Fake at 4 Mar 2026, 15:40 UTC. "
        "Its splits could not be checked first, so a split may be behind this."
    )
    assert "Fired 4 Mar 2026, 15:40 UTC" in fired.rows["ZZZU"]


async def test_a_webhook_that_never_answers_well_is_tried_six_times_and_given_up(
    world: World, db: sessionmaker[Session]
) -> None:
    """G27: a firing at 14:40 is sent again 1, 5, 30, 120 and 360 minutes after each
    failure, and given up at 23:16, 8 hours 36 minutes after the first try."""
    w = world
    w.hook.failing = 99
    await w.alert("ZZZU", direction="rises_to", price="400", after_fire="spend")

    w.at("14:40")
    w.price("ZZZU", "412", "395")
    first = await w.step("14:40")
    assert first.result.fired == 1 and first.calls == 1
    tries = 1
    failed = "House Failed, trying again at {due}: DeliveryError: The webhook answered 500."
    for early, due in (
        ("14:40", "14:41"),
        ("14:45", "14:46"),
        ("15:15", "15:16"),
        ("17:15", "17:16"),
        ("23:15", "23:16"),
    ):
        # A minute before it is due nothing is sent, and the log says when it will be.
        w.at(early)
        waiting = await w.step(early)
        assert waiting.calls == tries, early
        assert failed.format(due=due) in waiting.log, early
        w.at(due)
        tries += 1
        assert (await w.step(due)).calls == tries, due
    given_up = w.seen["23:16"]
    assert (
        "House Not delivered after 6 tries: DeliveryError: The webhook answered 500."
        in given_up.log
    )
    assert "trying again" not in given_up.log
    # Nothing more is sent, and the alert fired once all the same.
    w.at("23:59")
    last = await w.step("23:59")
    assert last.calls == 6 and len(last.fired) == 1
    with db() as session:
        (row,) = session.scalars(select(NotificationLog).where(NotificationLog.channel == "House"))
        assert (row.delivered, row.attempts, row.next_attempt_at) == (False, 6, None)
    for part in HOOK_PARTS:
        assert part not in last.log and part not in json.dumps(last.api)
