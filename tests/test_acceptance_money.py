"""The money maths from end to end, as a person at the command line sees it.

Every figure here is typed in and read back through ``stocker`` commands, on the fake
provider's made-up stocks and with the clock held still: a holding in three
currencies, a change of the way cost is worked out, and an alert on the day of a split.
"""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import time_machine
from sqlalchemy import select
from sqlalchemy.orm import Session

from cli_runner import CliRunner
from stocker.config import Settings
from stocker.datalayer import DataLayer
from stocker.db.models import Alert, CorporateAction, DividendEntry, Instrument, Transaction
from stocker.db.session import ensure_local_user, make_engine, make_session_factory

# A Wednesday, at noon in UTC. The commands build their own clock, so the time is held
# still for the whole process.
NOW = datetime(2026, 3, 11, 12, 0, tzinfo=UTC)
TODAY = NOW.date()
# Within the thirty days the made-up exchange rates reach back, and long after DEMO.A's
# one made-up split of 2 June 2025.
TRADE_DAY = TODAY - timedelta(days=10)
# Ten of DEMO.A at 80 euros, paid for in pounds: 700 in all.
BUY = [
    *("trade", "add", "Broker A", "FAKE:DEMO.A", "buy", TRADE_DAY.isoformat(), "10", "80"),
    *("--paid-currency", "GBP", "--paid-total", "700"),
]
AS_TRADED = "Buy 10 at €80.00"


@pytest.fixture
def fixed_clock() -> Iterator[datetime]:
    with time_machine.travel(NOW, tick=False):
        yield NOW


@contextmanager
def database(tmp_path: Path) -> Iterator[Session]:
    """The database the commands write to, to look into or to put something in."""
    engine = make_engine(Settings(data_dir=tmp_path / "data"))
    try:
        with make_session_factory(engine).begin() as session:
            yield session
    finally:
        engine.dispose()


def ok(run: CliRunner, *argv: str) -> str:
    """What a command that has to work printed."""
    code, out, err = run(list(argv))
    assert (code, err) == (0, ""), (argv, err)
    return out


def money(line: str) -> list[Decimal]:
    """Every amount of money printed in ``line``, in order, with its sign."""
    return [
        Decimal(sign + digits.replace(",", ""))
        for sign, digits in re.findall(r"(-?)(?:US\$|£|€)([0-9,]+\.[0-9]{2})(?![0-9])", line)
    ]


def totals(out: str, heading: str) -> dict[str, str]:
    """The lines under the heading of the totals, by what each starts with."""
    lines = out.splitlines()
    (at,) = [index for index, line in enumerate(lines) if line.startswith(heading)]
    found = {}
    for line in lines[at + 1 :]:
        if not line.startswith("  "):
            break
        label, _, rest = line.strip().partition(": ")
        found[label] = rest
    return found


def trade_rows(tmp_path: Path) -> list[tuple[str, date, str, str, str | None]]:
    with database(tmp_path) as session:
        return [
            (
                row.side,
                row.trade_date,
                str(row.quantity),
                str(row.price),
                None if row.paid_total is None else str(row.paid_total),
            )
            for row in session.scalars(select(Transaction).order_by(Transaction.id))
        ]


def alert_targets(tmp_path: Path) -> list[tuple[str, str]]:
    """Each alert's target as it stands, and as it was typed."""
    with database(tmp_path) as session:
        return [
            (str(alert.threshold), str(alert.original_threshold))
            for alert in session.scalars(select(Alert).order_by(Alert.id))
        ]


def dollar_rates(data: DataLayer) -> None:
    """One euro bought 1.10 dollars on the day of the trade, and buys 1.25 now."""
    assert data.fake is not None
    data.fake.set_rate("EUR", "USD", Decimal("1.25"))
    data.fake.set_historical_rate("EUR", "USD", TRADE_DAY, Decimal("1.10"))


