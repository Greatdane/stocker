# How stocker works out cost, gains, splits and dividends

This page says, in plain words and with a worked example each, how every money
figure of `stocker holdings`, `stocker trade list` and `stocker dividend list`
comes about, what the marks beside a figure mean, and where a figure can be
wrong. The pages in the browser show the same figures; what they add is in
"On the pages". "Alerts" says how an alert is judged and how its notification
is sent. The shares and the numbers in the examples are made up.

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
measured against tomorrow's shares at today's price. There is one short gap the
other way: from midnight at the exchange on the split's ex-date until the
exchange opens, the shares and the alert targets are on the new basis while
the price is still yesterday's. No alert fires on that price: it was not
made in that day's trading, and yesterday's close is more than an hour old by
then ("Session prices, and the open" below has both rules). But the pages
show the mixed basis until the open. The stock's own page says so, in its
position and in its alerts, until a price of that day has come: "split today.
Until a price from today arrives, the price shown is from before the split."
See "What can go wrong".

`stocker split restore` and `stocker split correct` keep to the same rule. Each
refuses to make a split apply within 7 days of another of the same ratio that
already applies, and names that one. If they really are two splits, say so, and
both apply:

```bash
stocker split restore XETR:ZZZE 2026-03-03 --two-splits
stocker split correct XETR:ZZZE 2026-03-05 3-for-1 --two-splits
```

Ignoring a split is never refused, and neither is correcting a split that
applies to the ratio it already has. On a stock's page the same refusal names
the other split and offers a button that says they are two splits.

