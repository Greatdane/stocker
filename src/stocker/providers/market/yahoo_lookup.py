"""A description is read from that same call, asked about one symbol, and its
second way is ``Ticker.info``. A search is yfinance's own public ``Search``.
What a search finds is text Yahoo wrote: it is passed on as plain strings,
for whatever shows it to escape.

Market value and trailing price to earnings (``get_fundamentals``) are read where a
description is: one row of the batched call, and ``Ticker.info`` when that call is
broken. Yahoo's own dividend yield is not taken: its unit has not been stable.

The unit of a market value was checked against the live service on 19 November 2026,
by setting it beside the price times the number of shares Yahoo states in the same
row. For a share quoted in a major unit the two agree. For one quoted in a minor
unit, the market value is in the major unit: a hundredth of that product for pence
(GBp), South African cents (ZAc) and Israeli agorot (ILA), a thousandth for Kuwaiti
fils (KWF). So it is taken as stated and never divided. ``Ticker.info`` gave the same
two figures as the batched row for one share quoted in pence. Not known: whether
that holds for every listing. So each market value is also set beside the price times
the number of shares of its own row, when the row has both, and left out when it is
more than ``MARKET_VALUE_WITHIN`` times away.

The price to earnings was checked the same day for companies that report in another
currency than the listing trades in (the row then names it as ``financialCurrency``).
Yahoo converts the earnings: the ratio of a listing in New York of a company that
reports in yen, and of a listing in London of one that reports in dollars, each stood
within a few per cent of the ratio of the same company's listing in its reporting
currency. Unconverted they would have been some 160 times and a quarter apart. So the
ratio is taken as Yahoo states it whatever ``financialCurrency`` says.
"""

import asyncio
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from stocker.domain.errors import ProviderUnavailable, RateLimited, SymbolNotSupported
from stocker.domain.minor_units import MINOR_UNITS, to_major
from stocker.domain.types import Fundamentals, InstrumentKind, SearchHit, SymbolInfo
from stocker.providers.market.yahoo_numbers import currency_code, positive_decimal, stated_amount
from stocker.providers.market.yahoo_session import (
    _CURRENCY_LENGTH,
    _FX_MARK,
    _FX_UNNAMED_BASE,
    YahooSession,
    _BatchCallChanged,
    _classify,
    _forget_fetched_answers,
    _row_for,
    _text,
    _unavailable,
    _warn_of_fallback_once,
    logger,
)

# Yahoo's ``quoteType`` -> our kind. A type that is not listed is not supported.
KINDS: dict[str, InstrumentKind] = {
    "EQUITY": "share",
    "ETF": "etf",
    "MUTUALFUND": "fund",
    "CRYPTOCURRENCY": "crypto",
    "INDEX": "index",
    "CURRENCY": "fx",
}


# The minor units for which a real listing was seen to state its market value in the
# major unit (the module's first lines say when and how). For a share quoted in any
# other minor unit no market value is given: it might be a hundred times out.
MARKET_VALUE_IN_MAJOR_UNIT: frozenset[str] = frozenset({"GBp", "ZAc", "ILA", "KWF"})
# A market value is believed only if it is within this many times of the price times
# the number of shares, either way, when Yahoo states both beside it. A wrong unit is
# a hundred or a thousand times out; a company with several classes of share, of which
# Yahoo counts one, is two or three.
MARKET_VALUE_WITHIN = 10


def _fetch_info(symbol: str) -> Mapping[str, Any]:
    """Read Yahoo's description of ``symbol`` the slow way: two requests or more. Blocking."""
    import yfinance

    info: Mapping[str, Any] = yfinance.Ticker(symbol).info
    return info


class _NoSearchAnswer(Exception):
    """Yahoo answered a search with something that is not an answer to it."""


_NOT_KEPT: Any = object()


def _fetch_search(query: str, limit: int) -> object:
    """Read what Yahoo finds for ``query``, and nothing else it would send along. Blocking.

    Raises ``_NoSearchAnswer`` if what Yahoo sent is not an answer to a search.
    yfinance does not raise for that itself (it has an argument that reads as if it
    would, which it ignores): of an error page it keeps an empty body, of an error in
    JSON it keeps the error, and it reports that nothing was found. So the body it
    kept is looked at here: an answer has ``quotes``, a list, also when nothing was
    found. This reads only the one object just made and changes no setting of
    yfinance, so searches on other threads do not touch each other. If a later
    yfinance keeps no body, the two cannot be told apart and what it reports stands.
    """
    import yfinance

    _forget_fetched_answers()
    found = yfinance.Search(
        query,
        max_results=limit,
        news_count=0,
        lists_count=0,
        include_cb=False,
        recommended=0,
        enable_fuzzy_query=False,
    )
    body = getattr(found, "response", _NOT_KEPT)
    if body is not _NOT_KEPT and not (
        isinstance(body, Mapping) and isinstance(body.get("quotes"), list)
    ):
        raise _NoSearchAnswer("the answer has no list of results")
    return found.quotes


