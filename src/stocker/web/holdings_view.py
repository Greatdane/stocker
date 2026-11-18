"""What the Holdings page shows: what the holdings come to, a row for each, a holding's
gain in the currency it was paid in, and how what is held is spread over markets or
currencies.

No figure is worked out here. Each is ``HoldingsService.summary``'s, and what is here
rounds it and writes it through ``web/figures.py`` and arranges it. The totals are
decided as ``cli_portfolio._total_lines`` decides them: they are of the holdings whose
gain is whole, so that the printed value less the printed cost is the printed gain. A
holding a figure is missing for keeps its row with what is known of it, is named with
every reason, and is never shown as zero.

A row's price is the quote and the rate its value was worked out from, so the price
beside a value is the one that value came from. The weights and the allocation are of
the holdings that are in the total, and each set is rounded together to add up to
100% as printed.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from stocker.datalayer import DataLayer
from stocker.db.models import DividendEntry, Instrument
from stocker.domain.exact import divide, maths
from stocker.domain.exchanges import ExchangeTable
from stocker.domain.gains import Amount, Gain
from stocker.i18n import _
from stocker.providers.registry import Credit
from stocker.services.dividends import LeftOut
from stocker.services.holdings import Holding, Summary, day_change_of
from stocker.services.instruments import display_symbol
from stocker.services.portfolios import list_portfolios, method_name
from stocker.web import figures
from stocker.web.figures import Change, GainView, Marks, Money, SoldView
from stocker.web.pages import stock_url
from stocker.web.prices import NoPrice, PriceView, price_view

By = Literal["market", "currency"]

# As many groups as the allocation shows: with more, the smallest are shown together.
MAX_GROUPS = 6
# The circle the allocation is drawn on is this far round.
_ROUND = Decimal(100)
# How much of it is left bare after each group, so that two do not run together.
_GAP = Decimal("0.5")
# Where a group starts and ends on it is held to this.
_PLACE = Decimal("0.001")


@dataclass(frozen=True)
class Names:
    """What the database calls what a summary only numbers."""

    # Every portfolio's name by its id, in the order portfolios are shown.
    portfolios: Mapping[int, str]
    # Every instrument a holding of the summary is of, and every one a dividend entry
    # it leaves out is of.
    instruments: Mapping[int, Instrument]
    # The instrument of each dividend entry the dividends received leave out, by the
    # entry's id.
    left_out_entries: Mapping[int, int] = field(default_factory=dict)


@dataclass(frozen=True)
class HoldingRow:
    """One instrument in one portfolio, as its row says it."""

    portfolio_id: int
    instrument_id: int
    portfolio: str
    name: str
    ticker: str
    url: str
    # Whether it goes among what is held. False for what is all sold: "No longer held".
    held: bool
    # How many are held: "0" when all are sold. None when that cannot be known.
    quantity: str | None
    # What is held cost. In the display currency, as the gain has it, when there is a
    # gain, so that the value less the cost is the gain as printed; otherwise in the
    # stock's own currency. None when nothing is held, and when it cannot be worked out.
    cost: Money | None
    cost_marks: Marks
    # Under the cost: "€1,000.00, €50.00 each, First in, first out". The cost in the
    # stock's own currency is in it only when ``cost`` is in another. None when
    # nothing is held.
    cost_line: str | None
    # The same with the cost of one share in full, for whoever asks for every digit.
    cost_line_in_full: str | None
    # What one share cost, as its market quotes prices: cut for reading, and in full.
    each: tuple[str, str] | None
    # None when nothing is held.
    price: PriceView | NoPrice | None
    # From ``Holding.value``, so it is there without a gain.
    value: Money | None
    # What today's price move did to it. None unless it is in the total.
    today: Change | None
    gain: GainView | None
    # The gain in the currency paid. None unless the column is on and it applies.
    paid_gain: GainView | None
    # What stands in its place: "Paid in more than one currency."
    paid_gain_note: str | None
    # Its share of what the holdings in the total are worth: "39.6%".
    weight: str | None
    sold: SoldView | None
    # Which totals it is not in, and every reason why. None when it is in all of them.
    problem: str | None


@dataclass(frozen=True)
class Totals:
    """What a set of holdings comes to. The dashboard shows the same."""

    # None when no holding has a gain: then no figure of what is held is shown.
    worth: Money | None
    cost: Money | None
    cost_marks: Marks
    today: Change | None
    # One sentence for each holding that is in ``worth`` and not in ``today``.
    today_left_out: tuple[str, ...]
    gain: GainView | None
    # None when nothing was sold, and when the line is hidden in the settings.
    sold: SoldView | None
    # Every dividend received that could be counted. None when there is none.
    dividends: Money | None
    dividends_marks: Marks
    # Whether all of them are part of the gain lines that are shown above.
    dividends_counted: bool
    # How much of them is, when only some of them are: the rest belongs to a line that
    # is not shown, or to a holding that is left out. None when all are, or none.
    dividends_part_counted: Money | None
    # How many of the entries counted are estimates the user has not confirmed.
    unconfirmed: int
    # One sentence per holding a figure is left out for, then the dividend entries
    # left out.
    left_out: tuple[str, ...]
    # What the sources of the prices these figures are built from ask to have shown.
    credits: tuple[Credit, ...] = ()


@dataclass(frozen=True)
class Segment:
    """One group of the allocation: a line of its list, and a stroke of its picture."""

    name: str
    value: Money
    # "39.6%".
    share: str
    # The stroke on a circle that is 100 round: how much is drawn and how much is not
    # ("39.134 60.866"), and where it starts ("-32.927": that far round from the top).
    dash: str
    offset: str
    # Which step of the ink colour it is drawn in: 0 for the largest.
    tone: int


def load_names(session: Session, summary: Summary) -> Names:
    """The names ``summary`` is shown with. Reads the database on the calling thread."""
    entries: dict[int, int] = {}
    left_out = [entry_id for entry_id, _why in summary.dividends.left_out]
    if left_out:
        found = session.execute(
            select(DividendEntry.id, DividendEntry.instrument_id).where(
                DividendEntry.id.in_(left_out)
            )
        )
        entries = {entry_id: instrument_id for entry_id, instrument_id in found}
    wanted = {holding.instrument_id for holding in summary.holdings} | set(entries.values())
    instruments: dict[int, Instrument] = {}
    if wanted:
        instruments = {
            instrument.id: instrument
            for instrument in session.scalars(select(Instrument).where(Instrument.id.in_(wanted)))
        }
    return Names(
        portfolios={row.id: row.name for row in list_portfolios(session)},
        instruments=instruments,
        left_out_entries=entries,
    )


def price_views_of(
    summary: Summary, names: Names, *, data: DataLayer, locale: str
) -> dict[int, PriceView | NoPrice]:
    """The price of everything held, by instrument: the one each holding was valued at.

    Built from the quote and the rate the summary carries, so nobody is asked again and
    the shares held times the price is the value beside it.
    """
    return {
        holding.instrument_id: price_view(
            holding.quote,
            names.instruments[holding.instrument_id],
            summary.display,
            holding.live_rate,
            data=data,
            locale=locale,
        )
        for holding in summary.holdings
        if holding.quantity > 0
    }


# --- the totals ----------------------------------------------------------------------------


def totals(
    summary: Summary,
    names: Names,
    *,
    show_sold: bool,
    credit_of: Callable[[str], Credit | None],
    locale: str,
) -> Totals:
    """What the holdings of ``summary`` come to, as ``cli_portfolio._total_lines`` has it.

    The value, the cost, today's change and the gain are of the holdings with a gain,
    and are not there at all when none has one. What was made on shares sold and the
    dividends received do not depend on a price, and are there whenever there are any.

    ``credit_of`` gives the credit a source asks for beside its prices
    (``QuoteService.price_credit``): the totals carry the credit of every source a
    price of these holdings came from. It has to be given, so that no page can show
    these figures without it.

    The dividends received are said to be counted in the gains above only as far as
    they are in a gain line that is shown: those of a hidden sold line, of a gain that
    is not there, and of a holding that is left out are in none.
    """
    display = summary.display
    with_gain = [holding for holding in summary.holdings if holding.gain is not None]
    gain: GainView | None = None
    if with_gain:
        gain = figures.gain_view(
            summary.gain,
            in_parts=any(holding.quote_currency != display for holding in with_gain),
            dividends=_counted(summary, summary.parts.dividends),
            locale=locale,
        )
    day = summary.day_change

    sold: SoldView | None = None
    with maths():
        of_sold = _counted(summary, summary.realised_with_dividends - summary.realised.gain)
    anything_sold = of_sold is not None or any(
        holding.realised is not None for holding in summary.holdings
    )
    if show_sold and anything_sold:
        sold = figures.sold_view(summary.realised, of_sold, locale=locale)

    received = summary.dividends
    with maths():
        in_lines = Decimal(0)
        if gain is not None and summary.parts.counted:
            in_lines += summary.parts.dividends
        if sold is not None and of_sold is not None:
            in_lines += of_sold.value
    all_counted = not received.amount.is_zero() and in_lines == received.amount
    return Totals(
        worth=None if gain is None else gain.value,
        cost=None if gain is None else gain.cost,
        cost_marks=_unmarked() if gain is None else gain.cost_marks,
        today=None if day is None else figures.day_view(day, locale=locale),
        today_left_out=tuple(
            _not_in_today(holding, names) for holding in summary.day_change_left_out
        ),
        gain=gain,
        sold=sold,
        dividends=(
            None
            if received.amount.is_zero()
            else figures.money(received.amount, display, locale=locale)
        ),
        dividends_marks=figures.marks(
            estimated=received.estimated, provisional=received.provisional
        ),
        dividends_counted=all_counted,
        dividends_part_counted=(
            None
            if all_counted or in_lines.is_zero() or received.amount.is_zero()
            else figures.money(in_lines, display, locale=locale)
        ),
        unconfirmed=received.unconfirmed,
        left_out=(
            *(_left_out(holding, names, locale) for holding in summary.left_out),
            *_dividends_left_out(summary, names),
        ),
        credits=_credits(summary, credit_of),
    )


def _unmarked() -> Marks:
    return figures.marks(estimated=False, provisional=False)


def _counted(summary: Summary, dividends: Decimal) -> Amount | None:
    """``dividends`` as a part of a total gain. None when none are counted in it."""
    if not summary.parts.counted or dividends.is_zero():
        return None
    return Amount(
        dividends,
        summary.display,
        estimated=summary.dividends.estimated,
        provisional=summary.dividends.provisional,
    )


def _where(holding: Holding, names: Names) -> dict[str, str]:
    """What a sentence about ``holding`` calls it and the portfolio it is in."""
    instrument = names.instruments.get(holding.instrument_id)
    return {
        "instrument": "" if instrument is None else instrument.name,
        "portfolio": names.portfolios.get(holding.portfolio_id, ""),
    }


def _not_in_today(holding: Holding, names: Names) -> str:
    """Why a holding that is in the total is not in today's change."""
    return _(
        "{instrument} in {portfolio} is not in today's change: its price came with no "
        "previous close."
    ).format(**_where(holding, names))