def test_a_three_currency_holding_from_the_command_line(
    run: CliRunner, fixed_clock: datetime
) -> None:
    run.on_build.append(dollar_rates)
    ok(run, "portfolio", "add", "Broker A")
    added = ok(run, *BUY)
    # 700 pounds for 800 euros of shares: the rate the trade itself had.
    assert AS_TRADED in added and "paid £700.00" in added
    assert "your real rate: 1 EUR = 0.875 GBP" in added

    # In dollars, a third currency: the cost is 800 euros at the rate of the trade's
    # day, so it is an estimate. 880.00, against 1,250.00 now.
    out = ok(run, "holdings", "--in", "USD")
    assert "Held: 10" in out and "Cost: €800.00, €80.00 each" in out
    assert "Value: US$1,250.00, at 1 EUR = 1.25 USD" in out
    in_dollars = totals(out, "All portfolios, in USD")
    assert in_dollars["Value"] == "US$1,250.00"
    assert in_dollars["Cost"] == "US$880.00 (estimated)"
    gain = in_dollars["Since you bought"]
    # The mark is on the cost and on the gain, the figure the estimated cost went into.
    # 250.00 from the share price and 120.00 from exchange rates.
    assert money(gain) == [Decimal("370.00"), Decimal("250.00"), Decimal("120.00")]
    assert "(estimated)" in gain and "not final" not in gain
    assert "from the share price: US$250.00" in gain and "from exchange rates: US$120.00" in gain
    assert "left out" not in out

    # In pounds, the currency paid: the cost is what was paid, and nothing is estimated.
    out = ok(run, "holdings", "--in", "GBP")
    assert "Value: £850.00, at 1 EUR = 0.85 GBP" in out
    in_pounds = totals(out, "All portfolios, in GBP")
    assert (in_pounds["Value"], in_pounds["Cost"]) == ("£850.00", "£700.00")
    gain = in_pounds["Since you bought"]
    assert money(gain) == [Decimal("150.00"), Decimal("170.00"), Decimal("-20.00")]
    assert "from the share price: £170.00" in gain and "from exchange rates: -£20.00" in gain
    assert "estimated" not in out and "not final" not in out and "left out" not in out

    # In euros, the currency the share is priced in: nothing comes from exchange rates.
    out = ok(run, "holdings", "--in", "EUR")
    in_euros = totals(out, "All portfolios, in EUR")
    assert (in_euros["Value"], in_euros["Cost"]) == ("€1,000.00", "€800.00")
    assert money(in_euros["Since you bought"]) == [Decimal("200.00")]
    assert "from exchange rates" not in out and "estimated" not in out and "left out" not in out

    # In each currency the two parts are the total, as printed.
    for shown in (in_dollars, in_pounds):
        total, from_price, from_rates = money(shown["Since you bought"])
        assert from_price + from_rates == total


def test_changing_the_method_changes_the_sold_figure_and_no_trade(
    run: CliRunner, fixed_clock: datetime, tmp_path: Path
) -> None:
    # The trades of golden cases A5 and B6, typed in: ten at 10 and ten at 20, then
    # five sold at 30 and ten at 40 with fees of 10. All of it before DEMO.A's split of
    # 2 June 2025, which doubles every count and changes no amount of money.
    ok(run, "portfolio", "add", "Broker A")
    for side, day, quantity, price, *more in (
        ("buy", "2024-01-10", "10", "10"),
        ("buy", "2024-02-10", "10", "20"),
        ("sell", "2024-03-10", "5", "30"),
        ("sell", "2024-04-10", "10", "40", "--fees", "10"),
    ):
        ok(run, "trade", "add", "Broker A", "FAKE:DEMO.A", side, day, quantity, price, *more)
    before = trade_rows(tmp_path)
    assert len(before) == 4

    def shown() -> tuple[str, dict[str, str]]:
        out = ok(run, "holdings", "Broker A", "--in", "EUR")
        return out, totals(out, "Broker A, in EUR")

    # First in, first out: the five and five of the ten sold came from the shares at
    # 10, and the other five from those at 20. 540 received, less 200.
    out, first_in = shown()
    assert money(first_in["From shares you sold"]) == [Decimal("340.00")]
    # Five are left, bought at 20: ten, at 10 each, after the split.
    assert "Held: 10" in out
    assert "Cost: €100.00, €10.00 each, worked out by: First in, first out" in out

    said = ok(run, "portfolio", "method", "Broker A", "average")
    assert "Average cost" in said
    assert "changes the gains already shown for shares you sold" in said

    # Average cost: each sell took its share of everything held. 540 less 225.
    out, average = shown()
    assert money(average["From shares you sold"]) == [Decimal("315.00")]
    assert "Held: 10" in out
    assert "Cost: €75.00, €7.50 each, worked out by: Average cost" in out
    # Sold or still held, the two ways share out the same 300 of cost.
    assert money(first_in["Cost"]) == [Decimal("100.00")]
    assert money(average["Cost"]) == [Decimal("75.00")]

    # Nothing in the database changed but the method: every trade is as it was typed.
    assert trade_rows(tmp_path) == before
    listed = ok(run, "trade", "list", "Broker A")
    assert "Buy 10 at €10.00" in listed and "Sell 10 at €40.00" in listed
    # And back again, the figure is back.
    ok(run, "portfolio", "method", "Broker A", "fifo")
    assert money(shown()[1]["From shares you sold"]) == [Decimal("340.00")]


