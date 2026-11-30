"""Trades: stored as they were traded, and refused when they cannot be right.

A trade is kept exactly as it was typed. No split ever rewrites one: a split is applied
when a figure is worked out, never to what is stored.

The maths that turns trades into cost and gains takes it that each trade makes sense:
that its numbers are finite and of the right sign, that its fees are in the quote
currency or the currency it was paid in, and that a total or a rate is given only when
there is another currency for it to be in, and never both. A trade that got past with
one of these wrong would give a figure that looks right and is not. So everything is
checked here, before anything is written, and what fails is refused with a
``TradeError`` that names the field and says why. Nothing is ever rounded to make it fit.

The last check is that no sell asks for more than is held when it is applied: of the
new trade, and of every sell that is already stored, since a back-dated sell or a buy
that is deleted or made smaller can leave a later sell short.

Many trades at once, from a file, are held to every one of these rules:
``check_trades`` judges them as ``add_trade`` would judge each in turn, and
``add_trades`` stores them all or none. Neither builds the position again for each
trade, so that a long file does not hold the write lock for minutes.

Each function takes a session and reads or writes on the calling thread; the caller
commits.
"""

from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from fractions import Fraction
from typing import get_args

from sqlalchemy import select
from sqlalchemy.orm import Session

from stocker.db.models import Instrument, Portfolio, Transaction
from stocker.db.session import LOCAL_USER_ID, ensure_local_user
from stocker.domain.exact import MAX_PLACES, from_fraction, maths, places
from stocker.domain.lots import Side, Trade, split_factor
from stocker.domain.minor_units import MINOR_UNITS, major_currency_or_none
from stocker.domain.types import InstrumentKind, Split
from stocker.i18n import _, format_number
from stocker.services.corporate_actions import applying_splits

# What can be held. An index or a currency pair can be watched, not held.
HOLDABLE: frozenset[InstrumentKind] = frozenset({"share", "etf", "fund", "crypto"})

# The most digits a typed value may have before the decimal point. With ``MAX_PLACES``
# after it, the product of any two such values is still exact in the context the
# maths is done in.
MAX_WHOLE_DIGITS = 18

# How far ahead of UTC the clocks of the world run at most: a trade made this morning
# in Auckland is dated a day ahead of the UTC date. The rule the exchange rates go by.
_FURTHEST_AHEAD_OF_UTC = timedelta(hours=14)

# The last decimal place a quantity can have.
_SMALLEST_PLACE = Decimal(1).scaleb(-MAX_PLACES)


@dataclass(frozen=True, kw_only=True)
class NewTrade:
    """A trade as it was typed, before it is checked."""

    portfolio_id: int
    instrument_id: int
    side: Side
    trade_date: date
    quantity: Decimal
    # Per unit, in the major unit of the instrument's quote currency.
    price: Decimal
    # In ``fee_currency``.
    fees: Decimal = Decimal(0)
    # None: the quote currency.
    fee_currency: str | None = None
    # What was paid in, or for a sell received in. None: the quote currency.
    paid_currency: str | None = None
    # All of it, in ``paid_currency``: fees included for a buy, after fees for a sell.
    paid_total: Decimal | None = None
    # One of the quote currency bought this much of the paid currency.
    fx_rate: Decimal | None = None
    note: str = ""


class TradeError(ValueError):
    """A trade that is refused.

    ``field`` names the field of ``NewTrade`` at fault (``id`` when the trade itself is
    not there), and ``message`` is a sentence for the user.
    """

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.message = message


