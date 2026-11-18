# How stocker works out cost, gains, splits and dividends

This page says, in plain words and with a worked example each, how every money
figure of `stocker holdings`, `stocker trade list` and `stocker dividend list`
comes about, what the marks beside a figure mean, and where a figure can be
wrong. The shares and the numbers in the examples are made up.

Nothing here is stored. Each time you ask, the figures are worked out afresh
from four things: your trades as you typed them, the splits, the price now, and
exchange rates. Change a trade, a split or a setting, and the next figures
follow.

stocker is not financial or tax advice. The figures are for following your own
holdings, and they are yours to check.

## Three currencies

Up to three currencies can be in a figure:

- the currency the share is **priced in** on its exchange;
- the currency you **paid in**, which you give with `--paid-currency` when it
  is not the first;
- the currency the figures are **shown in**, chosen with
  `stocker settings display-currency CCY`, or for one command with `--in CCY`.

The examples below follow one holding through all three. You bought 20 shares
of a company priced in euros at €50.00 each on 10 January 2024, and your broker
took £860.00 for them:

```bash
stocker trade add "Broker A" XETR:ZZZE buy 2024-01-10 20 50 --paid-currency GBP --paid-total 860
```

Today the share is at €60.00, one euro buys £0.90 and US$1.25, and on
10 January 2024 one euro bought US$1.10.

## Cost: exact or estimated

The cost of a buy is its quantity times its price, plus its fees. What that
comes to in the currency shown depends on what stocker knows:

| Shown in | Cost | Why |
|---|---|---|
| Euros, the currency the share is priced in | €1,000.00 | 20 × €50.00. Exact. |
| Pounds, the currency you paid in | £860.00 | What you said you paid. Exact. |
| Dollars, a third currency | US$1,100.00 | €1,000.00 at the rate of the day of the trade, 1.10. **estimated** |

A cost is exact when it is in the currency the share is priced in, or in the
currency you paid in and you gave the total you paid (`--paid-total`) or the
rate you got (`--fx-rate`). In any other currency stocker has only the exchange
rate of the day of the trade to go by, and your broker did not trade at that
rate. Such a cost is an estimate, and `stocker holdings` prints `(estimated)`
after the gain it went into.

Fees in a currency other than the share's are brought into the cost at the
trade's own rate when you gave a total or a rate, and otherwise at the rate of
the day, which makes the cost an estimate.

Shares that arrived some other way, entered as `received`, are an acquisition
like a buy, at the price you give: 0 for shares that cost you nothing.

### Your real rate

When you give the total you paid, that total says what rate you really got:

> £860.00 ÷ €1,000.00 = 0.86 pounds for a euro

`stocker trade list` shows it as `your real rate: 1 EUR = 0.86 GBP`. It is not
the market's rate of that day. It includes your broker's spread and whatever
else the broker took in the rate, and that is intended: it is what the shares
cost you. Fees you paid in the paid currency are taken off first, so that the
rate is that of the shares alone; fees in the share's own currency were paid
for at the same rate as the shares. When you type the rate itself with
`--fx-rate`, that is your real rate.

### A recent day's rate, not final

The exchange rate for a day can still change at its source for a short while
afterwards. Until a day is two days past (`STOCKER_FX_FINAL_AFTER_DAYS`), a
figure that needed its rate is marked `a recent day's rate, not final`: that is
today's rate and yesterday's alike. Ask again in a day or two and the figure
may differ by a little. A figure can carry both marks:
`(estimated; a recent day's rate, not final)`.

## The gain, and where it came from

The value of a holding is the shares held times the price now, at the exchange
rate now. The gain since you bought is the value less the cost.

When the figures are shown in another currency than the share is priced in, the
gain has two causes, and stocker shows how much came from each. Between them
stands one more figure: what the shares cost in their own currency, at the
exchange rate now.

- **From the share price**: the value, less the cost at the rate now. What you
  would have gained had the exchange rate stood still.
