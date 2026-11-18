"""The commands that show market data: quote, fx, history, splits, dividends and search.

Each ``run_<command>`` takes the data layer, the parsed arguments and where to print,
and returns the exit code. What was found goes to ``out``, one line an item; what went
wrong goes to standard error as one sentence, which names what was asked for and says
why by the class of the failure. A provider's own words are never repeated: they may
hold a key.

What these commands store: ``quote`` writes the quote of each stored instrument to the
quote cache, as a page would, and ``fx`` goes through the exchange-rate service, which
stores the live rate it fetched and a past day's rate once that day is final. History,
splits, dividends and search go straight to the router and store nothing.
"""

import argparse
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, timedelta
from decimal import Decimal
from typing import TextIO

from stocker.datalayer import DataLayer
from stocker.db.models import Instrument
from stocker.domain.errors import (
    AuthError,
    CapabilityNotSupported,
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.types import Quote
from stocker.i18n import (
    _,
    format_credit,
    format_date,
    format_money,
    format_number,
    format_when,
)
from stocker.providers.registry import UnknownProvider
from stocker.providers.router import InstrumentRef
from stocker.services.fx import IDENTITY
from stocker.services.instruments import ref_for_canonical, resolve_identity

OK = 0
FAILED = 1
USAGE = 2

# The zone a time is shown in when the instrument has no exchange to take one from.
_NO_EXCHANGE_ZONE = "UTC"
_COLUMNS = "  "


def fail(sentence: str) -> None:
    """Say what went wrong, where it does not mix with what was found."""
    print(sentence, file=sys.stderr)


def problem(subject: str, error: Exception) -> str:
    """Why ``subject`` could not be had, by the class of ``error`` and never in its words."""
    if isinstance(error, SymbolNotSupported):
        return _(
            "{subject}: no provider in use knows it. Check how it is written, "
            "or look for it with `stocker search`."
        ).format(subject=subject)
    if isinstance(error, RateLimited):
        # A refusal by the provider, or one it is still being rested after.
        return _(
            "{subject}: the provider refused the request for now and is being rested. "
            "Try again later."
        ).format(subject=subject)
    if isinstance(error, AuthError):
        return _(
            "{subject}: the key was refused. Save it again with `stocker providers key`."
        ).format(subject=subject)
    if isinstance(error, CapabilityNotSupported):
        return _("{subject}: no provider in use can do this.").format(subject=subject)
    return _("{subject}: no provider could answer. Check the connection, then try again.").format(
        subject=subject
    )


def source_name(data: DataLayer, provider_id: str) -> str:
    """The name to show for a source: the provider's, or its id if it is no longer there."""
    try:
        return data.router.display_name(provider_id)
    except UnknownProvider:
        return provider_id


def print_credits(data: DataLayer, sources: Iterable[str], out: TextIO) -> None:
    """The credit each of ``sources`` asks for beside its figures, once each.

    ``sources`` are the providers whose figures were just printed, and no others: a
    source that supplied nothing shown is not credited.
    """
    for source in dict.fromkeys(sources):
        try:
            credit = data.registry.get(source).credit
        except UnknownProvider:
            continue
        if credit is not None:
            print(format_credit(credit.text, credit.url), file=out)


@dataclass(frozen=True)
class _Target:
    """One instrument named on the command line."""

    canonical: str
    ref: InstrumentRef
    # The stored name; None for an instrument that is not stored.
    name: str | None
    # The zone its times are shown in.
    zone: str


def _targets(data: DataLayer, texts: list[str]) -> tuple[list[_Target], bool]:
    """Each of ``texts`` that can be looked up, and whether any could not.

    Instruments that are not stored get the ids -1, -2, …: each is an instrument of
    its own to the router, and none is ever remembered or written.
    """
    targets: list[_Target] = []
    failed = False
    with data.session_factory() as session:
        for text in texts:
            try:
                ref = ref_for_canonical(
                    session, text, data.registry, data.exchanges, unsaved_id=-1 - len(targets)
                )
            except LookupError as error:
                # Its message is written for the user.
                fail(str(error))
                failed = True
                continue
            stored = session.get(Instrument, ref.instrument_id) if ref.instrument_id > 0 else None
            exchange = None if ref.mic is None else data.exchanges.get(ref.mic)
            targets.append(
                _Target(
                    canonical=text,
                    ref=ref,
                    name=None if stored is None else stored.name,
                    zone=_NO_EXCHANGE_ZONE if exchange is None else exchange.timezone,
                )
            )
    return targets, failed


async def _name_from(data: DataLayer, ref: InstrumentRef, provider_id: str) -> str | None:
    """What ``provider_id`` calls the instrument, or None if it cannot be asked."""
    symbol = ref.symbols.get(provider_id)
    if symbol is None:
        return None
    try:
        return (await data.router.describe(symbol, provider_id)).name
    except ProviderError:
        return None


# --- quote -------------------------------------------------------------------------------


async def run_quote(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    targets, failed = _targets(data, args.instruments)
    if not targets:
        return FAILED
    batch = await data.quotes.get([target.ref for target in targets])
    shown: list[str] = []
    for target in targets:
        quote = batch.quotes.get(target.ref.instrument_id)
        if quote is None:
            error = batch.failures.get(target.ref.instrument_id) or ProviderUnavailable()
            fail(problem(target.canonical, error))
            failed = True
            continue
        name = target.name or await _name_from(data, target.ref, quote.source)
        print(quote_line(data, target.canonical, target.zone, quote, name), file=out)
        shown.append(quote.source)
    print_credits(data, shown, out)
    return FAILED if failed else OK


def quote_line(data: DataLayer, canonical: str, zone: str, quote: Quote, name: str | None) -> str:
    """One instrument's price as received, when it was so and who said so.

    ``zone`` is the zone its times are shown in. An instrument with no ``name`` is
    shown without one.
    """
    locale = data.settings.locale
    parts = {
        "id": canonical,
        "price": format_money(quote.price, quote.currency, locale),
        "time": format_when(quote.as_of, locale, zone),
        "source": source_name(data, quote.source),
    }
    if name is None:
        line = _("{id}  {price}  at {time}, from {source}").format(**parts)
    else:
        line = _("{id}  {name}  {price}  at {time}, from {source}").format(name=name, **parts)
    if quote.extended_price is None or quote.extended_as_of is None:
        return line
    extended = {
        "price": format_money(quote.extended_price, quote.currency, locale),
        "time": format_when(quote.extended_as_of, locale, zone),
    }
    if quote.extended_session == "pre":
        return line + _COLUMNS + _("(before the open: {price} at {time})").format(**extended)
    return line + _COLUMNS + _("(after the close: {price} at {time})").format(**extended)


# --- fx ----------------------------------------------------------------------------------


async def run_fx(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    locale = data.settings.locale
    base, quote = args.base.upper(), args.quote.upper()
    try:
        if args.on is None:
            rate = await data.fx.live(base, quote)
        else:
            try:
                rate = await data.fx.historical(base, quote, args.on)
            except ValueError:
                # The only one the service raises: the day has not begun anywhere yet.
                fail(
                    _("{date} is in the future: it has no exchange rate yet.").format(
                        date=format_date(args.on, locale)
                    )
                )
                return FAILED
    except SymbolNotSupported:
        fail(
            _(
                "There is no rate from {base} to {quote} to be had. Check that both are "
                "currency codes, like GBP and JPY."
            ).format(base=base, quote=quote)
        )
        return FAILED
    except ProviderError as error:
        pair = _("the rate from {base} to {quote}").format(base=base, quote=quote)
        fail(problem(pair, error))
        return FAILED

    parts = {"base": base, "quote": quote, "rate": format_number(rate.rate, locale)}
    if rate.source == IDENTITY:
        # A currency in itself: nobody was asked, so there is no source to name.
        print(_("1 {base} = {rate} {quote}").format(**parts), file=out)
        return OK
    parts["date"] = format_date(rate.rate_date, locale)
    parts["source"] = source_name(data, rate.source)
    if rate.live:
        line = _("1 {base} = {rate} {quote}, rate of {date} from {source}")
    elif args.on is not None and not data.fx.is_final(args.on):
        # The day asked for is too recent for its rates to be settled.
        line = _("1 {base} = {rate} {quote}, rate of {date} from {source} (not live, provisional)")
    else:
        line = _("1 {base} = {rate} {quote}, rate of {date} from {source} (not live)")
    print(line.format(**parts), file=out)
    print_credits(data, [rate.source], out)
    return OK


# --- history, splits, dividends ----------------------------------------------------------


def _one_target(data: DataLayer, text: str) -> _Target | None:
    targets, _failed = _targets(data, [text])
    return targets[0] if targets else None


async def run_history(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    locale = data.settings.locale
    target = _one_target(data, args.instrument)
    if target is None:
        return FAILED
    now = data.clock.now()
    try:
        series = await data.router.history(
            target.ref, args.interval, now - timedelta(days=args.days), now
        )
    except ProviderError as error:
        fail(problem(target.canonical, error))
        return FAILED
    if not series.bars:
        print(
            _("{id}: no prices for the last {days} days.").format(
                id=target.canonical, days=format_number(Decimal(args.days), locale, 0)
            ),
            file=out,
        )
        return OK

    rows = []
    for bar in series.bars:
        if series.interval == "1d":
            # A daily bar is stamped with its own calendar date, at midnight UTC.
            when = format_date(bar.ts.astimezone(UTC).date(), locale)
        else:
            when = format_when(bar.ts, locale, target.zone)
        volume = "-" if bar.volume is None else format_number(Decimal(bar.volume), locale, 0)
        prices = [
            format_number(price, locale) for price in (bar.open, bar.high, bar.low, bar.close)
        ]
        rows.append([when, *prices, volume])
    # Numbers are set flush right, so their columns line up.
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        when, open_, high, low, close, volume = (
            cell.ljust(width) if i == 0 else cell.rjust(width)
            for i, (cell, width) in enumerate(zip(row, widths, strict=True))
        )
        print(
            _("{when}  {open}  {high}  {low}  {close}  {volume}").format(
                when=when, open=open_, high=high, low=low, close=close, volume=volume
            ),
            file=out,
        )
    print(
        _("Adjusted through {date}, from {source}").format(
            date=format_date(series.adjusted_through, locale),
            source=source_name(data, series.source),
        ),
        file=out,
    )
    print_credits(data, [series.source], out)
    return OK


async def run_splits(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    locale = data.settings.locale
    target = _one_target(data, args.instrument)
    if target is None:
        return FAILED
    try:
        splits = await data.router.splits(target.ref)
    except ProviderError as error:
        fail(problem(target.canonical, error))
        return FAILED
    if not splits:
        print(_("{id} has no splits on record.").format(id=target.canonical), file=out)
        return OK
    for split in splits:
        print(
            _("{date}  {ratio_to} for {ratio_from}  from {source}").format(
                date=format_date(split.ex_date, locale),
                ratio_to=format_number(Decimal(split.ratio_to), locale, 0),
                ratio_from=format_number(Decimal(split.ratio_from), locale, 0),
                source=source_name(data, split.source),
            ),
            file=out,
        )
    print_credits(data, [split.source for split in splits], out)
    return OK


async def run_dividends(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    locale = data.settings.locale
    target = _one_target(data, args.instrument)
    if target is None:
        return FAILED
    try:
        dividends = await data.router.dividends(target.ref)
    except ProviderError as error:
        fail(problem(target.canonical, error))
        return FAILED
    if not dividends:
        print(_("{id} has no dividends on record.").format(id=target.canonical), file=out)
        return OK
    for dividend in dividends:
        print(
            _("{date}  {amount} per share  from {source}").format(
                date=format_date(dividend.ex_date, locale),
                amount=format_money(dividend.amount, dividend.currency, locale),
                source=source_name(data, dividend.source),
            ),
            file=out,
        )
    print_credits(data, [dividend.source for dividend in dividends], out)
    return OK


# --- search ------------------------------------------------------------------------------


async def run_search(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    try:
        hits = await data.router.search(args.query, args.limit)
    except ProviderError as error:
        fail(problem(_("the search for {query}").format(query=args.query), error))
        return FAILED
    if not hits:
        # Never "there is no such thing": a provider sometimes finds nothing where
        # there is something, and finds it the next time it is asked.
        print(
            _(
                "Nothing found for {query} this time. That is not certain: try again, "
                "or try another spelling."
            ).format(query=args.query),
            file=out,
        )
        return OK
    for hit in hits:
        try:
            info = await data.router.describe(hit.symbol, hit.source)
        except ProviderError:
            # Not placed, but still a way to ask for it: the provider's own symbol.
            canonical, name, mic = f"{hit.source.upper()}:{hit.symbol}", hit.name, None
        else:
            identity = resolve_identity(info, hit.source, data.exchanges)
            canonical, name, mic = identity.canonical_id, info.name, identity.mic
        exchange = None if mic is None else data.exchanges.get(mic)
        place = hit.exchange_name or (None if exchange is None else exchange.name)
        if place is None:
            line = _("{canonical}  {symbol}  {name}").format(
                canonical=canonical, symbol=hit.symbol, name=name
            )
        else:
            line = _("{canonical}  {symbol}  {name}  {exchange}").format(
                canonical=canonical, symbol=hit.symbol, name=name, exchange=place
            )
        print(line, file=out)
    return OK