def add_trade(session: Session, new: NewTrade, *, now: datetime, locale: str) -> Transaction:
    """Store ``new`` as it was typed, if it can be right. ``now`` decides what is the future.

    ``locale`` is the one a refusal's numbers are written for.

    A fee or paid currency left out is stored as the instrument's quote currency.
    Raises ``TradeError``, having written nothing, for anything the module's
    description says is refused.
    """
    ensure_local_user(session)
    portfolio, instrument = _where(session, new)
    fee_currency, paid_currency = _checked(new, instrument, now)
    others = _trades(session, new.portfolio_id, new.instrument_id)
    # No id yet: one that none of the others has. It only settles the order of the
    # trades of one day, which does not change whether each sell is covered.
    candidate = _as_trade(
        max((other.id for other in others), default=0) + 1, new, fee_currency, paid_currency
    )
    _refuse_if_uncovered(session, instrument.id, [*others, candidate], candidate.id, locale)
    row = Transaction(
        user_id=LOCAL_USER_ID,
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        created_at=now,
        **_values(new, fee_currency, paid_currency),
    )
    session.add(row)
    session.flush()
    return row


def check_trades(
    session: Session, news: Sequence[NewTrade], *, now: datetime, locale: str
) -> list[TradeError | None]:
    """What ``add_trade`` would say of each of ``news``, were they added one after another.

    The refusal of each, or None for one that would be stored, in the order given.
    They are judged in the order a position is built in: by day, a day's sells last,
    then as given. So a sell may come before the buy that covers it, on the same day
    too. Each is judged against the stored trades and those judged before it that
    passed: one that is refused covers no later sell.

    Writes nothing. Reads the stored trades once for each portfolio and instrument,
    and goes through them once, however many of ``news`` there are.
    """
    return [one.refused for one in _judged(session, news, now, locale)]


def add_trades(
    session: Session, news: Sequence[NewTrade], *, now: datetime, locale: str
) -> list[Transaction]:
    """Store all of ``news`` as ``add_trade`` would store each, or none of them.

    Raises the first refusal ``check_trades`` has for them, first in the order given,
    having written nothing. Otherwise they are stored in the order they were judged
    in (by day, a day's sells last, then as given), so their ids follow it: of two buys
    of one day, the one given first is the one sold first. Answers the stored rows in
    the order given.
    """
    ensure_local_user(session)
    judged = _judged(session, news, now, locale)
    for one in judged:
        if one.refused is not None:
            raise one.refused
    rows = [
        Transaction(
            user_id=LOCAL_USER_ID,
            portfolio_id=new.portfolio_id,
            instrument_id=new.instrument_id,
            created_at=now,
            **_values(new, one.fee_currency, one.paid_currency),
        )
        for new, one in zip(news, judged, strict=True)
    ]
    # A session stores rows in the order they were added to it.
    for index in _in_order(news):
        session.add(rows[index])
    session.flush()
    return rows


def edit_trade(
    session: Session, trade_id: int, new: NewTrade, *, now: datetime, locale: str
) -> Transaction:
    """Make the stored trade read as ``new``, if what that leaves can be right.

    Checked as ``add_trade`` checks, against the portfolio's other trades in the
    instrument: a buy that a later sell needs cannot be made smaller, moved to after
    the sell or turned into a sell. A trade stays in its portfolio and its instrument:
    a change of either is refused. Raises ``TradeError``, having changed nothing.
    """
    row = _stored(session, trade_id)
    if new.portfolio_id != row.portfolio_id:
        raise TradeError(
            "portfolio_id",
            _("A trade cannot be moved to another portfolio: delete it here and add it there."),
        )
    if new.instrument_id != row.instrument_id:
        raise TradeError(
            "instrument_id",
            _(
                "A trade cannot be changed into a trade in something else: delete it "
                "and add the right one."
            ),
        )
    _portfolio, instrument = _where(session, new)
    fee_currency, paid_currency = _checked(new, instrument, now)
    others = [
        other
        for other in _trades(session, row.portfolio_id, row.instrument_id)
        if other.id != row.id
    ]
    candidate = _as_trade(row.id, new, fee_currency, paid_currency)
    _refuse_if_uncovered(session, instrument.id, [*others, candidate], candidate.id, locale)
    for name, value in _values(new, fee_currency, paid_currency).items():
        setattr(row, name, value)
    session.flush()
    return row


