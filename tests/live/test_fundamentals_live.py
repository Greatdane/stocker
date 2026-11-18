"""An opt-in check of market value and price to earnings against the real Yahoo
service: ``pytest -m live -k fundamentals``.

It asserts only the shape of an answer and how two figures of one answer stand to
each other, never a value, and stores nothing. It sends three requests: one for each
of two symbols, as the provider reads them, and one to read beside them the price and
the number of shares the source states.

The second test sends one request more. It settles whether the source converts the
earnings of a company that reports in another currency than its shares trade in,
by setting the price to earnings of such a listing beside that of the same company's
listing in the reporting currency.

What the first settles is the unit of a market value. For a share quoted in pence the
source could state it in pounds or in pence, and the two are a hundred times apart.
The price times the number of shares says which, to the order of magnitude.
"""

from decimal import Decimal

import pytest

from stocker.clock import SystemClock
from stocker.config import Settings
from stocker.domain.minor_units import MINOR_UNITS
from stocker.providers.market.yahoo_numbers import positive_decimal
from stocker.providers.market.yfinance_provider import YFinanceProvider

# One share quoted in a major unit and one quoted in pence.
MAJOR_SYMBOL = "AAPL"
PENCE_SYMBOL = "VOD.L"
# How far a market value may stand from price times shares and still be in that unit.
# The source counts the shares of every class and its price may be minutes newer, so
# the two differ a little; a wrong unit differs a hundredfold.
CLOSE_ENOUGH = Decimal(3)


@pytest.mark.live
async def test_real_fundamentals_are_in_the_major_unit_also_for_a_share_quoted_in_pence() -> None:
    clock = SystemClock()
    provider = YFinanceProvider(clock, batch_size=Settings().quote_batch_size)
    before = clock.now()
    answers = {
        symbol: await provider.get_fundamentals(symbol) for symbol in (MAJOR_SYMBOL, PENCE_SYMBOL)
    }
    rows = await provider._batch_rows([MAJOR_SYMBOL, PENCE_SYMBOL])

    for symbol, major in ((MAJOR_SYMBOL, "USD"), (PENCE_SYMBOL, "GBP")):
        figures = answers[symbol]
        assert figures.source == "yfinance"
        assert before <= figures.as_of <= clock.now()
        assert isinstance(figures.market_cap, Decimal) and figures.market_cap > 0
        assert figures.market_cap_currency == major
        # A company with a loss has no price to earnings: None is a good answer.
        assert figures.trailing_pe is None or (
            isinstance(figures.trailing_pe, Decimal) and figures.trailing_pe > 0
        )

        row = rows[symbol]
        quoted = row["currency"]
        scale = MINOR_UNITS[quoted][1] if quoted in MINOR_UNITS else 1
        price = positive_decimal(row.get("regularMarketPrice"))
        shares = positive_decimal(row.get("sharesOutstanding"))
        assert price is not None and shares is not None
        in_major = price / scale * shares
        # Only how the two stand to each other is shown if this fails, never a figure.
        ratio = figures.market_cap / in_major
        assert 1 / CLOSE_ENOUGH < ratio < CLOSE_ENOUGH, f"{symbol}: off by about {ratio:.3g}"

    assert rows[MAJOR_SYMBOL]["currency"] == "USD"
    assert rows[PENCE_SYMBOL]["currency"] == "GBp"


# (a listing that trades in another currency than its company reports in, the same
# company's listing in the reporting currency, how far apart their price to earnings
# may stand). Unconverted earnings would put the first pair some 160 times apart (yen
# for a dollar) and the second about a quarter (dollars for a pound), so the second is
# held closer. The two markets of a pair trade at different hours: a few per cent.
CROSS_LISTED = (
    ("TM", "7203.T", Decimal("1.5")),
    ("BP.L", "BP", Decimal("1.12")),
)


@pytest.mark.live
async def test_real_price_to_earnings_is_the_same_whatever_currency_the_company_reports_in() -> (
    None
):
    provider = YFinanceProvider(SystemClock(), batch_size=Settings().quote_batch_size)
    symbols = [symbol for there, home, _ in CROSS_LISTED for symbol in (there, home)]
    rows = await provider._batch_rows(symbols)

    for there, home, within in CROSS_LISTED:
        # The row says which currency the company reports in, and it is not the one
        # this listing trades in.
        reports_in = rows[there].get("financialCurrency")
        assert isinstance(reports_in, str) and reports_in == rows[home]["currency"]
        assert rows[there]["currency"] not in (reports_in, None)
        ratios = [positive_decimal(rows[symbol].get("trailingPE")) for symbol in (there, home)]
        if None in ratios:
            pytest.skip(f"{there} has no price to earnings just now: a year with a loss")
        assert ratios[0] is not None and ratios[1] is not None
        apart = ratios[0] / ratios[1]
        # Only how the two stand to each other is shown if this fails, never a figure.
        assert 1 / within < apart < within, f"{there} against {home}: {apart:.3g} times"