- **From exchange rates**: the cost at the rate now, less the cost. What the
  movement of the currency did to the money you put in.

In pounds, for the holding above:

| | |
|---|---|
| Value | 20 × €60.00 × 0.90 = £1,080.00 |
| Cost | £860.00 |
| Cost at the rate now | €1,000.00 × 0.90 = £900.00 |
| Since you bought | £1,080.00 − £860.00 = **£220.00** |
| from the share price | £1,080.00 − £900.00 = £180.00 |
| from exchange rates | £900.00 − £860.00 = £40.00 |

The same holding in dollars: the value is €1,200.00 × 1.25 = US$1,500.00, the
estimated cost US$1,100.00, and the cost at the rate now US$1,250.00. So the
gain is US$400.00: US$250.00 from the share price and US$150.00 from exchange
rates, all three estimated. In euros it is €200.00, and nothing comes from
exchange rates, so no parts are shown.

### Why the two always add up

The two parts are not worked out separately and then hoped to agree. Both are
differences of the same three numbers, the value, the cost and the cost at the
rate now:

> (value − cost at the rate now) + (cost at the rate now − cost) = value − cost

so they add up to the total whatever the numbers are. Rounding is done so that
this stays true on the page: see "Rounding" below.

### What you sold

A sell is entered like a buy, with what you received in place of what you paid.
The gain from shares you sold is what they fetched, less their fees, less what
those shares cost. It has no parts: the money has been received, and no rate of
today is in it. It is shown on its own line, `From shares you sold`, apart from
the gain on what you still hold. In a currency you were not paid in, what a
sell fetched is worked out at the rate of its day, as a cost is, and the figure
is marked `estimated`.

Which shares a sell took, and so what they cost, is the subject of the next
section.

## Two ways of working out cost

When you have bought the same share at several prices and sell some, something
has to say which of them you sold. Each portfolio does it in one of two ways,
which you choose when you add it and can change at any time:

- **First in, first out** (`fifo`): a sell takes the shares you have held the
  longest first.
- **Average cost** (`average`): a sell takes the same part of every purchase
  you still hold, so each share sold costs the average of them.

They are two ways of calculating, and nothing more is claimed for either.
Which of them, if either, suits a purpose of your own is for you to find out.

An example. You bought 10 shares at 10.00 and later 10 more at 20.00, then sold
5 at 30.00, and later 10 at 40.00 with fees of 10.00. The two sells brought in
150.00 and 390.00.

| | First in, first out | Average cost |
|---|---|---|
| The first sell took | 5 of those bought at 10.00: cost 50.00 | a quarter of each purchase: cost 75.00 |
| The second sell took | 5 at 10.00 and 5 at 20.00: cost 150.00 | two thirds of what was left of each: cost 150.00 |
| From shares you sold | 540.00 − 200.00 = **340.00** | 540.00 − 225.00 = **315.00** |
| Still held | 5 shares, cost 100.00 (20.00 each) | 5 shares, cost 75.00 (15.00 each) |

Either way the 300.00 you paid is shared out between what was sold and what is
held, and nothing is lost: only the share-out differs.

```bash
stocker portfolio method "Broker A" average
```

Changing how cost is worked out changes the gains already shown for shares you
sold, and the cost of what you still hold with them. It changes nothing in the
database but the method: no trade is touched, and changing back gives the old
figures again.

On one day, buys and shares received are taken before sells, because no time of
day is stored. A sell for more shares than were held on its day is refused when
you type it.

## Splits

A split is stored once, and applied each time a figure is worked out. **A trade
is never rewritten.** It stays as you typed it, and `stocker trade list` shows
it as traded, with what it is now beside it.

A trade is scaled by every split that took effect after its date. A buy on the
day a split takes effect is already in new shares.