def delete_trade(session: Session, trade_id: int, *, locale: str) -> None:
    """Delete the stored trade, if the trades that are left can do without it.

    Raises ``TradeError``, having deleted nothing, for a buy or a "Received" that a
    sell needs, and for a trade that is not there.
    """
    row = _stored(session, trade_id)
    left = [
        other
        for other in _trades(session, row.portfolio_id, row.instrument_id)
        if other.id != row.id
    ]
    _refuse_if_uncovered(session, row.instrument_id, left, None, locale)
    session.delete(row)
    session.flush()


def trades_of(
    session: Session, portfolio_id: int | None = None, instrument_id: int | None = None
) -> list[Transaction]:
    """The stored trades, of one portfolio or one instrument or both, oldest first."""
    query = select(Transaction).order_by(Transaction.trade_date, Transaction.id)
    if portfolio_id is not None:
        query = query.where(Transaction.portfolio_id == portfolio_id)
    if instrument_id is not None:
        query = query.where(Transaction.instrument_id == instrument_id)
    return list(session.scalars(query))


def as_trade(row: Transaction) -> Trade:
    """A stored trade as the maths takes it: as traded, with no split applied."""
    return Trade(
        id=row.id,
        side=row.side,
        trade_date=row.trade_date,
        quantity=row.quantity,
        price=row.price,
        fee_currency=row.fee_currency,
        paid_currency=row.paid_currency,
        fees=row.fees,
        paid_total=row.paid_total,
        fx_rate=row.fx_rate,
    )


def held_instrument_ids(session: Session) -> set[int]:
    """Every instrument any portfolio has a trade in, sold out of since or not."""
    return set(session.scalars(select(Transaction.instrument_id).distinct()))


# --- the checks -------------------------------------------------------------------------


def _stored(session: Session, trade_id: int) -> Transaction:
    row = session.get(Transaction, trade_id)
    if row is None:
        raise TradeError("id", _("Trade {id} is not there.").format(id=trade_id))
    return row


def _where(session: Session, new: NewTrade) -> tuple[Portfolio, Instrument]:
    """The stored portfolio and instrument of ``new``, an instrument that can be held."""
    portfolio = session.get(Portfolio, new.portfolio_id)
    if portfolio is None:
        raise TradeError("portfolio_id", _("That portfolio is no longer there."))
    instrument = session.get(Instrument, new.instrument_id)
    if instrument is None:
        raise TradeError("instrument_id", _("That instrument is not stored."))
    if instrument.kind not in HOLDABLE:
        raise TradeError(
            "instrument_id",
            _(
                "{ticker} cannot be traded here: an index or a currency pair can be "
                "watched, not held."
            ).format(ticker=instrument.ticker),
        )
    return portfolio, instrument


def _checked(new: NewTrade, instrument: Instrument, now: datetime) -> tuple[str, str]:
    """The fee currency and the paid currency of ``new``, which makes sense in itself.

    Every check that needs no other trade. The order matters only to which field is
    named when several are wrong.
    """
    if new.side not in get_args(Side):
        raise TradeError(
            "side", _("A trade is a buy, a sell or a received, not {side}.").format(side=new.side)
        )
    for field, value in _numbers(new):
        _refuse_unless_writable(field, value)
    if not new.quantity > 0:
        raise TradeError("quantity", _("The quantity has to be more than zero."))
    if new.side == "buy" and not new.price > 0:
        raise TradeError(
            "price",
            _(
                "The price of a buy has to be more than zero. Shares that cost nothing "
                "are entered as received."
            ),
        )
    if new.price < 0:
        raise TradeError("price", _("The price cannot be less than zero."))
    if new.fees < 0:
        raise TradeError("fees", _("The fees cannot be less than zero."))

    quote = instrument.quote_currency
    paid_currency = _currency("paid_currency", new.paid_currency, quote)
    fee_currency = _currency("fee_currency", new.fee_currency, quote)
    if fee_currency not in (quote, paid_currency):
        raise TradeError(
            "fee_currency",
            _(
                "The fees have to be in {quote}, the currency of the price, or in the "
                "currency that was paid in, not in {currency}."
            ).format(quote=quote, currency=fee_currency),
        )
    _refuse_a_total_or_rate_out_of_place(new, quote, paid_currency)
    if new.paid_total is not None and not new.paid_total > 0:
        raise TradeError("paid_total", _("The total has to be more than zero."))
    if new.fx_rate is not None and not new.fx_rate > 0:
        raise TradeError("fx_rate", _("The exchange rate has to be more than zero."))
    if (
        new.side == "buy"
        and new.paid_total is not None
        and fee_currency == paid_currency
        and not new.paid_total > new.fees
    ):
        raise TradeError(
            "paid_total",
            _(
                "The total paid has the fees in it, so it has to be more than the fees: "
                "nothing would be left for the shares."
            ),
        )
    if new.trade_date > (now.astimezone(UTC) + _FURTHEST_AHEAD_OF_UTC).date():
        raise TradeError(
            "trade_date", _("The date of a trade cannot be in the future: it has not been made.")
        )
    return fee_currency, paid_currency