A split that a source reported, and that changed something of yours (the
shares you held when it took effect, or the target of an alert), is announced
once: in the app, as a notice at the top of every page, and once to each
notifier you have saved, as an alert is sent. A notice that fails to reach a
notifier is tried again, as an alert's is: the app shows it all the while.
And as an alert's can, it can reach a notifier twice, when stocker stops
between sending it and writing down that it arrived ("Sending, and sending
again" below). The notice in the app is written once.
Each stored split is looked at once for this, by the sync that stored it or,
if stocker stopped before it got that far, by the next one. Each split is
looked at on its own: its notice in the app, the entries that wait for each
notifier and the mark that it was looked at are written together or not at
all. If one split cannot be looked at, because something goes wrong while it
is, nothing of it is written, the log says so, and the next sync looks at it
again. The other splits of the stock are announced all the same. So a trade from
before a split that you type in afterwards announces nothing. A split more
than 30 days old when it is looked at is not announced, and neither is one you
typed, corrected, ignored or restored yourself, since the page or the command
that did it said what changed.

### Alerts and splits

An alert's target is a price per share, so a split moves it. The target as you
typed it is kept, and the target in use is worked out from it each time the
splits change: the typed target, divided by every split that applies and took
effect after the day you typed it. An alert typed on the day of a split, or
after it, is taken to have been typed against the new prices and is not moved
by it. That is by the day at the share's exchange, whatever the hour: an alert
typed that morning before the exchange opened, with the old price in mind, is
not moved either. See "What can go wrong".

Changing an alert's target is typing it afresh: the day it was typed becomes
the day of the change, so a split from before the change no longer moves it.
Changing only its note, or what it does after it fires, leaves the target and
its day as they were.

Only a target that was typed as a price is moved. A percentage is never
scaled: not the percentage of an alert on a move within a day, and not the
percentage of one that follows your cost. The price such an alert waits for
follows the cost of one share, and that already counts the shares as they are
after the split.

An example. You typed an alert for when a share falls to 300.00. The next day
it splits 3 for 1. The target in use becomes 100.00, and 300.00 is kept as what
you typed. If you ignore that split, the target is 300.00 again. If you correct
it to 4 for 1, the target is 75.00. If, the day after the split, you change
the target to 120.00, it is 120.00 and stays so: the split came before the day
you typed it. Were that day not moved with the target, the split would divide
it once more, to 40.00.

A target that a split does not divide evenly is rounded to six decimal places,
and one above nothing never becomes less than 0.000001.

On the day a split takes effect the price falls to a fraction of what it was,
which would set off an alert that waits for a fall. So before an alert of any
kind on a share or a fund fires, stocker fetches its splits if it has not yet
done so that day at the share's exchange. Later that day it fetches them again
before a firing only when both of these are so: the price is more than 40%
away from the previous close, or the previous close is not known; and the
splits were last fetched more than 30 minutes ago
(`STOCKER_SPLIT_GUARD_MINUTES`). The target is moved first, and the alert
fires only if the price still meets it.

Before an alert that has fired and waits is armed again, stocker fetches the
splits every time, however lately it fetched them. A price from after a split
is far back across a target that is still counted in the old shares, and an
alert armed by it would fire a second time for one crossing. The fetch is the
one the daily sync makes for a stock: its splits and its dividends, which is
two requests or more, and when it finds a new split, or the stock split in the
last 7 days (`STOCKER_HISTORY_REFETCH_DAYS`), the stock's stored price history
is discarded, to be fetched again when it is next wanted. A fetch that gets
no answer about the splits discards nothing; the next fetch that gets one
discards it if the split is still that recent. The fetch is made once for a
stock in a check, however many of its alerts wait, and only in a check that
would arm a waiting alert again. For an alert on a target, that is a check
whose price is back across the target. For an alert on a move within a day it
is the first check with a price from a later day at the share's exchange than
the day it fired, so such an alert that keeps alerting has the fetch made on
each day after one it fired on. An alert is armed again once for each time it
fires. A coin, an index and a currency do not split, and nothing is fetched
for them.

An alert for a rise to 300.00 that keeps alerting, with a margin of 2%, has
fired and waits: it is armed again at or below 300 × 0.98 = 294.00. The
splits are fetched at 14:40 and there is none. Then a 3-for-1 takes effect.
At 14:50 the price is 99.00, which is below 294.00. The splits are fetched
first: the target becomes 300 ÷ 3 = 100.00, armed again at or below 98.00,
and 99.00 is above that, so the alert still waits. A price of 97.99 arms it.

What happens when the splits cannot be fetched is under "The split check's
hour" below.

## Alerts

An alert waits for one of four things: the price rising to a target, the
price falling to a target, the price moving by a percentage within a day, or
the price rising or falling to a target that is a percentage away from what
your shares cost. A running stocker checks them every 120 seconds
(`STOCKER_ALERT_INTERVAL_SECONDS`). A target is met by a price at it or past
it: at or above for a rise, at or below for a fall. An alert that fires is
written into the app, under the bell and in the notification log, and is then
sent to each place you have saved.

### How far, and which is nearest

For a target that is a price, the distance is the target less the price, and
the percentage beside it is that distance as a part of the price, not of the
target. An alert for a rise to €76.00 while the price is €69.36: 76.00 − 69.36
= 6.64, and 6.64 ÷ 69.36 = 9.57%. Every page writes it `€6.64 away (9.57%)`.

For a move within a day, what is shown is how much of the move has happened.
The move is the price against the previous close, and a fall counts as a rise
does. An alert for 5%: with a previous close of 100.00 and a price of 101.80
the move is 1.8%, shown as `moved 1.8% of 5% today`. With a previous close of
50.00 and a price of 47.75 the move is −4.5%, shown as `moved 4.5% of 5%
today`. When the price is from another day (a weekend, before the open), the
sentence names that day instead of "today". With no previous close there is
nothing to measure from, and the alert says so and does not fire.

Lists of alerts are sorted by one number, the smallest first. For a price
target it is the distance as a part of the price: 0.0957 above. For a move
within a day it is the part of the threshold not yet reached: 1 − 1.8 ÷ 5 =
0.64 for the first, 1 − 4.5 ÷ 5 = 0.10 for the second. An alert that has
reached its target counts 0, and one with no price comes last. So the order
of those four is: the one that has reached its target, the €76.00 one
(0.0957), the second mover (0.10), the first mover (0.64), and last one with
no price. The Alerts page lists the alerts that are switched on this way, and
"Alerts closest to firing" on the dashboard likewise. An alert that has fired
and waits before it can fire again is left out of "Alerts closest to firing",
since it cannot fire as it is. There, a distance measured from a price more
than an hour old says when that price is from. "Fired recently" keeps the
firings of an alert you have since deleted.

### Keep alerting

An alert either stops after it fires once, and then reads "Fired" until you
switch it back on, or keeps alerting. One that keeps alerting waits after each
firing for two things, and fires again only when both have happened and its
target is met:

- the price has gone back across the target by a margin, a percentage of the
  target. That arms it again, and can happen at any time after the firing;
- a number of minutes, the cooldown, has passed since it last fired: since its
  last notification was written.

Both are 2% and 60 minutes unless you say otherwise: in the form, for that
alert, or for every new alert under "New alerts" on the Settings page or with
`stocker settings alert-defaults`. What is set there is what the form for a new
alert starts with, and changes no alert you already have.

For a rise to 400.00 with a margin of 2%, the alert is armed again by a price
at or below 400 × (1 − 0.02) = 392.00. For a fall to 300.00 it is a price at or
above 300 × (1 + 0.02) = 306.00.

An example, for the rise to 400.00 with a cooldown of 60 minutes:

| Time | Price | What happens |
|---|---|---|
| 14:45 | 401.00 | It fires. |
| 14:47 | 395.00 | Nothing: 395.00 is not down to 392.00. |
| 14:49 | 405.00 | Nothing: it is still waiting to be armed. |
| 14:51 | 391.99 | It is armed again. |
| 14:53 | 402.00 | Nothing: it fired 8 minutes ago, and the cooldown is 60. |
| 15:45 | 402.00 | It fires again: 60 minutes have passed. |

An alert that one check arms can fire at the next check at the earliest, never
in the same one. Pausing an alert and resuming it does not arm it: one that
was waiting for the price to go back still waits. Switching a fired alert back
on does arm it.

An alert on a move within a day that keeps alerting fires at most once a day,
by the day at the share's exchange, or in UTC for a coin. The margin does not
apply to it: what it measures from, the previous close, changes once a day,
and the first price of a later day arms it again. The day it fired on is the
day its price was made on: a coin's price from 23:59:50 UTC that is first
checked ten seconds into the next day fires for the day that has ended, and
the first price of the new day arms the alert for the new day's own move. The
cooldown still counts from the notification, not from the time of the price.

### An alert that follows your cost

With "Follow my cost if I buy or sell more" the target is a percentage above
or below what one of your shares cost: the cost of the shares you hold,
divided by how many they are, as shares are counted today and in the share's
own currency. It is the cost per share the pages show, in one portfolio or in
all of them together, as you choose.

You buy 20 shares at €50.00 and ask to be told 20% above your cost. The cost
is 1,000.00 ÷ 20 = 50.00 a share, and the target 50.00 × 1.20 = €60.00. You buy
20 more at €70.00: the cost is (1,000.00 + 1,400.00) ÷ 40 = 60.00 a share, and
the target moves to 60.00 × 1.20 = €72.00. An alert for 10% below that cost
would wait for 60.00 × 0.90 = €54.00. Had the two buys been in two portfolios,
an alert that follows the first alone would wait for 50.00 × 1.20 = €60.00,
and one that follows the second alone for 70.00 × 1.20 = €84.00.

The target is stored, and never trusted for long: it is worked out again
after every trade, every change to a split and every change of how a
portfolio works out cost, and at the start of every check, before any alert is
judged. It is rounded to six decimal places. When nothing is held where the
alert looks, or the cost cannot be worked out, there is no target: the alert
says "No cost to follow just now", and does not fire on the target it had
before. An alert that follows the cost in one portfolio is deleted with that
portfolio.

A target that moves arms nothing. An alert that has fired and waits for the
price to go back still waits, now for a price back across its new target by
the margin. A split moves the cost of a share and its price together: 20% above
a cost of 50.00 is 60.00, and after a 2-for-1 split it is 30.00, which a price
of 30.50 meets as 61.00 met 60.00. That is the same firing, not a second one.

### A target for a share quoted in pence

A target is typed in the currency itself, as a trade's price is: `0.80` for
80p. It is shown in pence, as the share is quoted. A target that looks typed
in pence is asked about before anything is stored, by the rule of the trade
form: asked when twice the target is at least a hundred times the latest
price. With the share at £0.742, a hundred times the price is 74.2. A target
typed as `80` is asked about, since 80 × 2 = 160 is at least 74.2: "Did you
mean £0.80?". `0.80` is not asked about (1.6 is less than 74.2), `37.1` is
(74.2 is at least 74.2) and `37` is not (74 is less than 74.2).

Stored as £0.80 beside a price of 74.2p: 0.80 − 0.742 = 0.058, and 0.058 ÷
0.742 = 7.82%. The target reads `80p` and the distance `5.8p away (7.82%)`.

### Session prices, and the open

An alert is judged only on a price made in regular trading: one whose own time
falls while the share's exchange was open, or no more than 10 minutes after it
closed, which lets in the closing price. It is the time the source gives the
price that counts, not the time stocker fetched it. And a price more than 60
minutes old never fires an alert, whenever it was made.

New York trades from 14:30 to 21:00 UTC on 4 March 2026. A price made at
14:29:59 fires nothing. One made at 14:30:00 can. So can one made at 21:00:00
or at 21:10:00, and one made at 21:10:01 cannot. An exchange that closes in
the middle of the day is closed for that stretch too, the 10 minutes after its
morning apart.

Where the hours are not known (the exchange has no calendar, its calendar has
ended, or it cannot be read), and for a coin, a fund and anything else with no
exchange, there is no session to ask about: an alert is judged on any price no
more than 60 minutes old.

"Open" is the regular session, in the United States too. Since 6 December
2026, Nasdaq, NYSE Arca, Cboe EDGX, MEMX and 24X also trade overnight, from
21:00 to 04:00 Eastern Time, on the five nights from Sunday evening to Friday
morning. The regular session, from 09:30 to 16:00 Eastern Time, and the
official close are unchanged, and an alert is judged on the regular session as
before. When this was written (December 2026), Yahoo Finance had no overnight
prices, so overnight moves do not reach stocker.

A price can pass a target while the exchange is shut. The message then says
"opened at" in place of "rose to" or "fell to", when all of these are so: the
price was made no more than 10 minutes after the exchange first opened that
day; the previous close had not met the target; you typed the target before
that open; and no split takes effect that day. You typed a rise to 400.00 the
evening before, the previous close is 395.00, and the first price stocker sees
is 412.00, made at 14:31: "ZZZU opened at US$412.00, past your US$400.00
target." The same price made at 14:45, 15 minutes after the open, or with a
previous close of 401.00, reads "ZZZU rose to US$412.00, at or above your
target of US$400.00." Where the hours are not known, no message says "opened
at".

### A move within a day on the day of a split

On the day a split takes effect, nothing says whether the source's previous
close is still on the old share basis. So it is read both ways, as given and
scaled by that day's splits, and one of the two readings is the close the move
is measured from, so that a split alone is not read as a move.

Which one is told by the daily close stocker has stored for the session before
that day, brought to the shares of today: the reading nearer to it is the one,
if it is no further than a tenth of that close from it. The two are the close
of one session, so they should all but agree. An older stored close is not
used, since the price may have gone anywhere since, and neither is one that is
far from both readings. A 2 for 1, and the stored close of the session before
is 200.00, which is 100.00 for a share of today. The source gives a previous close of 100.00 and a price of
60.00. The readings are 100.00 and 100 ÷ 2 = 50.00; 100.00 is the nearer, and
the move is (60 − 100) ÷ 100 = −40%. Had the source given 200.00, the readings
would be 200.00 and 100.00, and the move −40% again.

With no such close stored for the stock, where the exchange's hours are not
known, and for a price that was made before that day began at the exchange,
the reading that gives the smaller move is the one, and then a split alone is
never a move. An alert for 5%, on the day of a 3 for 1. The source gives a
previous close of 300.00, which is on the old basis, and a price of 104.00. As
given, the move is (104 − 300) ÷ 300 = −65.33%. With the previous close scaled
to 300 ÷ 3 = 100.00 it is (104 − 100) ÷ 100 = 4%. The smaller is 4%, which is
under 5%: nothing fires. At a price of 106.00 the two readings are −64.67% and
6%: the alert fires, and says the share is up 6%. Had the source already given
100.00 as the previous close, the readings would be 6% and, against 100 ÷ 3 =
33.33, 218%: it fires, and says 6% again. Read this way a move is never shown
larger than it was, but a real move about as large as the split itself is
misread, and can change direction: with no stored close, the fall of 40%
above, from a previous close the source had already scaled, would read as a
rise of 20%.

Two cases are left in which a split alone can read as a move, and an alert on
a move within a day can fire on it. One is a source that says its daily prices
have the day's split worked in when they have not, while it also gives a
previous close that is still on the old basis. The stored close then agrees
with the wrong reading. It takes a source that is behind in both places at
once: on a 2 for 1 with a previous close of 200.00 and a price of 100.00 the
move reads about −50%, measured from 200.00. The other is a source that works
a split into its daily prices before the ex-date, without saying so. The
previous close it gives, already scaled, is right. Only the stored history is
wrong: stocker works the split into the stored close a second time, and that
close then agrees with the wrong reading. On a 2 for 1 with a previous close
of 100.00 and a price of 100.00 the move reads about +100%, measured from
50.00.

### The split check's hour

When the splits cannot be fetched before an alert fires (the source is down,
or refusing requests), the alert is held back and the next check asks again.
It is not held for ever: an alert that never fires is the worse failure. Once
it has been held for 60 minutes (`STOCKER_SPLIT_GUARD_HOLD_MINUTES`), counted
from the first time it was held, it fires on the price alone and its message
adds: "Its splits could not be checked first, so a split may be behind this."

An alert first held at 14:40 is still held at 15:38, which is 58 minutes. At
15:40 it is 60, and the alert fires, with that sentence.

That is for an alert that is due to fire. An alert that has fired and waits is
not armed again on the price alone, not after the 60 minutes either: armed
wrongly, it would fire a second time. It waits for as long as its splits
cannot be fetched, each check asks again, and the first check that has them
arms it if the price is still back across its target. How often the source is
really asked in that time is for the source's own limits and waiting times to
say. The log says once that the splits could not be fetched.

The count is of being held without a break. It starts again when a check has a
price for the stock and no alert is due on it, when the stock's alerts were
last held more than ten minutes and more than three checks ago, as after a
night, and when stocker is restarted, since the count is kept in memory only.
It is one count for a stock, whichever of its alerts was held. When
no source in use has the stock's splits at all, waiting changes nothing, and
the alert fires on the price alone at once.

### Sending, and sending again

When an alert fires, one step marks it as fired, writes its notification
into the app, and writes one entry for each place it is to be sent to. Sending comes
after that and cannot undo or repeat the firing, and no check waits for a
place that is slow to answer.

A send that fails, or takes longer than 30 seconds
(`STOCKER_NOTIFY_TIMEOUT_SECONDS`), is tried again 1, 5, 30, 120 and 360
minutes after the try before it, each within a minute or so of its time, and
is then given up. For a firing at 14:40 whose every try fails, the tries are
at 14:40, 14:41, 14:46, 15:16, 17:16 and 23:16: six of them, the last 1 + 5 +
30 + 120 + 360 = 516 minutes, or 8 hours 36 minutes, after the first. The
notification log says of each place what came of it: delivered, failed and
when it will be tried again, or not delivered after six tries. A place you
have deleted or switched off meanwhile is given up at once.

Sending is at least once. stocker counts a try before it makes it and writes
down that it arrived afterwards, so if stocker stops between the two, the
same notification is sent again when it is next due. Nothing is ever written
into the app twice, and no alert fires twice for it. Notifications are sent
only by a running stocker whose scheduler is on.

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

## Bringing trades in

Trades can come from a file as well as from the form: a CSV file of trades, on
the import page (`/import`) or with `stocker trade import`, and a JSON export
that stocker wrote, brought into a stocker with nothing in it. Neither changes
how any figure is worked out. This is what each does to your trades, your
splits and your alerts.

### A CSV file of trades

**A row is judged as a typed trade is.** Every rule a trade typed into the form
is held to holds for a row, and a sell for more shares than were held on its
day is refused, as it is when you type it. The rows are judged in the order of
their days, not of the file: by day, a day's sells last, and otherwise as the
file has them. So a file that lists the newest trade first, as many brokers
write it, comes in as one that lists the oldest first does, and a sell listed
before the buy of the same day that covers it comes in too. Of two buys on
one day, the one the file has first is the one sold first. A row that is
refused is left out, named by its line with the reason, and the rest come in.
A refused row covers no later sell.

An example. A file has three rows of ZZZE: buy 20 at €50.00 on 5 January, buy
20 at €70.00 on 2 February, sell 10 at €80.00 on 2 March, with no fees.

| | First in, first out | Average cost |
|---|---|---|
| The sell took | 10 of those bought at 50.00: cost 500.00 | 10 at 2,400.00 ÷ 40 = 60.00: cost 600.00 |
| Still held | 30 shares, cost 10 × 50.00 + 20 × 70.00 = **€1,900.00** | 30 shares, cost 30 × 60.00 = **€1,800.00** |
| From shares you sold | (80.00 − 50.00) × 10 = **€300.00** | (80.00 − 60.00) × 10 = **€200.00** |

With a fourth row, sell 50 on 3 March, that row is refused, since 30 are held
that day, and the three come in. The result is the same when the file has its
rows in the order sell, buy, buy.

**What is shown is what is written.** The rows are first shown with what would
become of each, and nothing is written. Bringing them in then writes every row
shown as added, together, or none. If something changed in between so that
any row would now fare differently (a trade typed in another tab, the same
file sent twice), nothing is written, and what would come in now is shown.

**A row equal to a stored trade is left out.** Two trades are equal when their
portfolio, stock, side, day, quantity and price are. Such a row is counted as
already there and not written, so the same file brought in twice adds nothing
the second time. Equal rows are counted one against one. With "buy 20 at 50.00
on 5 January" stored and the three rows above in the file, 2 rows are added
and 1 is already there. With that trade stored and a file that has that row
twice, 2 − 1 = 1 row is added: two equal buys on one day do happen. The fees,
what was paid and the note do not count in this. Where a row that is left out
says something else of them than the stored trade does, that is said beside
it, and the stored trade stays as it is: change it on the Holdings page. Of
two equal rows against one stored trade, the one left out is the one that
agrees with the stored trade in everything, so the fees and the note of the
other are what comes in.

**How dates and numbers are written is asked, never assumed.** `04/03/2026` is
4 March with the day first and 3 April with the month first. `1,234` is 1234
when a point is the decimal sign and 1.234 when a comma is. Where the cells of
a file can be read one way only (a file that also has `13/03/2026` can only
be day first), that way is chosen for you. Where they cannot, you are asked,
and nothing is judged until you answer.

**Pounds or pence is asked too.** The price of a share quoted in pence may be
written in pounds or in pence, and nothing in a file says which. For a cell of
`74.2` and 20 shares: told "pence", the price stored is 74.2 ÷ 100 = £0.742 and
the cost 20 × 0.742 = £14.84; told "pounds", the price stored is £74.20 and the
cost £1,484.00. Only the price is divided: fees and what was paid are taken as
written. A file with exactly the columns of stocker's own CSV of trades is not
asked, since stocker writes every price in pounds.

**The stock is never guessed.** A row names its stock with its exchange, as
`XLON:VOD`, or as a ticker with the exchange in a column of its own, or as a
bare ticker that exactly one stored stock has. Nothing is taken from a search:
the wrong stock would be a wrong number in every total.

**What follows a trade is done once for a stock, not once for a row.** Before
the rows are judged, the splits of each stock in the file are fetched, unless
they were in the last 30 minutes (`STOCKER_SPLIT_GUARD_MINUTES`): a sell of
shares that a split made is covered only once the split is stored. That fetch
is a sync of the stock like any other: it stores its splits and dividends,
moves the alert targets a new split moves, and announces such a split. It is
made when the rows are shown, so also when you then bring nothing in. If the
splits cannot be fetched, the rows are judged on the splits already stored,
and the stock is named with the warning that its rows may come out differently
once they are fetched. After the rows are written, the dividend estimates of
each stock are brought into line with its trades, and the targets of the
alerts that follow its cost are worked out again. For the three rows above
that is one fetch of splits, one pass over the dividends and one over the
targets; for 5 rows over two stocks it is two of each.

Then the past exchange rates the new trades need, to be shown in your display
currency, are fetched: each pair and day once, 4 at a time. Three trades of a
share priced and paid for in US dollars, on 5 January, 5 January and 2
February, shown in pounds, need 2 rates: dollars to pounds on each of the two
days. Shown in dollars they need none. A rate that could not be fetched then
is fetched when a page next needs it.

The import page answers as soon as the rows are written, and what comes after
is done behind it: a followed target is right a moment later, and by the next
check of the alerts at the latest. The command waits for it all.

**Bringing trades in fires no alert and arms none.** It writes nothing of an
alert but what a typed trade also moves: a target typed as a price, when the
fetch finds a new split, and a target that follows your cost. An alert 20%
above your cost of ZZZE, in all portfolios, with nothing held says "No cost to
follow just now". After the three rows above its target is 1,900.00 ÷ 30 ×
1.20 = €76.00 where the portfolio is first in, first out, and 60.00 × 1.20 =
€72.00 where it is average cost. It was armed before and is armed after; had
it fired and been waiting, it would still wait. Whether it fires is for the
next check of the alerts, on a price, as ever.

### A JSON export

A JSON export holds what you made and set, every amount as text, digit for
digit: a quantity of 0.000000000000000001 and a price of 13.333333 come back as
exactly those. It is brought in only into a stocker that has no portfolio,
trade, watchlist, pinned stock or alert, and whole or not at all: one thing in
it that is refused refuses the file, and says where. Putting two sets of
trades together cannot be told from doubling them, so it is not tried. The
settings in the file take the place of the ones set here.

Its trades are judged as typed trades are. Its splits come in with them, so
that the holdings are the ones that were exported. A split already stored
here for one of its stocks, and in the file under the same day with the same
ratio, is one split when both apply or both are ignored. The whole file is
refused, naming the split, when the two have the same day and different
ratios, when one applies and the other is ignored, or when a split of the
file is within 7 days of a stored one of the same ratio that applies: set the
split the same way here, or start from an empty stocker. A stored split that
the file lacks stays, and the file's sells are judged with it.

**Every alert comes in paused**, whatever it was, so nothing fires because a
file was brought in: you switch on the ones you still want. Its target, the
target as you typed it and the day you typed it come with it, so ignoring a
split afterwards moves the target back as it would have where the file was
made. Bringing a file in arms nothing: an alert that had fired and was waiting
for the price to go back still waits once you switch it on. An alert that had
fired once and stopped comes in paused like the rest, and waits for its target
again when you switch it on.

A saved place for notifications comes in only from a file made with the
addresses in it. If this stocker has a saved place already, the file's come in
switched off: two places that reach the same phone would send every alert
twice. A key of a data source that is saved here is kept, and the file's for
that source is left out.

Reading and writing the file asks no source for anything. Once it is in, the
targets that follow a cost are worked out again, and then, as after a CSV, the
dividend estimates are brought into line and the past exchange rates are
fetched behind the page.

Export it again from the new stocker and the file is the first one, but for
when it was written, the status of each alert, which is now paused, and any
saved place whose address the first file did not hold. Where the new stocker
had a saved place of its own before the file came in, the file's places are
switched off in the second file, and its own are in it too. Where it had a
saved key for a data source, the second file has that key, when keys are
asked for, and not the first file's.

## On the pages

The pages in the browser show the figures of `stocker holdings`, worked out by
the same code, with the same marks: `estimated`, `a recent day's rate, not
final`, `check this amount` and the sentences of what is left out. What is
printed adds up as printed on every page, as in "Rounding": the value shown
less the cost shown is the gain shown. A figure that cannot be worked out is
left out and said to be, never shown as zero. The pages also show some figures
the command does not, and they are these.

A time on a page that says when something happened here is in the time zone
chosen under "Look and times" on the Settings page, UTC until one is, and names
it: when an alert fired, a notification under the bell or in the notification
log, when an access token was last used. An alert that fired at 14:40 UTC on 4
March 2026 reads 15:40 in Berlin and 23:40 in Tokyo, and 09:40 in New York,
where summer time began four days later. One that fired at 23:30 UTC that day
reads 08:30 on 5 March in Tokyo. The time a price is from can be in its
exchange's own time, and says so. The words of a notification are kept as they
were sent, with the time of their price in UTC, and the API gives every time
in UTC.

### Today

Beside the gain since you bought, the totals, each portfolio and each holding
show **Today**: what the move of the share price since the previous close did
to what you hold. For one holding it is the shares held, times the price now
less the previous close, at the exchange rate now:

| | |
|---|---|
| The euro share above | 20 × (€60.00 − €59.40) × 0.90 = £10.80 |
| Its percentage | £10.80 of the £1,069.20 it was worth at the previous close: 1.01% |

The previous close is the one the price's source gives with the price. Only the
share price moves Today: the day's movement of the exchange rate is not in it.
It carries no mark, since no rate of a trade's day is in it.

Today is the Today of the holdings that are in the gain since you bought, and
of no others. A holding whose price came with no previous close is left out of
Today alone, and a line under it names that holding. A coin's previous close
is the one its source gives; CoinGecko gives none, so a coin priced by
CoinGecko is always left out of Today and named.

On the day a split takes effect Today is measured across the split, as an
alert on a move within a day measures it (see "A move within a day on the day
of a split"): the previous close is read as given and scaled by that day's
splits, and the reading nearer the daily close stored for the session before
is the one it is measured from. You hold 10 shares, a 2 for 1 takes effect, and the source
still gives a previous close of 200.00 beside a price of 101.00: Today is
20 × (101.00 − 100.00) = 20.00, 1% up, not a fall of half. The change beside a
price, on the watchlists, the dashboard, the holdings and the stock's own
page, is measured the same way, and the previous close among the key figures
and on the one-day chart is the one it is measured from. With no such close
stored for the stock the smaller of the two moves is shown, and a move about
as large as the split itself can then be misread, as that section says. From
midnight at the exchange until it opens on that day, the price is still
yesterday's while the shares are today's, so Today in money is on the mixed
basis that "Splits" describes: "the pages show the mixed basis until the open".

### Worth something, with no gain

A holding can have a price and an exchange rate for now but no rate for the
day of one of its trades, so that its cost in the currency shown, and its
gain, cannot be worked out. Its value can, from the price and today's rate
alone, and the pages show its value alone, on its own row and its own page.
It stays out of the totals, as it does in `stocker holdings`, so that the
value printed less the cost printed is still the gain printed. The line under
the totals that names it says what it is worth: "It is worth £1,080.00 at
today's price, which is not in the total."

### A price per share

Every price per share on the pages is cut for reading the same way: a price,
the price before the open or after the close, a close on the chart, a cost per
share, an alert's target and how far the price is from it, and a day's change.
It is shown to the currency's decimals and two more, and never fewer than four,
when it is 1 or more, and to six significant digits when it is less: the
13.333… of "Splits" above shows as `US$13.3333` on the chart's line, in the
list of alerts and on the stock's page alike, a price of 2,845.5 yen as
`JP¥2,845.5` and never rounded to 2,846, and £20 as `£20.00`. Zeros at the end
beyond the currency's decimals are dropped. So one price is one string on
every page. A cost per share is also held in full: the full figure, to 18
decimal places, is in the cell's tooltip, and it is the full figure, never the
cut one, that every total is worked out from. A trade's price is shown in full,
as it was typed.

How far a price is from an alert's target is a difference of two prices, and
is written the same way, with the part of the price it is: `€6.64 away
(9.57%)`. Once the price is at the target or past it, the way the alert waits
for it (at or above for one that waits for a rise, at or below for a fall),
the dashboard, the stock's page, the watchlists and the pinned stocks all say
`Target reached` instead, and an alert that has reached its target counts as
the nearest to firing. It is the test an alert fires by; an active alert
still fires only on a price it can be judged on, which "Session prices, and
the open" describes.

### Weights and the allocation

The weight of each holding, and the allocation by market or by currency, are
each a share of the value of the holdings in the total. They
are rounded together, to one decimal place, by largest remainder, so that they
add up to 100% as printed: each share is rounded down to a tenth, and the
tenths still missing go one at a time to the shares that lost most in the
rounding. Three holdings worth £1,080.00, £1,300.00 and £900.00 are 32.926…%, 39.634…% and 27.439…%. Rounded down they come to
99.9%, and the tenth goes to the third, which lost most: 32.9%, 39.6% and
27.5%. A holding left out of the totals has no weight.

### Shares quoted in pence

Some markets quote a share in a smaller unit than its currency: London in
pence, Johannesburg in cents. Every price per share of such a share is shown
as its market quotes it, and every total stays in the currency itself. A share
whose price is £0.742 is `74.2p`, with `£0.742` beside it; in another display
currency the second figure is that currency's, after `≈`. Its day's change, its
key figures, a trade's price, a cost per share, a dividend per share received
in pounds and an alert's target and distance are in pence too. Its cost, its
value, its gains, its dividends received and its market value are in pounds:
2,500 of the shares above are worth `£1,855.00`, not 185,500p.

The trade form takes the price in the currency itself, as every trade is
stored: £0.742, not 74.2. A price that looks typed in pence (at least half of a
hundred times the share's close on the trade's day, or its latest price when
no close of that day is stored) is asked about before anything is stored:
"Did you mean £0.742?", with a button for each answer. Only a share quoted in a
smaller unit is asked about.

### Key figures

A stock's page shows its key figures beside its price. They are worked out
from the stored daily prices, and from nothing a source has not given:

- the open, the previous close and the day's range. While the market is open,
  and after it closes until the day's whole prices are stored, the range is
  widened by the price shown and the volume is left out. The range is called
  today's only when it is of today at the exchange; otherwise it, and the open,
  name their day;
- the range of the last 365 days, today included;
- the **trailing dividend yield**: every dividend with an ex-date in the last
  365 days, today included, as one share held today received it, over the
  price now. It is worked out from the stored dividends, not taken from a
  source. Each dividend is first checked against its ex-date's close, as in
  "Check this amount", and with any that does not pass there is no yield.
  It leaves out a dividend not yet stored, a special dividend is counted like
  any other, and a company that has changed how often it pays shows a year
  that is not typical.

The **market value and price to earnings** are the source's own figures, with
the day they are from and the source's name under them, and are not worked out
by stocker. They are asked for at most once a day for each stock, when its page
is opened (`STOCKER_FUNDAMENTALS_REFRESH_HOURS`), and the page never waits for
them. A pence share's market value is in pounds. A market value more than ten
times away from the price times the number of shares in the same answer is
left out.

### The chart

The chart is drawn as shares are counted today. Until the stored prices are
fetched again after a split, the bars are divided by the split, so that the
whole chart is on today's basis. The lines of your cost and your alerts are
your own figures, as they apply today.

### Dividends received

"Counted in the gains above" is said under the dividends received only when
every one of them is in a gain line that is shown. When some are not (those of
a hidden "From shares you sold" line, or of a holding that is left out) the
line says how much is: "£20.00 of it counted in the gains above".

### The markets row

The row of markets at the top of every page uses short city names for the
exchanges ("New York", "Tokyo"), and says whether each is open. It is no money
figure, and is here only so that the names it uses are not taken for a
different exchange.

## What can go wrong

These are known, and stated so that you can allow for them.

- **A split alert can still be false.** The check of the splits before an alert
  fires relies on the source listing the split by the day it takes effect. If
  the source lists it a day late, or if an earlier check that same day ran
  before the split was listed, an alert that waits for a fall can still fire on
  the split. If you know a split is coming, enter it with `stocker split add`
  once its day has begun, under the day it takes effect. The same goes for an
  alert that was held for an hour because its splits could not be fetched: it
  fires on the price alone, and its message says so.
- **An alert typed on the day of a split, before the open, is not moved.** An
  alert is moved only by a split that takes effect after the day it was typed.
  One typed on the day itself counts as typed against the new prices, even if
  the exchange had not opened and the price you had in mind was the old one. An
  alert that waits for a fall can then fire at the open. Type the target in the
  new shares, or look at the alert again once the split has happened.
- **From midnight to the open on the day of a split, the pages mix two
  bases.** A split counts from midnight at the exchange on the day it takes
  effect, and the exchange opens hours later. Until a price of that day
  arrives, your shares and your alert targets are in the new shares and the
  price is still the old one, so the value shown for that holding is out by
  the split's ratio, and its gain is wrong with it. The stock's own page says "split today.
  Until a price from today arrives, the price shown is from before the
  split."; the dashboard and the Holdings page do not. No alert fires in those
  hours where the exchange's hours are known. Where they are not known, only
  the rule that a price more than 60 minutes old fires nothing stands in the
  way.
- **"Opened at" names the first price stocker saw, not the official opening
  price.** No source in use says what a share opened at. The price in the
  message is the first one a check saw that was made in the first 10 minutes
  of the day's trading, which can be minutes after the open and, with a
  delayed source, is the delayed price. When the first price stocker sees was
  made later than that, the message says "rose to" or "fell to" though the
  target was passed while the exchange was shut.
- **An alert is not judged on a price made outside its exchange's hours.** A
  move before the open or after the close fires nothing, apart from the 10
  minutes after the close. If the price has come back by the time the exchange
  opens, you are not told that it was ever past your target. The hours are
  those of the exchange's calendar: a closure the calendar does not know, or
  hours it has wrong, are not allowed for.
- **A notification can arrive twice, or not at all.** Twice when stocker
  stops between a send and the note that it arrived. Not at all when the place
  fails six times over 8 hours 36 minutes, or stocker is not running for that
  long: it is then given up. The app has every notification whatever became of
  its sending, and the notification log says what did.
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
- **Some exchange calendars end soon.** With the version of the
  exchange_calendars library that stocker installs now (4.13.4), the
  calendars of Bombay, the National Stock Exchange of India, Singapore,
  Shanghai and Shenzhen end on 31 December 2026. After that day those exchanges
  read "opening hours unknown" until the library is upgraded. A dividend's
  ex-date and an alert's day are still worked out in the exchange's own time
  zone, which does not depend on the calendar.
- **A CSV file read the wrong way gives wrong trades.** `1,234` read with a
  comma as the decimal sign is 1.234 shares, and `04/03/2026` read with the
  month first is 3 April. stocker asks whenever a file can be read two ways,
  and then believes the answer: a file whose days are all 12 or less, said to
  be month first when it is day first, comes in with its dates wrong and
  nothing refused, unless a sell then has no shares to cover it. The same goes
  for pounds and pence, where a wrong answer is a price a hundred times out.
  Read the dates, quantities and prices of the rows that are shown before you
  bring them in.
- **A backup with secrets needs the same `STOCKER_SECRET_KEY`.** The saved
  places and keys in a backup are as stocker stores them: encrypted with
  `STOCKER_SECRET_KEY` when that is set. Restored into a stocker started with
  another key, or with none, they cannot be read, and each has to be deleted
  and typed again. Everything else in the backup is as it was. A JSON export
  made with addresses and keys is the opposite: they are in it as you typed
  them, whether a key is set or not, and anyone who has the file can read
  them.
- **On one day, the order of a sell and a buy is a guess.** No time of day is
  stored, so buys are taken first. With average cost, selling and buying back
  on one day can come out differently from what really happened.