def test_a_split_day_alert_from_the_command_line(
    run: CliRunner, fixed_clock: datetime, tmp_path: Path
) -> None:
    ok(run, "portfolio", "add", "Broker A")
    ok(run, *BUY)
    # An alert typed yesterday: tell me when DEMO.A falls to 60.
    with database(tmp_path) as session:
        ensure_local_user(session)
        (stored,) = session.scalars(select(Instrument))
        session.add(
            Alert(
                user_id=1,
                instrument_id=stored.id,
                direction="falls_to",
                threshold=Decimal("60"),
                original_threshold=Decimal("60"),
                created_at=NOW - timedelta(days=1),
            )
        )
    before = trade_rows(tmp_path)

    # Today the share splits 2 for 1, and no provider has said so yet.
    said = ok(run, "split", "add", "FAKE:DEMO.A", TODAY.isoformat(), "2-for-1")
    assert "2 for 1" in said and "Alert targets changed: 1." in said

    # The target follows the split, and the target as typed is kept.
    assert alert_targets(tmp_path) == [("30", "60")]
    # So does the holding: twice the shares, for the same money.
    out = ok(run, "holdings", "--in", "EUR")
    assert "Held: 20" in out and "Cost: €800.00, €40.00 each" in out
    assert totals(out, "All portfolios, in EUR")["Cost"] == "€800.00"
    # The trade is as it was traded, with what it is now beside it.
    assert trade_rows(tmp_path) == before == [("buy", TRADE_DAY, "10", "80", "700")]
    listed = ok(run, "trade", "list")
    assert AS_TRADED in listed and "paid £700.00" in listed
    assert listed.index(AS_TRADED) < listed.index("now 20 at €40.00 each, after splits")

    # The daily sync finds nothing that moves either: the one split the provider has
    # for DEMO.A is older than the alert and the trade.
    synced = ok(run, "sync")
    assert "New splits: 0" in synced and "Alert targets changed: 0" in synced
    assert alert_targets(tmp_path) == [("30", "60")]
    assert trade_rows(tmp_path) == before
    assert "Held: 20" in ok(run, "holdings", "--in", "EUR")
    with database(tmp_path) as session:
        splits = [
            (row.ex_date, row.ratio_from, row.ratio_to, row.source)
            for row in session.scalars(
                select(CorporateAction)
                .where(CorporateAction.type == "split")
                .order_by(CorporateAction.ex_date)
            )
        ]
    assert splits == [(date(2025, 6, 2), 1, 2, "fake"), (TODAY, 1, 2, "manual")]

    # Ignored, the split is out of the target and out of the holding alike.
    ok(run, "split", "ignore", "FAKE:DEMO.A", TODAY.isoformat())
    assert alert_targets(tmp_path) == [("60", "60")]
    assert "Held: 10" in ok(run, "holdings", "--in", "EUR")