def _numbers(new: NewTrade) -> list[tuple[str, Decimal]]:
    """Each number of ``new`` that was given, with the field it is in."""
    given = [("quantity", new.quantity), ("price", new.price), ("fees", new.fees)]
    if new.paid_total is not None:
        given.append(("paid_total", new.paid_total))
    if new.fx_rate is not None:
        given.append(("fx_rate", new.fx_rate))
    return given


def _refuse_unless_writable(field: str, value: Decimal) -> None:
    """Refuse a value that is not a number, or is longer than is ever stored exactly."""
    if not value.is_finite():
        raise TradeError(field, _("That is not a number."))
    if places(value) > MAX_PLACES:
        raise TradeError(
            field,
            _(
                "A number can have {most} decimal places at most. It is never rounded "
                "for you: write it with fewer."
            ).format(most=MAX_PLACES),
        )
    # How many digits stand before the point, whatever way the value was written.
    if value.adjusted() >= MAX_WHOLE_DIGITS:
        raise TradeError(
            field,
            _("A number can have {most} digits before the decimal point at most.").format(
                most=MAX_WHOLE_DIGITS
            ),
        )


def _currency(field: str, code: str | None, quote: str) -> str:
    """``code`` if it is a currency in its major unit, and ``quote`` if none was given."""
    if code is None:
        return quote
    if major_currency_or_none(code) is not None:
        return code
    if code in MINOR_UNITS:
        major, scale = MINOR_UNITS[code]
        raise TradeError(
            field,
            _(
                "{code} is a smaller unit of {major}, {scale} to one. Write the amount in {major}."
            ).format(code=code, major=major, scale=scale),
        )
    raise TradeError(
        field,
        _(
            "{code} is not a currency stocker knows. Write its three-letter code in "
            "capitals, like GBP."
        ).format(code=code),
    )


def _refuse_a_total_or_rate_out_of_place(new: NewTrade, quote: str, paid_currency: str) -> None:
    """A total or a rate says what was paid in another currency: refuse one where there
    is no other currency, or where it could disagree with the other."""
    if new.side == "received":
        if paid_currency != quote:
            raise TradeError(
                "paid_currency",
                _(
                    "Shares that were received were not paid for, so there is no "
                    "currency they were paid in: leave it out."
                ),
            )
        for field, value in (("paid_total", new.paid_total), ("fx_rate", new.fx_rate)):
            if value is not None:
                raise TradeError(
                    field,
                    _(
                        "Shares that were received were not paid for, so there is no "
                        "total and no exchange rate: leave it out."
                    ),
                )
    if new.paid_total is not None and new.fx_rate is not None:
        raise TradeError(
            "fx_rate",
            _(
                "Give the total that was paid or the exchange rate, not both: "
                "the two could disagree."
            ),
        )
    if paid_currency == quote:
        if new.paid_total is not None:
            raise TradeError(
                "paid_total",
                _(
                    "A total is for a trade paid in another currency than {quote}, the "
                    "currency of the price. Leave it out, or say which currency was paid in."
                ).format(quote=quote),
            )
        if new.fx_rate is not None:
            raise TradeError(
                "fx_rate",
                _(
                    "An exchange rate is for a trade paid in another currency than "
                    "{quote}, the currency of the price. Leave it out, or say which "
                    "currency was paid in."
                ).format(quote=quote),
            )