def _left_out(holding: Holding, names: Names, locale: str) -> str:
    """Which totals ``holding`` is not in and why, and that today's change is one of them.

    Today's change is of the holdings with a gain. One that is held and has none is in
    neither, which ``figures.left_out`` does not say of today's.
    """
    where = _where(holding, names)
    sentence = figures.left_out(holding, where["instrument"], where["portfolio"], locale=locale)
    if holding.quantity > 0 and holding.gain is None:
        return _("{sentence} It is not in today's change either.").format(sentence=sentence)
    return sentence


def _dividends_left_out(summary: Summary, names: Names) -> tuple[str, ...]:
    """Which dividend entries the dividends received do not cover, a sentence for each reason.

    The sentences are the stock page's, which names each entry by its day. Here an
    entry is named by its stock, on whose page it is.
    """
    by_reason: dict[LeftOut, list[str]] = {}
    for entry_id, why in summary.dividends.left_out:
        instrument = names.instruments.get(names.left_out_entries.get(entry_id, 0))
        if instrument is None:
            continue
        of = by_reason.setdefault(why, [])
        if instrument.name not in of:
            of.append(instrument.name)
    sentences: dict[LeftOut, str] = {
        "suspect": _(
            "Dividend entries left out of the dividends received, because their amount "
            "needs checking: {which}."
        ),
        "no_rate": _(
            "Dividend entries left out of the dividends received, because no source had "
            "an exchange rate into {currency} for their day when asked: {which}."
        ),
        "rate_later": _(
            "Dividend entries left out of the dividends received, because an exchange "
            "rate into {currency} could not be asked for just now: {which}. Try again later."
        ),
    }
    return tuple(
        sentence.format(which=", ".join(by_reason[reason]), currency=summary.display)
        for reason, sentence in sentences.items()
        if reason in by_reason
    )