def test_everything_this_step_delivers_can_be_done_from_the_command_line(
    run: CliRunner, fixed_clock: datetime, tmp_path: Path
) -> None:
    # Two portfolios that work out cost in the two ways, with the same trades in each.
    ok(run, "portfolio", "add", "Broker A")
    ok(run, "portfolio", "add", "Broker B", "--method", "average")
    for name in ("Broker A", "Broker B"):
        for side, day, quantity, price in (
            ("buy", "2025-07-01", "10", "40"),
            ("received", "2025-07-15", "10", "60"),
            ("sell", "2025-08-01", "5", "70"),
        ):
            ok(run, "trade", "add", name, "FAKE:DEMO.A", side, day, quantity, price)
    listed = ok(run, "portfolio")
    assert "Broker A  First in, first out  trades: 3" in listed
    assert "Broker B  Average cost  trades: 3" in listed
    assert "Received 10 at €60.00" in ok(run, "trade", "list", "Broker B")

    # Five sold at 70: they cost 40 each first in, first out, and 50 each on average.
    out = ok(run, "holdings", "--in", "EUR")
    assert money(totals(out, "All portfolios, in EUR")["From shares you sold"]) == [
        Decimal("250.00")
    ]
    by_first_in = totals(ok(run, "holdings", "Broker A", "--in", "EUR"), "Broker A, in EUR")
    on_average = totals(ok(run, "holdings", "Broker B", "--in", "EUR"), "Broker B, in EUR")
    assert money(by_first_in["From shares you sold"]) == [Decimal("150.00")]
    assert money(on_average["From shares you sold"]) == [Decimal("100.00")]
    # Fifteen are held in each, worth 1,500.00 at 100 now.
    assert money(by_first_in["Since you bought"]) == [Decimal("700.00")]
    assert money(on_average["Since you bought"]) == [Decimal("750.00")]

    # No source has a rate from euros to pounds for days so long ago, and none has one
    # to dollars at all: the figures that need one are left out and named, never shown
    # as zero. (The three-currency holding above is where every rate is to be had.)
    out = ok(run, "holdings", "--in", "GBP")
    assert "All portfolios" not in out and "£" not in out
    assert "FAKE:DEMO.A in Broker A is left out of both totals." in out
    assert "No source had a rate from EUR to GBP for 1 Jul 2025 when asked." in out
    out = ok(run, "holdings", "--in", "USD")
    assert "FAKE:DEMO.A in Broker B is left out of both totals." in out
    assert "No source had a current rate from EUR to USD when asked." in out

    # DEMO.A paid 0.50 a share on 15 September 2025, on the fifteen held in each.
    listed = ok(run, "dividend", "list", "Broker A")
    assert "15 at €0.50 each" in listed and "received €7.50" in listed and "estimated" in listed
    with database(tmp_path) as session:
        entry_id = session.scalars(
            select(DividendEntry.id).order_by(DividendEntry.portfolio_id, DividendEntry.id)
        ).first()
    assert entry_id is not None
    confirmed = ok(
        run, "dividend", "confirm", str(entry_id), "6.38", "--tax", "1.12", "--paid", "2025-09-29"
    )
    assert "received €6.38" in confirmed and "tax withheld €1.12" in confirmed
    assert "confirmed" in confirmed and "estimated" not in confirmed
    out = ok(run, "holdings", "--in", "EUR")
    # 6.38 confirmed in one portfolio, and the estimate of 7.50 in the other.
    received = totals(out, "All portfolios, in EUR")["Dividends received"]
    assert money(received) == [Decimal("13.88")]
    assert "estimates you have not confirmed: 1" in received
    ok(run, "settings", "count-dividends", "on")
    out = ok(run, "holdings", "--in", "EUR")
    assert "from dividends: €13.88" in totals(out, "All portfolios, in EUR")["Since you bought"]

    # Two watchlists, and a stock on both.
    ok(run, "watchlist", "add", "Tech")
    ok(run, "watchlist", "add", "Income")
    ok(run, "watchlist", "put", "Tech", "FAKE:DEMO.A")
    ok(run, "watchlist", "put", "Income", "FAKE:DEMO.A")
    ok(run, "watchlist", "put", "Income", "FAKE:DEMO.B")
    listed = ok(run, "watchlist")
    assert "Tech  instruments: 1" in listed and "Income  instruments: 2" in listed
    shown = ok(run, "watchlist", "show", "Income")
    assert "FAKE:DEMO.A" in shown and "€100.00" in shown
    assert "FAKE:DEMO.B" in shown and "£2.50" in shown

    # And each exchange's state: London at noon on a Wednesday.
    code, out, _log = run(["exchanges"])
    assert code == 0
    (london,) = [line for line in out.splitlines() if line.startswith("XLON  ")]
    assert london.endswith("open until 11 Mar 2026, 16:30 GMT")