An example. You bought 20 shares at 200.00, for 4,000.00. Later the share split
5 for 1, and later again 3 for 1. You now hold 20 × 5 × 3 = 300 shares. They
still cost 4,000.00, which is now 13.33 each, to the cent. A split changes how
many shares the money is in, and never the money. `stocker trade list` goes on
showing the buy of 20 at 200.00, followed by what that is now: 300, after
splits.

Splits come from the price source, when you add a trade and then once a day.
You can add one no source reported, correct a ratio, or stop one from applying,
and what you said stands whatever a source reports later:

```bash
stocker split add XETR:ZZZE 2026-03-02 3-for-1
stocker split correct XETR:ZZZE 2026-03-02 4-for-1
stocker split ignore XETR:ZZZE 2026-03-02
stocker split restore XETR:ZZZE 2026-03-02
```

A ratio is written new shares for old: `3-for-1`, or `1-for-10` for a
consolidation.

One split is counted once. Two splits of the same ratio no more than 7 days
apart are taken for one split under two dates, since the date in an
announcement is often not the day the split takes effect. So `stocker split
add` refuses a split within 7 days of one of the same ratio that already
applies, and names it. When a source reports a split within 7 days of one
of the same ratio that you typed, the source's is stored as ignored, so that
yours goes on applying and nothing is scaled twice. And when a source reports
a split within 7 days of one of the same ratio that a source reported before,
it is the same split with its date moved, by that source or by the next one
asked, or listed twice in one answer: nothing more is stored, and the stored
one stays as it is, also when you ignored it. Once you have corrected a
source's split, or restored it, its ratio is yours, so whatever the source
reports within 7 days of it, at any ratio, is taken for that same split.

A split is stored from the day it takes effect at the stock's exchange, and
counts from that day: not before, even when a source lists it earlier. A split
that has not begun scales no holding and no alert target, so an alert is never
measured against tomorrow's shares at today's price.

`stocker split restore` and `stocker split correct` keep to the same rule. Each
refuses to make a split apply within 7 days of another of the same ratio that
already applies, and names that one. If they really are two splits, say so, and
both apply:

```bash
stocker split restore XETR:ZZZE 2026-03-03 --two-splits
stocker split correct XETR:ZZZE 2026-03-05 3-for-1 --two-splits
```

Ignoring a split is never refused, and neither is correcting a split that
applies to the ratio it already has.

### Alerts and splits

An alert's target is a price per share, so a split moves it. The target as you
typed it is kept, and the target in use is worked out from it each time the
splits change: the typed target, divided by every split that applies and took
effect after the day you typed it. An alert typed on the day of a split, or
after it, is taken to have been typed against the new prices and is not moved
by it. That is by the day at the share's exchange, whatever the hour: an alert
typed that morning before the exchange opened, with the old price in mind, is
not moved either. See "What can go wrong".

An example. You typed an alert for when a share falls to 300.00. The next day
it splits 3 for 1. The target in use becomes 100.00, and 300.00 is kept as what
you typed. If you ignore that split, the target is 300.00 again. If you correct
it to 4 for 1, the target is 75.00.

A target that a split does not divide evenly is rounded to six decimal places,
and one above nothing never becomes less than 0.000001.

On the day a split takes effect the price falls to a fraction of what it was,
which would set off an alert that waits for a fall. So before an alert on a
share or a fund fires, stocker fetches its splits if it has not yet done so
that day at the share's exchange. Later that day it fetches them again only
when both of these are so: the price is more than 40% away from the previous
close, or the previous close is not known; and the splits were last fetched
more than 30 minutes ago (`STOCKER_SPLIT_GUARD_MINUTES`). The target is moved
first, and the alert fires only if the price still meets it.

## Dividends

A dividend is income. It is never part of what a holding is worth.

For each dividend a share or a fund paid, each portfolio that held it when the
ex-date began gets an entry. The entry starts as an **estimate**: the amount
per share, as it was paid, times the shares held that day, counted as they were
counted then.