# --- a sell has to be covered -----------------------------------------------------------


def _trades(session: Session, portfolio_id: int, instrument_id: int) -> list[Trade]:
    return [as_trade(row) for row in trades_of(session, portfolio_id, instrument_id)]


def _as_trade(trade_id: int, new: NewTrade, fee_currency: str, paid_currency: str) -> Trade:
    return Trade(
        id=trade_id,
        side=new.side,
        trade_date=new.trade_date,
        quantity=new.quantity,
        price=new.price,
        fee_currency=fee_currency,
        paid_currency=paid_currency,
        fees=new.fees,
        paid_total=new.paid_total,
        fx_rate=new.fx_rate,
    )


def _values(new: NewTrade, fee_currency: str, paid_currency: str) -> dict[str, object]:
    """What a row holds of ``new``: everything but where it is and when it was stored."""
    return {
        "side": new.side,
        "trade_date": new.trade_date,
        "quantity": new.quantity,
        "price": new.price,
        "fees": new.fees,
        "fee_currency": fee_currency,
        "paid_currency": paid_currency,
        "paid_total": new.paid_total,
        "fx_rate": new.fx_rate,
        "note": new.note,
    }


def _refuse_if_uncovered(
    session: Session,
    instrument_id: int,
    trades: Sequence[Trade],
    subject_id: int | None,
    locale: str,
) -> None:
    """Refuse if ``trades`` hold a sell for more than is held when it is applied.

    ``trades`` are all those the portfolio would have in the instrument. ``subject_id``
    is the one being added or changed, None when one is being deleted: it decides
    whether the sentence is about that trade or about another that it would leave short.

    Whether a sell is covered does not depend on the way cost is worked out, so no
    position is built: the trades are gone through once.
    """
    # Every stored split, also one that has not begun (``date.max``): each trade is
    # dated before such a one, so it multiplies what was bought and what was sold
    # alike, and whether a sell is covered, and by how much, is the same without it.
    splits = applying_splits(session, instrument_id, date.max)
    found = _first_short(trades, splits)
    if found is None:
        return
    short, held = found
    if short.id == subject_id:
        raise _sells_too_many(held, locale)
    raise _leaves_short(short.id, held, locale)


def _first_short(trades: Sequence[Trade], splits: Sequence[Split]) -> tuple[Trade, Decimal] | None:
    """The first sell of ``trades`` for more than is held when it is applied, with what
    is held then in shares as they were counted on its date. None: every sell is covered.

    First in the order ``build_position`` applies trades in: by day, a day's sells
    last, then by id. One pass, as ``_uncovered`` counts: every quantity is brought to
    today's shares, so that one running sum goes across the splits, and what is held
    is exact. Raises ``ValueError`` for a split without a ratio and for a trade whose
    quantity is not above zero, as ``build_position`` does: either is an error in what
    is stored, not a refusal.
    """
    with maths():
        # Every split is looked at, the ones no trade comes before as well.
        split_factor(splits, date.min)
        for trade in trades:
            if not trade.quantity > 0:
                raise ValueError(
                    f"the quantity of trade {trade.id} is not above zero: {trade.quantity}"
                )
        factors: dict[date, Fraction] = {}
        held = Fraction(0)
        for trade in sorted(trades, key=lambda t: (t.trade_date, t.side == "sell", t.id)):
            if trade.trade_date not in factors:
                factors[trade.trade_date] = split_factor(splits, trade.trade_date)
            factor = factors[trade.trade_date]
            units = Fraction(trade.quantity) * factor
            if trade.side != "sell":
                held += units
            elif units > held:
                return trade, from_fraction(held / factor)
            else:
                held -= units
    return None