def _credits(summary: Summary, credit_of: Callable[[str], Credit | None]) -> tuple[Credit, ...]:
    """The credit of each source a price of the holdings came from, each once."""
    sources = sorted({holding.quote.source for holding in summary.holdings if holding.quote})
    credits: list[Credit] = []
    for source in sources:
        credit = credit_of(source)
        if credit is not None and credit not in credits:
            credits.append(credit)
    return tuple(credits)


# --- each holding's row --------------------------------------------------------------------


def rows(
    summary: Summary,
    names: Names,
    prices: Mapping[int, PriceView | NoPrice],
    paid: Mapping[tuple[int, int], Gain | str],
    *,
    show_sold: bool = True,
    locale: str,
) -> list[HoldingRow]:
    """A row for every holding: what is held first, as the summary orders it, then what
    is all sold.

    ``prices`` is ``price_views_of``'s, and ``paid`` is ``paid_gains``'s: empty when the
    column is off. Without ``show_sold`` no row says what was made on shares sold.
    """
    in_total = [
        holding
        for holding in summary.holdings
        if holding.gain is not None and holding.value is not None
    ]
    shares = figures.shares_of(
        [holding.value.value for holding in in_total if holding.value is not None], locale=locale
    )
    # No shares at all when what is held is worth nothing.
    weights = {
        (holding.portfolio_id, holding.instrument_id): share
        for holding, share in zip(in_total, shares, strict=False)
    }
    made = [
        _row(
            holding,
            summary,
            names,
            prices,
            paid.get((holding.portfolio_id, holding.instrument_id)),
            weights.get((holding.portfolio_id, holding.instrument_id)),
            show_sold,
            locale,
        )
        for holding in summary.holdings
    ]
    return [row for row in made if row.held] + [row for row in made if not row.held]