An example with the 20 shares above that split 5 for 1 and then 3 for 1. A
dividend with an ex-date before both splits was paid on 20 shares, one between
the two on 100, and one after both on 300. The amount per share is always the
one paid at the time: no split changes a dividend that has been paid.

A buy on the ex-date came too late for the dividend. A sell on the ex-date did
not lose it. A dividend whose ex-date has not yet begun at the share's exchange
has no entry until it has.

Estimates follow your trades and the splits. `stocker trade add`,
`stocker trade delete`, every `stocker split` command and the daily sync work
them out again.

### What you really received

An estimate is the whole dividend. What reached your account is often less,
because your broker withheld some of it, and the estimate cannot know that.
Say what you received, and the entry is confirmed and no longer follows
anything:

```bash
stocker dividend confirm 3 21.93 --tax 3.87 --paid 2026-06-10
```

`--tax` records the tax withheld, for your own reference: the total you give is
what counts. `stocker dividend ignore ID` leaves an entry out without deleting
it, `stocker dividend restore ID` makes an ignored entry count again, and
`stocker dividend add` stores a dividend no source reported.

A dividend is shown in another currency as a cost is. In the currency you
received it in, it is what you received. In any other it is converted at the
exchange rate of the day it was paid, or of its ex-date when no pay date is
given, and marked `estimated`: £21.93 at 1.30 dollars for a pound is shown as
US$28.51 (estimated).

### "Check this amount"

Sources disagree about the unit a dividend is in: pence where pounds are meant,
or a whole year's payments given as one. So stocker puts each estimate beside
the share's closing price of its ex-date, both per share as shares were counted
that day. One payment is believed when it is between 0.01% and 50% of that
price. Outside that, `stocker dividend list` marks it
`check this amount: it is unusually small for the share price` or
`... unusually large ...`, and it is **left out of the dividends received**
until you have looked: confirm it, with the amount as it stands or corrected,
or ignore it. `stocker holdings` says how many entries are waiting.

An example. A share closed at 2.50 on the ex-date of its dividend. A dividend of
0.02 a share is 0.8% of that: believed. One of 1.26 is more than half the
price: `check this amount`. One of 0.0002 is 0.008%: `check this amount`.

A dividend that cannot be checked is counted, not held back. That is so when
there is no closing price on the ex-date or in the week before it, when the dividend
is in another currency than the share and there is no rate for the day, and
when a split you entered by hand, corrected or ignored lies between that day
and the day the stored prices are adjusted through, since nothing then says
what the stored price is a price of.

### The setting: count dividends in gains

```bash
stocker settings count-dividends on
```

Off, as it is until you say otherwise, gains leave dividends out, and
`Dividends received` is a line of its own beside them. On, dividends are a
third part of the gain. The holding in pounds above, with £21.93 of dividends
received: off, it is `£220.00` in two parts and `Dividends received: £21.93`.
On, it is `£241.93`: £180.00 from the share price, £40.00 from exchange rates
and £21.93 from dividends. The dividends of a holding you still have count in
the gain since you bought, and those of one you sold all of in the gain from
shares you sold.

A reinvested dividend is two things: a dividend received, and an ordinary buy.

## "Left out"

A figure that cannot be worked out is never shown as zero. It is **left out**
of the totals, and a line under them names the holding and says why:

- no price could be had just now, or the price came in another currency than
  the share is stored in;
- no source had the exchange rate that was needed, for now or for the day of a
  trade;
- a source could not be asked just now (try again later);
- a sell is for more than was held at the time, which usually means a split is
  missing.

A total with something left out is the total of the rest. Dividend entries are
left out in the same way: for want of a rate, or because their amount needs
checking.

A rate is always asked for as the pair that is needed. stocker never turns the
opposite pair round, and never builds a rate from two others, because neither
gives the rate anyone traded at. So a rate that no source has is a figure left
out, not a figure guessed.

## Rounding

