"""The golden dashboard: three golden holdings in two portfolios, as a user would store them.

The trades are the golden cases B1, B5 and B4 of ``tests/golden/test_money_golden.py``,
written out again here as they would be typed. Every symbol, name, price and rate is
made up.

    Broker A (first in, first out)
        XETR:ZZZE, EUR   B1: 20 at 50 on 2024-01-10, paid 860.00 pounds
                         now 60, previous close 59.40, one euro buys 0.90 pounds
        XTKS:ZZZJ, JPY   B5: 100 at 2000 on 2024-03-01, fees 500 yen, paid 1,105.00 pounds
                         now 2500, previous close 2510, one yen buys 0.0052 pounds
    Broker B (average cost)
        XNYS:ZZZU, USD   B4: 10 at 100 on 2024-02-01, fees 5 pounds, paid 805.00 pounds
                         now 120, previous close 118, one dollar buys 0.75 pounds
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import money_data
from sqlalchemy.orm import Session

from stocker.providers.fake import FakeProvider

BROKER_A, BROKER_B = "Broker A", "Broker B"


@dataclass(frozen=True)
class GoldenIds:
    # The portfolios.
    a: int
    b: int
    # The instruments.
    zzze: int
    zzzj: int
    zzzu: int


def store_golden_dashboard(
    session: Session, fake: FakeProvider, *, provider: str, usd: bool = False
) -> GoldenIds:
    """Store the two portfolios and their trades, and make ``fake`` quote what they need.

    ``provider`` is the id the fake is known to the application by. The current rates
    to pounds are always set. ``usd`` also sets the current rates to dollars and the
    rates of the trade dates, for the same three shown in dollars.
    """
    a = money_data.portfolio(session, BROKER_A, "fifo")
    b = money_data.portfolio(session, BROKER_B, "average")
    zzze = money_data.instrument(
        session, currency="EUR", ticker="ZZZE", mic="XETR", provider=provider
    )
    zzze.name = "Made-up Euro Co"
    zzzj = money_data.instrument(
        session, currency="JPY", ticker="ZZZJ", mic="XTKS", provider=provider
    )
    zzzj.name = "Made-up Yen Co"
    zzzu = money_data.instrument(
        session, currency="USD", ticker="ZZZU", mic="XNYS", provider=provider
    )
    zzzu.name = "Made-up Dollar Co"
    session.flush()

    money_data.trade(
        session,
        a,
        zzze,
        "buy",
        date(2024, 1, 10),
        20,
        50,
        paid_currency="GBP",
        paid_total=Decimal("860.00"),
    )
    money_data.trade(
        session,
        a,
        zzzj,
        "buy",
        date(2024, 3, 1),
        100,
        2000,
        fees=Decimal("500"),
        paid_currency="GBP",
        paid_total=Decimal("1105.00"),
    )
    money_data.trade(
        session,
        b,
        zzzu,
        "buy",
        date(2024, 2, 1),
        10,
        100,
        fees=Decimal("5"),
        fee_currency="GBP",
        paid_currency="GBP",
        paid_total=Decimal("805.00"),
    )

    fake.set_quote("ZZZE", Decimal("60"), "EUR", prev_close=Decimal("59.40"))
    fake.set_quote("ZZZJ", Decimal("2500"), "JPY", prev_close=Decimal("2510"))
    fake.set_quote("ZZZU", Decimal("120"), "USD", prev_close=Decimal("118"))
    fake.set_rate("EUR", "GBP", Decimal("0.90"))
    fake.set_rate("JPY", "GBP", Decimal("0.0052"))
    fake.set_rate("USD", "GBP", Decimal("0.75"))
    if usd:
        fake.set_rate("EUR", "USD", Decimal("1.25"))
        fake.set_rate("JPY", "USD", Decimal("0.0065"))
        fake.set_historical_rate("EUR", "USD", date(2024, 1, 10), Decimal("1.10"))
        fake.set_historical_rate("JPY", "USD", date(2024, 3, 1), Decimal("0.0070"))
    return GoldenIds(a=a.id, b=b.id, zzze=zzze.id, zzzj=zzzj.id, zzzu=zzzu.id)