def _fx_base(symbol: str) -> str | None:
    """The currency a Yahoo currency-pair symbol prices, or None if it is not written as one."""
    if not symbol.endswith(_FX_MARK):
        return None
    pair = symbol.removesuffix(_FX_MARK)
    if len(pair) == _CURRENCY_LENGTH:
        return _FX_UNNAMED_BASE
    if len(pair) != 2 * _CURRENCY_LENGTH:
        return None
    return currency_code(pair[:_CURRENCY_LENGTH])


# What stands between the two sides of a crypto pair in its symbol: ZZZ-USD.
_CRYPTO_MARK = "-"


def _base_asset(kind: InstrumentKind, symbol: str, info: Mapping[str, Any]) -> str | None:
    if kind == "crypto":
        # Yahoo's own word for it when it gives one; else the symbol up to its last dash,
        # in capitals, which is how Yahoo writes it whatever it was asked in.
        named = _text(info.get("fromCurrency"))
        return named or symbol.rpartition(_CRYPTO_MARK)[0].upper() or None
    if kind == "fx":
        return _fx_base(symbol)
    return None


def _kind_and_quoted_currency(symbol: str, info: Mapping[str, Any]) -> tuple[InstrumentKind, str]:
    """The kind of thing ``symbol`` is and the unit Yahoo quotes it in, minor or major.

    Raises ``SymbolNotSupported`` if Yahoo does not say, or names a kind or a currency
    Stocker does not handle. That is also how a symbol Yahoo does not know looks in
    ``Ticker.info``.
    """
    quote_type = info.get("quoteType")
    kind = KINDS.get(quote_type) if isinstance(quote_type, str) else None
    quoted_currency = currency_code(info.get("currency"))
    if kind is None or quoted_currency is None:
        raise SymbolNotSupported(symbol)
    return kind, quoted_currency


def _described(symbol: str, info: Mapping[str, Any], source: str) -> SymbolInfo:
    """What Yahoo's ``info`` says ``symbol`` is. The batched call and ``Ticker.info``
    name these fields alike."""
    kind, quoted_currency = _kind_and_quoted_currency(symbol, info)
    currency, _one, scale = to_major(quoted_currency, Decimal(1))
    return SymbolInfo(
        symbol=symbol,
        # The long name is the company's; the short one is cut off and often in capitals.
        name=_text(info.get("longName")) or _text(info.get("shortName")) or symbol,
        kind=kind,
        currency=currency,
        unit_scale=scale,
        exchange_code=_text(info.get("exchange")),
        base_asset=_base_asset(kind, symbol, info),
        source=source,
    )


def _fundamentals(
    symbol: str, info: Mapping[str, Any], source: str, answered: datetime
) -> Fundamentals:
    """The market value and price to earnings in Yahoo's ``info`` for ``symbol``. The
    batched call and ``Ticker.info`` name these fields alike.

    A figure that is missing, not a finite number, or not above zero is None. The
    market value is taken as stated, in the major unit of the currency the symbol is
    quoted in; it is None too for a symbol quoted in a minor unit that is not in
    ``MARKET_VALUE_IN_MAJOR_UNIT``, and for one that ``_near_price_times_shares``
    turns down. Raises ``SymbolNotSupported`` for a symbol that
    ``describe`` would refuse.
    """
    _kind, quoted_currency = _kind_and_quoted_currency(symbol, info)
    market_cap = stated_amount(info.get("marketCap"))
    if quoted_currency in MINOR_UNITS and quoted_currency not in MARKET_VALUE_IN_MAJOR_UNIT:
        market_cap = None
    currency, _one, scale = to_major(quoted_currency, Decimal(1))
    if market_cap is not None and not _near_price_times_shares(symbol, market_cap, info, scale):
        market_cap = None
    return Fundamentals(
        market_cap=market_cap,
        market_cap_currency=None if market_cap is None else currency,
        trailing_pe=stated_amount(info.get("trailingPE")),
        as_of=answered,
        source=source,
    )