def _row(
    holding: Holding,
    summary: Summary,
    names: Names,
    prices: Mapping[int, PriceView | NoPrice],
    paid: Gain | str | None,
    weight: str | None,
    show_sold: bool,
    locale: str,
) -> HoldingRow:
    display = summary.display
    q = holding.quote_currency
    instrument = names.instruments[holding.instrument_id]
    unknown = "oversold" in holding.problems
    held = holding.quantity > 0

    # Dividends that are counted are in the gain of what is held, or of what is all
    # sold, as the service's totals have them: never in both, and in neither for a
    # holding with a problem.
    received: Amount | None = None
    if not holding.dividends.is_zero():
        received = Amount(
            holding.dividends,
            display,
            estimated=holding.dividends_estimated,
            provisional=holding.dividends_provisional,
        )
    counted = summary.parts.counted and not holding.problems
    in_the_gain = counted and held
    in_the_sold = counted and not held and holding.realised is not None

    gain: GainView | None = None
    if holding.gain is not None:
        gain = figures.gain_view(
            holding.gain,
            in_parts=q != display,
            dividends=received if in_the_gain else None,
            locale=locale,
        )
    day = day_change_of([holding], display)

    cost, cost_marks, each, line, line_in_full = _cost(holding, gain, instrument, display, locale)
    paid_gain: GainView | None = None
    if isinstance(paid, Gain):
        paid_gain = figures.gain_view(paid, in_parts=q != paid.currency, locale=locale)
    sold: SoldView | None = None
    if show_sold and holding.realised is not None:
        sold = figures.sold_view(holding.realised, received if in_the_sold else None, locale=locale)
    return HoldingRow(
        portfolio_id=holding.portfolio_id,
        instrument_id=holding.instrument_id,
        portfolio=names.portfolios.get(holding.portfolio_id, ""),
        name=instrument.name,
        ticker=display_symbol(instrument),
        url=stock_url(instrument.id),
        # One nothing can be known about is not known to be sold: it stays in sight.
        held=held or unknown,
        quantity=None if unknown else figures.quantity(holding.quantity, locale=locale),
        cost=cost,
        cost_marks=cost_marks,
        cost_line=line,
        cost_line_in_full=line_in_full,
        each=each,
        price=prices.get(holding.instrument_id) if held else None,
        value=(
            None
            if holding.value is None
            else figures.money(holding.value.value, display, locale=locale)
        ),
        today=None if day is None else figures.day_view(day, locale=locale),
        gain=gain,
        paid_gain=paid_gain,
        paid_gain_note=paid if isinstance(paid, str) else None,
        weight=weight,
        sold=sold,
        problem=_left_out(holding, names, locale) if holding.problems else None,
    )


