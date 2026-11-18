"""The opt-in proof on real tickers: ``pytest -m live tests/live/test_identity_proof.py``.

For every entry of ``PROOF`` it asks Yahoo what the symbol is, searches for it, and
fetches a quote, two weeks of daily bars and (for shares and ETFs) its splits and
dividends, through the data layer as the application builds it, so the real rate
limiter paces the run: about five requests a ticker, a quarter of an hour in all.

It asserts shape and public facts only (the exchange, the kind, the currency, the unit),
never a value, and stores nothing outside a temporary directory.
"""

import io
import os
from collections.abc import AsyncIterator
from datetime import timedelta
from decimal import Decimal

import pytest
import pytest_asyncio

from live.proof_tickers import FURTHER_SPELLINGS, PROOF, UNPROVEN, ProofTicker
from stocker import cli
from stocker.clock import SystemClock
from stocker.config import Settings
from stocker.datalayer import DataLayer, build_data_layer
from stocker.db.session import make_engine, make_session_factory, run_migrations
from stocker.domain.minor_units import is_currency
from stocker.providers.market.yfinance_provider import YFinanceProvider
from stocker.providers.router import InstrumentRef
from stocker.services.instruments import parse_canonical, resolve_identity

YAHOO = "yfinance"
# Longer than any run of days on which a market is shut.
OLDEST = timedelta(days=10)
# Yahoo's clock and ours need not agree to the second.
AHEAD = timedelta(minutes=5)
HISTORY = timedelta(days=14)
MOST_DECIMAL_PLACES = 10
# Yahoo's search finds some indices under their own symbol and nothing at all for others.
SEARCH_MAY_MISS = ("index",)

one_loop = pytest.mark.asyncio(loop_scope="module")


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def data(tmp_path_factory: pytest.TempPathFactory) -> AsyncIterator[DataLayer]:
    """The data layer on real providers, with one rate limiter for the whole run."""
    settings = Settings(
        data_dir=tmp_path_factory.mktemp("proof") / "data",
        provider="yfinance",
        scheduler_enabled=False,
    )
    engine = make_engine(settings)
    run_migrations(engine)
    layer = build_data_layer(settings, SystemClock(), make_session_factory(engine))
    try:
        yield layer
    finally:
        await layer.aclose()
        engine.dispose()


def _decimal_places(number: Decimal) -> int:
    exponent = number.as_tuple().exponent
    assert isinstance(exponent, int)
    return -exponent


@pytest.mark.live
@one_loop
@pytest.mark.parametrize("ticker", PROOF, ids=[t.canonical for t in PROOF])
async def test_identity_and_data_for(ticker: ProofTicker, data: DataLayer) -> None:
    info = await data.router.describe(ticker.yahoo)
    identity = resolve_identity(info, YAHOO, data.exchanges)
    assert identity.canonical_id == ticker.canonical, info.exchange_code
    assert (info.kind, info.currency, info.unit_scale) == (
        ticker.kind,
        ticker.currency,
        ticker.unit_scale,
    )

    if ticker.kind not in SEARCH_MAY_MISS:
        hits = await data.router.search(ticker.yahoo)
        # The symbol is exactly what search returns.
        assert any(hit.symbol == ticker.yahoo for hit in hits), len(hits)

    now = data.clock.now()
    ref = InstrumentRef(-1, ticker.kind, identity.mic, {YAHOO: ticker.yahoo})
    batch = await data.quotes.get([ref], max_age=timedelta(0))
    # Never the batch itself: a failure's text is the provider's, the quote is real data.
    assert set(batch.quotes) == {-1}, sorted(type(e).__name__ for e in batch.failures.values())
    quote = batch.quotes[-1]
    assert quote.price.is_finite() and quote.price > 0
    assert quote.currency == ticker.currency
    assert _decimal_places(quote.price) <= MOST_DECIMAL_PLACES
    assert -AHEAD <= now - quote.as_of <= OLDEST

    series = await data.router.history(ref, "1d", now - HISTORY, now)
    assert len(series.bars) >= 1
    assert series.currency == ticker.currency

    if ticker.kind in ("share", "etf"):
        # Either may be empty. Neither may raise.
        await data.router.splits(ref)
        await data.router.dividends(ref)


@pytest.mark.live
@one_loop
async def test_every_code_yahoo_returned_is_known(data: DataLayer) -> None:
    """One request for every ``quote_batch_size`` symbols, read before anything is made
    of it: each currency code is one Stocker knows, and the exchange codes are exactly
    those the table has for the exchanges proved."""
    provider = data.router.provider(YAHOO)
    assert isinstance(provider, YFinanceProvider)
    by_canonical = {t.canonical: t.yahoo for t in PROOF} | dict(FURTHER_SPELLINGS)
    symbols = list(by_canonical.values())
    size = data.settings.quote_batch_size
    rows: dict[str, object] = {}
    for start in range(0, len(symbols), size):
        rows.update(await provider._batch_rows(symbols[start : start + size]))
    assert set(symbols) <= set(rows)

    currencies = {symbol: rows[symbol].get("currency") for symbol in symbols}  # type: ignore[attr-defined]
    unknown = {s: c for s, c in currencies.items() if not (isinstance(c, str) and is_currency(c))}
    assert not unknown

    seen: set[str] = set()
    expected: set[str] = set()
    for canonical, symbol in by_canonical.items():
        exchange = data.exchanges.get(parse_canonical(canonical)[0])
        if exchange is not None:
            seen.add(rows[symbol].get("exchange"))  # type: ignore[attr-defined]
    for exchange in data.exchanges.all():
        if exchange.mic not in UNPROVEN:
            expected.update(exchange.symbols[YAHOO].exchange_codes)
    assert seen == expected


@pytest.mark.live
@one_loop
async def test_a_further_spelling_resolves_to_the_same_exchange(data: DataLayer) -> None:
    for canonical, symbol in FURTHER_SPELLINGS:
        info = await data.router.describe(symbol)
        assert resolve_identity(info, YAHOO, data.exchanges).canonical_id == canonical


@pytest.mark.live
def test_cli_quotes_one_stock_on_every_exchange(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One command for all of them, so that one rate limiter paces it: two requests for
    the prices and one for each name."""
    for name in list(os.environ):
        if name.startswith("STOCKER_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("STOCKER_DATA_DIR", str(tmp_path_factory.mktemp("cli") / "data"))
    first: dict[str, str] = {}
    for ticker in PROOF:
        if ticker.kind in ("share", "etf"):
            first.setdefault(parse_canonical(ticker.canonical)[0], ticker.canonical)
    # What the command prints is real data: it is taken in here and never shown.
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    monkeypatch.setattr("sys.stderr", err)
    with pytest.raises(SystemExit) as exit_:
        cli.main(["quote", *first.values()])
    assert exit_.value.code in (0, None), len(err.getvalue().splitlines())
    assert len(out.getvalue().splitlines()) >= len(first)