def _sells_too_many(held: Decimal, locale: str) -> TradeError:
    """The refusal of a sell for more than the ``held``, counted in the shares of its day."""
    return TradeError(
        "quantity",
        _(
            "That sells more than there is: this portfolio holds {held} of them "
            "on that date, counted in the shares of that day."
        ).format(held=_number(held, locale)),
    )


def _leaves_short(trade_id: int, held: Decimal, locale: str) -> TradeError:
    """The refusal of a trade that would leave the stored sell ``trade_id`` with only
    ``held`` to sell, counted in the shares of that sell's day."""
    return TradeError(
        "quantity",
        _(
            "That would leave trade {id}, a sell, with more to sell than there is: "
            "this portfolio would hold {held} of them on its date, counted in the "
            "shares of that day."
        ).format(id=trade_id, held=_number(held, locale)),
    )


def _number(value: Decimal, locale: str) -> str:
    """A count of shares in a sentence, written for ``locale``: as many places as a
    quantity can have, no more.

    Never rounded up: nobody is told they hold more than they do.
    """
    with maths():
        cut = value.quantize(_SMALLEST_PLACE, rounding=ROUND_DOWN).normalize()
    return format_number(cut, locale, MAX_PLACES)


# --- many at once -----------------------------------------------------------------------


@dataclass(frozen=True)
class _Judged:
    """What was made of one trade of many: its refusal, or the currencies it is stored with."""

    refused: TradeError | None = None
    fee_currency: str = ""
    paid_currency: str = ""


def _in_order(news: Sequence[NewTrade]) -> list[int]:
    """Where each of ``news`` is in the sequence, in the order ``build_position``
    applies trades: by day, a day's sells last, then as given."""
    return sorted(
        range(len(news)),
        key=lambda index: (news[index].trade_date, news[index].side == "sell", index),
    )


def _judged(
    session: Session, news: Sequence[NewTrade], now: datetime, locale: str
) -> list[_Judged]:
    """Each of ``news`` judged as ``add_trade`` judges, in the order given."""
    judged: list[_Judged | None] = [None] * len(news)
    # Those that make sense in themselves, by portfolio and instrument, in the order
    # they are applied in.
    sensible: dict[tuple[int, int], list[int]] = {}
    for index in _in_order(news):
        new = news[index]
        try:
            _portfolio, instrument = _where(session, new)
            fee_currency, paid_currency = _checked(new, instrument, now)
        except TradeError as refused:
            judged[index] = _Judged(refused)
            continue
        judged[index] = _Judged(None, fee_currency, paid_currency)
        sensible.setdefault((new.portfolio_id, new.instrument_id), []).append(index)
    for (portfolio_id, instrument_id), indexes in sensible.items():
        refusals = _uncovered(
            session, portfolio_id, instrument_id, [news[index] for index in indexes], locale
        )
        for index, refusal in zip(indexes, refusals, strict=True):
            if refusal is not None:
                judged[index] = _Judged(refusal)
    return [one for one in judged if one is not None]