def _cost(
    holding: Holding, gain: GainView | None, instrument: Instrument, display: str, locale: str
) -> tuple[Money | None, Marks, tuple[str, str] | None, str | None, str | None]:
    """What is held cost, what that is marked with, what one share cost, and the line
    under the cost: as it is read, and with every digit.

    With a gain the cost is the gain's, in the display currency, and the cost in the
    stock's own currency goes on the line under it when that is another. Without one
    the cost is in the stock's own currency alone.
    """
    if not holding.quantity > 0:
        return None, _unmarked(), None, None, None
    q = holding.quote_currency
    in_quote = holding.cost_in_quote
    own = None if in_quote is None else figures.money(in_quote.value, q, locale=locale)
    each: tuple[str, str] | None = None
    if holding.cost_price is not None:
        each = figures.per_share(
            holding.cost_price, q, unit_scale=instrument.quote_unit_scale, locale=locale
        )
    cost = own if gain is None else gain.cost
    in_quote_marks = figures.marks(
        estimated=in_quote is not None and in_quote.estimated,
        provisional=in_quote is not None and in_quote.provisional,
    )
    # Each cost carries its own marks. With a gain the cost shown is the gain's, and
    # the cost in the stock's own currency is said on the line under it, only beside
    # another currency, with what that one is marked with.
    marks = in_quote_marks if gain is None else gain.cost_marks
    beside: str | None = None
    if own is not None and gain is not None and display != q:
        beside = own.text
        if in_quote_marks.text:
            beside = _("{figure} ({mark})").format(figure=own.text, mark=in_quote_marks.text)
    method = method_name(holding.method)
    return (
        cost,
        marks,
        each,
        _cost_line(beside, None if each is None else each[0], method),
        _cost_line(beside, None if each is None else each[1], method),
    )


def _cost_line(own: str | None, each: str | None, method: str) -> str:
    """The line under a cost: one whole sentence for each of what it can have in it."""
    if own is not None and each is not None:
        return _("{cost}, {each} each, {method}").format(cost=own, each=each, method=method)
    if each is not None:
        return _("{each} each, {method}").format(each=each, method=method)
    if own is not None:
        return _("{cost}, {method}").format(cost=own, method=method)
    return method


# --- the gain in the currency paid ---------------------------------------------------------