Every figure is worked out to 30 decimal places and rounded only when it is
shown. Quantities and prices are kept as typed, to as many as 18 decimal
places, which a coin can need; nothing is ever held as a floating-point number.
Sums, differences and products are kept whole, and only a division is rounded,
at the thirtieth place.

What is printed adds up as printed. The gain shown is the value shown less the
cost shown, and dividends counted in it are added as they are shown: a value of
100.006 and a cost of 50.004 are shown as 100.01 and 50.00, and the gain as
50.01, not as the 50.00 that 50.002 would round to. The percentage beside it is
worked out from the figures before they were rounded.

When a gain is shown with its parts, the parts are rounded together so that
they add up to the gain as printed. A gain of 15.01 made of 10.005 and 5.005
would round to parts of 10.00 and 5.00, a cent short. The cent goes to the
larger part: it is shown as 15.01, from 10.01 and 5.00.

## The daily sync

Once every 24 hours (`STOCKER_DAILY_SYNC_HOURS`) a running stocker fetches the
splits and dividends of everything you hold, watch, pin or have an alert on, works
the alert targets and the dividend estimates out again, and brings the stored
daily prices up to date. It records when it last started and last finished, so
a restart does not make it run again before the time is up, and a run that was
cut short is tried again no sooner than 30 minutes after it began. A share that
no source in use can answer for is skipped, not counted as a failure.
`stocker sync` does the same at once, whenever it was last done. Coins have no
splits and no dividends: only their prices are fetched.

## What can go wrong

These are known, and stated so that you can allow for them.

- **A split alert can still be false.** The check of the splits before an alert
  fires relies on the source listing the split by the day it takes effect. If
  the source lists it a day late, or if an earlier check that same day ran
  before the split was listed, an alert that waits for a fall can still fire on
  the split. If you know a split is coming, enter it with `stocker split add`
  once its day has begun, under the day it takes effect.
- **An alert typed on the day of a split, before the open, is not moved.** An
  alert is moved only by a split that takes effect after the day it was typed.
  One typed on the day itself counts as typed against the new prices, even if
  the exchange had not opened and the price you had in mind was the old one. An
  alert that waits for a fall can then fire at the open. Type the target in the
  new shares, or look at the alert again once the split has happened.
- **A split entered twice is refused or ignored only within 7 days.** A split
  you typed and the same split from a source, more than 7 days apart, both
  apply: the holding is multiplied twice and alert targets divided twice.
  `stocker trade list` shows what each trade is now, after splits: if that is
  too many shares, ignore one of the two with `stocker split ignore`.
- **A dividend 100 times too small is usually not caught.** A typical payment
  is a per cent or two of the share price. Stated 100 times too large it is
  over the 50% limit and is marked. Stated 100 times too small it reads about
  0.02%, which is above the 0.01% limit, and passes. Compare the estimates in
  `stocker dividend list` with what your broker paid.
- **An estimated cost is an estimate.** It uses the day's rate from a public
  source, not the rate your broker gave. Give `--paid-total` when you add a
  trade and the cost in that currency is exact.
- **`stocker sync` beside a running stocker is a second process.** Each keeps
  its own count of how often it has asked a source, so the two together can ask
  more often than the limits in [polling.md](polling.md) allow. Run it when you
  need it, not on a timer.
- **Some exchange calendars end soon, and two cannot be read.** With the
  version of the exchange_calendars library that stocker installs now, the
  calendars of Bombay, the National Stock Exchange of India, Singapore,
  Shanghai and Shenzhen end on 31 December 2026. After that day those exchanges
  read "opening hours unknown" until the library is upgraded. The calendars of
  Athens and Bucharest cannot be read at all. A dividend's ex-date and an
  alert's day are still worked out in the exchange's own time zone, which does
  not depend on the calendar.
- **On one day, the order of a sell and a buy is a guess.** No time of day is
  stored, so buys are taken first. With average cost, selling and buying back
  on one day can come out differently from what really happened.