def _near_price_times_shares(
    symbol: str, market_cap: Decimal, info: Mapping[str, Any], scale: int
) -> bool:
    """Whether ``market_cap`` can be in the major unit, going by the price and the
    number of shares in the same ``info``. True when either is missing: there is then
    nothing to check it against.

    ``scale`` is how many of the units the price is quoted in make one major unit. A
    market value that fails is logged by how far out it is, and by nothing Yahoo sent.
    """
    price = positive_decimal(info.get("regularMarketPrice"))
    shares = positive_decimal(info.get("sharesOutstanding"))
    if price is None or shares is None:
        return True
    ratio = market_cap * scale / (price * shares)
    if Decimal(1) / MARKET_VALUE_WITHIN <= ratio <= MARKET_VALUE_WITHIN:
        return True
    logger.warning(
        "Yahoo's market value for %s is %s times its price times its number of shares, "
        "so it may be in another unit: it is left out.",
        symbol,
        format(ratio, ".4g"),
    )
    return False


def _search_hit(found: object, source: str) -> SearchHit | None:
    """One thing a search found, or None if it is of no kind Stocker handles."""
    if not isinstance(found, Mapping):
        return None
    symbol = _text(found.get("symbol"))
    quote_type = found.get("quoteType")
    kind = KINDS.get(quote_type) if isinstance(quote_type, str) else None
    if symbol is None or kind is None:
        return None
    return SearchHit(
        # Exactly as Yahoo wrote it: it is the symbol to ask Yahoo about afterwards.
        symbol=symbol,
        name=_text(found.get("longname")) or _text(found.get("shortname")) or symbol,
        kind=kind,
        exchange_code=_text(found.get("exchange")),
        exchange_name=_text(found.get("exchDisp")),
        source=source,
    )


class YahooLookup(YahooSession):
    """The half of ``YFinanceProvider`` that says what a symbol is and finds symbols.
    That is the only class this is for."""

    async def describe(self, symbol: str) -> SymbolInfo:
        """What ``symbol`` is, for one request to Yahoo.

        Raises ``SymbolNotSupported`` if Yahoo does not know it, or says it is of a
        kind or in a currency Stocker does not handle.
        """
        try:
            by_symbol = await self._batch_rows([symbol])
        except _BatchCallChanged as changed:
            _warn_of_fallback_once(changed)
            return _described(symbol, await self._slow_info(symbol), self.id)
        found = _row_for(by_symbol, symbol)
        if found is None:
            raise SymbolNotSupported(symbol)
        return _described(symbol, found, self.id)

    async def get_fundamentals(self, symbol: str) -> Fundamentals:
        """The market value and trailing price to earnings of ``symbol``, for one
        request to Yahoo: one row of the batched call, as ``describe`` reads it.

        Either figure is None when Yahoo has none, and an answer with both None is
        still an answer. ``as_of`` is when Yahoo answered. Raises ``SymbolNotSupported``
        if Yahoo does not know the symbol, or ``describe`` would refuse it.
        """
        try:
            by_symbol = await self._batch_rows([symbol])
        except _BatchCallChanged as changed:
            _warn_of_fallback_once(changed)
            info = await self._slow_info(symbol)
            return _fundamentals(symbol, info, self.id, self._clock.now())
        found = _row_for(by_symbol, symbol)
        if found is None:
            raise SymbolNotSupported(symbol)
        return _fundamentals(symbol, found, self.id, self._clock.now())

    async def _slow_info(self, symbol: str) -> Mapping[str, Any]:
        """The same description by ``Ticker.info``: the way round the batched call."""
        await self._wait_my_turn()
        try:
            return await asyncio.to_thread(_fetch_info, symbol)
        except Exception as error:
            raise _classify(symbol, error) from error

    async def search(self, query: str, limit: int = 10) -> list[SearchHit]:
        """Up to ``limit`` things Yahoo finds for ``query`` that Stocker handles, in
        Yahoo's order, for one request. A blank query finds nothing and asks nothing.

        Empty only when Yahoo answered and found nothing. Raises ``RateLimited`` if it
        refuses and ``ProviderUnavailable`` if it cannot be reached or sends something
        that is not an answer, so that another source can be asked.
        """
        from yfinance.exceptions import YFRateLimitError

        wanted = query.strip()
        if not wanted or limit < 1:
            return []
        await self._wait_my_turn()
        try:
            found = await asyncio.to_thread(_fetch_search, wanted, limit)
        except YFRateLimitError as error:
            raise RateLimited(self.id) from error
        except Exception as error:
            # Never "no such symbol", whatever was raised: no symbol was asked about.
            raise _unavailable("a search", error) from error
        if not isinstance(found, list):
            raise ProviderUnavailable("a search: the answer is not a list of results")
        hits = (_search_hit(item, self.id) for item in found)
        return [hit for hit in hits if hit is not None][:limit]