async def paid_gains(
    data: DataLayer, summary: Summary, portfolio_id: int | None
) -> dict[tuple[int, int], Gain | str]:
    """Each holding's gain in the currency it was paid in, by (portfolio, instrument).

    For a holding all of whose shares still held were paid for in one currency other
    than the summary's: its gain as the service works it out in that currency. The
    holdings are worked out once for each such currency. A holding paid for in several
    currencies has a sentence saying so in the place of a gain, and so has one whose
    gain cannot be worked out in the currency paid. A holding paid for in the
    summary's own currency is not here: its gain is the one already shown.

    ``portfolio_id`` is the portfolio ``summary`` is of, None for all.
    """
    found: dict[tuple[int, int], Gain | str] = {}
    wanted: dict[str, list[tuple[int, int]]] = {}
    for holding in summary.holdings:
        if not holding.quantity > 0 or not holding.paid_currencies:
            continue
        key = (holding.portfolio_id, holding.instrument_id)
        if len(holding.paid_currencies) > 1:
            found[key] = _("Paid in more than one currency.")
        elif holding.paid_currencies[0] != summary.display:
            wanted.setdefault(holding.paid_currencies[0], []).append(key)
    for currency in sorted(wanted):
        in_paid = await data.holdings.summary(currency, portfolio_id)
        gains = {
            (holding.portfolio_id, holding.instrument_id): holding.gain
            for holding in in_paid.holdings
        }
        for key in wanted[currency]:
            gain = gains.get(key)
            found[key] = (
                _("It could not be worked out in {currency}.").format(currency=currency)
                if gain is None
                else gain
            )
    return found


# --- the allocation ------------------------------------------------------------------------


def allocation(
    summary: Summary, names: Names, by: By, exchanges: ExchangeTable, *, locale: str
) -> list[Segment]:
    """How what is held is spread: over markets, or over the currencies stocks are in.

    Of the holdings that are in the total, by what each is worth, the largest group
    first. With more than ``MAX_GROUPS`` groups the smallest are shown together, last.
    The shares are rounded together to add up to 100% as printed. Empty when nothing
    in the total is worth anything.
    """
    worth: dict[str, Decimal] = {}
    for holding in summary.holdings:
        if holding.gain is None or holding.value is None:
            continue
        group = _group(holding, names.instruments[holding.instrument_id], by, exchanges)
        with maths():
            worth[group] = worth.get(group, Decimal(0)) + holding.value.value
    groups = sorted(worth.items(), key=lambda group: (-group[1], group[0]))
    if len(groups) > MAX_GROUPS:
        with maths():
            rest = sum((value for _name, value in groups[MAX_GROUPS - 1 :]), Decimal(0))
        groups = [*groups[: MAX_GROUPS - 1], (_("Others"), rest)]
    values = [value for _name, value in groups]
    shares = figures.shares_of(values, locale=locale)
    if not shares:
        return []
    strokes = _strokes(values)
    return [
        Segment(
            name=name,
            value=figures.money(value, summary.display, locale=locale),
            share=share,
            dash=dash,
            offset=offset,
            tone=tone,
        )
        for tone, ((name, value), share, (dash, offset)) in enumerate(
            zip(groups, shares, strokes, strict=True)
        )
    ]


def _group(holding: Holding, instrument: Instrument, by: By, exchanges: ExchangeTable) -> str:
    """What the allocation files a holding under."""
    if by == "currency":
        return holding.quote_currency
    # A coin trades on no exchange, whatever it was stored with.
    if instrument.kind == "crypto":
        return _("Crypto")
    exchange = None if instrument.mic is None else exchanges.get(instrument.mic)
    return _("No exchange") if exchange is None else exchange.name


def _strokes(values: list[Decimal]) -> list[tuple[str, str]]:
    """Where each of ``values`` is drawn on a circle that is 100 round, in their order.

    Each begins where the one before it ended, so together they go round once. A
    little is left bare at the end of each when there is more than one.
    """
    with maths():
        whole = sum(values, Decimal(0))
        ends: list[Decimal] = []
        so_far = Decimal(0)
        for value in values:
            so_far += value
            ends.append((divide(so_far, whole) * _ROUND).quantize(_PLACE))
        strokes = []
        start = Decimal(0)
        for end in ends:
            length = end - start
            drawn = length if len(values) == 1 else max(length - _GAP, min(length, _PLACE))
            strokes.append(
                (
                    f"{_plain(drawn)} {_plain(_ROUND - drawn)}",
                    # A stroke is moved on round the circle by an offset below zero.
                    _plain(-start),
                )
            )
            start = end
    return strokes


def _plain(value: Decimal) -> str:
    """A length as SVG reads one: no exponent, no zeros at the end, no zero below nothing."""
    if value.is_zero():
        return "0"
    return format(value.normalize(), "f")