def _uncovered(
    session: Session, portfolio_id: int, instrument_id: int, news: Sequence[NewTrade], locale: str
) -> list[TradeError | None]:
    """The refusal of each of ``news`` that a sell is not covered with, None for the rest.

    ``news`` are of one portfolio and one instrument, in the order they are applied
    in. Each is judged with the stored trades and those of ``news`` before it that
    were not refused, as ``_refuse_if_uncovered`` would judge it with them.

    One pass. Every count is in today's shares, so that it can be added up across
    the splits. What is held after each stored trade is added up once, of the stored
    trades alone. Each of ``news`` comes after every trade of ``news`` taken before
    it, so what those changed is one number to add to what is held from there on. A
    sell is refused when less is held before it than it sells, or when taking it away
    leaves a stored sell after it short: the first place after it where what is held
    would fall below zero.
    """
    # Every stored split, as ``_refuse_if_uncovered`` takes them.
    splits = applying_splits(session, instrument_id, date.max)
    with maths():
        # Every split is looked at, as ``build_position`` does: one without a ratio
        # is an error in what is stored, not a refusal.
        split_factor(splits, date.min)
        factors: dict[date, Fraction] = {}

        def factor(day: date) -> Fraction:
            if day not in factors:
                factors[day] = split_factor(splits, day)
            return factors[day]

        def units(trade: Trade | NewTrade) -> Fraction:
            return Fraction(trade.quantity) * factor(trade.trade_date)

        stored = sorted(
            _trades(session, portfolio_id, instrument_id),
            key=lambda trade: (trade.trade_date, trade.side == "sell", trade.id),
        )
        places = [(trade.trade_date, trade.side == "sell") for trade in stored]
        # What the stored trades alone leave held after each of them.
        after: list[Fraction] = []
        held = Fraction(0)
        for trade in stored:
            held += -units(trade) if trade.side == "sell" else units(trade)
            after.append(held)
        lowest = _Lowest(after)

        def before(place: int) -> Fraction:
            return after[place - 1] if place else Fraction(0)

        # The first stored sell that is short as things are stored, if one is: a split
        # that was set aside or taken back since can leave one. Until a trade of
        # ``news`` covers it, every trade is refused for it, as ``add_trade`` refuses.
        short_already = lowest.first_below(0, Fraction(0))
        # What the trades of ``news`` taken so far add to what is held after them.
        taken = Fraction(0)
        refusals: list[TradeError | None] = []
        for new in news:
            sells = new.side == "sell"
            # A new trade has the highest id: it comes after every stored trade of
            # its day that is a sell as it is, or is not.
            place = bisect_right(places, (new.trade_date, sells))
            if short_already is not None and short_already < place:
                short = stored[short_already]
                refusals.append(
                    _leaves_short(
                        short.id,
                        from_fraction(before(short_already) / factor(short.trade_date)),
                        locale,
                    )
                )
                continue
            held = before(place) + taken
            if sells and units(new) > held:
                refusals.append(
                    _sells_too_many(from_fraction(held / factor(new.trade_date)), locale)
                )
                continue
            change = -units(new) if sells else units(new)
            # Only a sell can leave a later one short, unless one is short already.
            left_short = (
                lowest.first_below(place, -(taken + change))
                if sells or short_already is not None
                else None
            )
            if left_short is not None:
                short = stored[left_short]
                refusals.append(
                    _leaves_short(
                        short.id,
                        from_fraction(
                            (before(left_short) + taken + change) / factor(short.trade_date)
                        ),
                        locale,
                    )
                )
                continue
            taken += change
            short_already = None
            refusals.append(None)
        return refusals


class _Lowest:
    """Finds the first of a row of numbers, from a place on, that is below a limit.

    A tree of the lowest number of each half, and of each half of that: a search goes
    down it and not along the row, so it takes about as many steps as the row's length
    has binary digits.
    """

    def __init__(self, numbers: Sequence[Fraction]) -> None:
        self._count = len(numbers)
        size = 1
        while size < self._count:
            size *= 2
        self._size = size
        # None: no number is there.
        self._tree: list[Fraction | None] = [None] * (2 * size)
        self._tree[size : size + self._count] = numbers
        for node in range(size - 1, 0, -1):
            left, right = self._tree[2 * node], self._tree[2 * node + 1]
            self._tree[node] = (
                left if right is None or (left is not None and left <= right) else right
            )

    def first_below(self, start: int, limit: Fraction) -> int | None:
        """The place of the first number at ``start`` or after it that is less than
        ``limit``, None if none is."""
        if start >= self._count:
            return None
        return self._search(1, 0, self._size, start, limit)

    def _search(self, node: int, low: int, high: int, start: int, limit: Fraction) -> int | None:
        lowest = self._tree[node]
        if high <= start or lowest is None or not lowest < limit:
            return None
        if high - low == 1:
            return low
        middle = (low + high) // 2
        found = self._search(2 * node, low, middle, start, limit)
        if found is not None:
            return found
        return self._search(2 * node + 1, middle, high, start, limit)
