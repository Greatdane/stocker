# How often stocker asks, and what the reliability test changes

stocker asks Yahoo Finance for prices without an agreement with Yahoo, so it
asks seldom and stays away when Yahoo refuses. How seldom is set by a handful
of numbers, and every one of them can be changed without touching the code.
This page lists them, and says what to change, if anything, when the week-long
reliability test (the "soak test") has finished.

## What the test measured, and what stocker sends

The soak test is a small script kept outside this repository. Every 120
seconds it asks Yahoo for five days of daily prices for 30 symbols, straight
from the machine that will run stocker, and writes down whether each one came
back. It asks through the yfinance library's bulk download, which sends one
price-history request for each symbol, and it asks again, one symbol at a
time, for any that came back empty. That is at least 30 requests in every
cycle. stocker does not ask that way. To check alerts it sends one request
that names up to 50 symbols at once (a "batched" request), every 120 seconds:
about a thirtieth of the test's request rate for the same number of symbols.
So the test is a cautious one. If Yahoo put up with the test from this
machine's address, it should put up with stocker, which asks for far less.

Be clear about what the test does **not** show:

- It never made the batched request that stocker's alert check uses. That
  request goes to a different part of Yahoo's service, through a part of
  yfinance that is not meant for outside use. The evidence for it is
  stocker's own: the state shown by `stocker providers`, and the log.
- The requests it did make are the kind stocker uses for price history, for
  splits and dividends, and for prices when the batched request stops
  working (see "When the batched request stops working" below). For those
  the test is direct evidence.
- It says nothing about the other sources (Frankfurter, the Currency API,
  ExchangeRate-API, Finnhub, CoinGecko). It asked none of them.
- It covers only the hours it ran. A run that was stopped at weekends has
  not seen a weekend, when only crypto and currency prices move.

## What the test writes down, and what its report says

`soak.csv` holds no prices, only these columns:
`ts_utc,symbol,ok,latency_ms,error_class`.

`python soak.py report --in soak.csv` prints, in this order:

1. the total number of polls and the percentage that failed (one poll is one
   symbol in one cycle);
2. the percentage that failed for each symbol, worst first;
3. the number of cycles and the usual time between them;
4. the longest all-symbol outage: the longest run of cycles in which every
   symbol failed, with its start (in UTC) and its length;
5. gaps in the data: stretches with no rows at all, which mean the script was
   not running;
6. the number of failures for each `error_class`.

The error classes:

| `error_class` | What happened |
|---|---|
| `YFRateLimitError` | Yahoo refused the request for asking too often. |
| `NoData` | Yahoo answered, but without a price. |
| `BatchDeadline` | The bulk request did not come back within 60 seconds. |
| `SymbolDeadline` | A request for one symbol did not come back within 30 seconds, or was not sent because an earlier one was still stuck. |
| `BatchStillHung` | The request that missed its deadline was still stuck a cycle later, so nothing new was sent. |
| any other name | The name of the Python error that was raised. Names with `Connection`, `Timeout` or `SSL` in them are network trouble. |
| `Unknown` | A failure the script recorded without a reason. |

The pass mark, after seven days of data: fewer than 1% of polls failed, and
no all-symbol outage lasted longer than 2 hours.

## Every number you can change

All of these are environment variables. None needs a change to the code.

| Setting | Default | What it does | What it trades | Change it when |
|---|---|---|---|---|
| `STOCKER_ALERT_INTERVAL_SECONDS` | `120` | How often prices are checked against your alerts. At least 30. | Shorter: alerts arrive sooner, and Yahoo is asked more often. | Yahoo refuses requests: raise it. |
| `STOCKER_QUOTE_BATCH_SIZE` | `50` | The most symbols named in one request for prices. From 1 to 200. | Larger: fewer requests, but one bad answer loses more prices at once. | You watch more than 50 symbols and want fewer requests: raise it. There is seldom a reason to lower it. |
| `STOCKER_QUOTE_CACHE_SECONDS` | `60` | A price younger than this is used again, not fetched. | Longer: fewer requests when pages and checks ask together, and older prices on screen. | Rarely. Keep it below the alert interval, or some checks will compare against a price already seen. |
| `STOCKER_FX_LIVE_CACHE_SECONDS` | `900` | The same for a current exchange rate. | Longer: fewer requests, and rates up to that much older. | Yahoo refuses requests and you use several currencies: raise it. If you switch on ExchangeRate-API, which asks for no more than one request an hour, set it to `3600` or more. |
| `STOCKER_FX_MAX_RATE_AGE_DAYS` | `7` | An exchange rate dated more than this many days before the day it is wanted for is not used. | Longer: a rate is found more often, and may be staler. | A long outage or a run of holidays leaves stocker with no rate it will accept: raise it for a while. |
| `STOCKER_FX_FINAL_AFTER_DAYS` | `2` | A past day's exchange rate is stored for good once the day is this many days past. Until then it is provisional and fetched again when wanted. At least 1. | Longer: more repeat requests for recent days, and less chance of keeping a rate its source later corrects. | You find a stored rate that differs from what its source now says for that day: raise it. |
| `STOCKER_BACKOFF_INITIAL_SECONDS` | `60` | How long a source is left alone after it refuses a request for asking too often. | Longer: fewer requests into a refusal, and a slower return when it was brief. | Refusals come in quick bursts, one soon after the last wait ends: raise it. |
| `STOCKER_BACKOFF_MAX_SECONDS` | `3600` | The wait doubles with each refusal in a row. This is the longest it gets. | Longer: stocker stays quiet through a long block, and takes longer to notice the block has ended. | The test shows an all-symbol outage of refusals longer than 2 hours: raise it. |
| `STOCKER_BACKOFF_CEILING_HOURS` | `24` | When a source says how long to stay away, stocker believes it, but never for longer than this. At least 1. | Longer: stocker obeys a very long request to stay away. | Seldom. Yahoo does not say how long to stay away, so this matters for the other sources. |
| `STOCKER_HISTORY_REFETCH_DAYS` | `7` | Stored price history last fetched whole more than this many days ago is fetched whole again. | Longer: fewer large requests, and a late correction by the source is picked up later. | History requests are refused: raise it. |
| `STOCKER_HISTORY_INTRADAY_DAYS` | `10` | How many days of 30-minute and 5-minute prices are fetched and kept. At least 1. | More: larger requests and a larger database. | History requests are slow or time out: lower it. |
| `STOCKER_HISTORY_RECHECK_MINUTES` | `30` | No stored price history is asked for more often than this. | Longer: fewer requests, and charts that lag by up to that much. | History requests are refused: raise it. |
| `STOCKER_DAILY_SYNC_HOURS` | `24` | How often the splits and dividends of everything you hold, watch, pin or have an alert on are fetched, and its stored daily prices brought up to date. A restart does not start the wait again: stocker remembers when it last did this, by itself or because you ran `stocker sync`, and after a start it waits until that long has passed since then, or two minutes if that is later or it has never done it. A run that was cut short is tried again no sooner than 30 minutes after it began. At least 1. | Longer: fewer requests, and a split, a dividend or a day's closing price arrives later. An alert is still held back for a split on the day it takes effect: that check is made on its own. | Requests for splits, dividends or history are refused soon after stocker starts or once a day: raise it. |
| `STOCKER_SPLIT_GUARD_MINUTES` | `30` | Before an alert fires on a price more than 40% from the previous close, or with no previous close, the stock's splits are fetched again if they were last fetched longer ago than this. They are always fetched before the first alert of a stock's day fires. At least 1. | Longer: fewer requests for splits while a price stays far from its previous close, and a split reported late in the day is noticed later. | Requests for splits are refused while a stock you watch swings widely: raise it. |
| `STOCKER_SPLIT_GUARD_HOLD_MINUTES` | `60` | How long an alert is held back while its stock's splits cannot be fetched for that check, counted from the first time it was held. After about that long, and no more than one check longer, the alert fires on the price alone and its message says the splits could not be checked. The wait is one of being held without a break. The count starts again when a check has a price for the stock and no alert is due on it; when the stock's alerts were last held more than three checks and more than ten minutes ago, as after a night or a weekend; and when stocker restarts, since the count is kept in memory. A check that has no price for the stock, or an old one, leaves the count running. At least 1. | Longer: an alert waits longer for a source that is not answering, and is less likely to fire on a price a split explains. Shorter: it fires sooner without that check. | Seldom, for the sake of a source: it changes how long an alert waits, not how often a source is asked. Raise it if a source you rely on for splits is often away for more than an hour; lower it if an alert that waits that long is worse to you than one that fires without the check. |
| `STOCKER_PAGE_REFRESH_SECONDS` | `120` | How often a page left open asks for its prices again. At least 30. | Shorter: the prices on an open page are newer, up to what the quote cache allows, and stocker itself does more work. | Seldom, for the sake of a source: it is the quote cache that decides how often one is asked. Lower it together with `STOCKER_QUOTE_CACHE_SECONDS` if you want newer prices on screen. |
| `STOCKER_FUNDAMENTALS_REFRESH_HOURS` | `24` | How long a stock's market value and price to earnings are kept before their source is asked again. They are asked for only when the stock's page is opened. At least 1. | Longer: fewer requests, and figures up to that much older on the stock's page. | Seldom: it is one request a day for each stock you open. Raise it if the log shows these requests being refused. |

An open page asks for its prices again every `STOCKER_PAGE_REFRESH_SECONDS`.
That is a question to stocker, not to a source: `STOCKER_QUOTE_CACHE_SECONDS`
still decides whether a source is asked, so several pages left open, or a
shorter refresh, do not by themselves mean more requests than one per stock
for each time the cache runs out.

A stock's market value and price to earnings are asked for when its page is
opened, and then kept for `STOCKER_FUNDAMENTALS_REFRESH_HOURS`: at most one
request a day for each stock whose page is opened, and none for a stock nobody
opens. The page does not wait for the answer: while it is on its way, the
page's key figures look again every 3 seconds, 5 times at most. Looking again
asks stocker. It asks no source for a price or for price history: the price
the page got is used again. Only an exchange rate older than
`STOCKER_FX_LIVE_CACHE_SECONDS` is asked for anew, as on any page. A request
that fails is not
made again for `STOCKER_HISTORY_RECHECK_MINUTES`, however often the page is
opened, and the figures stored before go on being shown with their date.

An alert check asks its sources for prices, in the one batched request, and
as a rule for nothing else. What else it does, and what that can cost:

- **Alerts that follow your cost.** At the start of every check stocker works
  out again the target of each alert that follows what your shares cost, from
  the trades and splits it has stored. That reads the database and asks no
  source for a price. It can ask for an exchange rate only when a trade or a
  dividend of that stock was in another currency than the stock's and the
  rate of its day is not stored for good yet, which is so for the last
  `STOCKER_FX_FINAL_AFTER_DAYS` days. Such a rate is asked for no more often
  than every `STOCKER_FX_LIVE_CACHE_SECONDS`. With no alert of this kind,
  nothing is worked out. If the targets cannot be worked out, the alerts that
  follow a cost are not checked at that check, and the log says so once, in a
  line starting `Followed costs`.
- **Splits before an alert fires.** One request for a stock's splits and one
  for its dividends, at the times `STOCKER_SPLIT_GUARD_MINUTES` describes, and
  again at each check for as long as an alert is held back. A split counts as
  taking effect "today" by the day it is at the stock's exchange at the moment
  of the check: not by the day in UTC, and not by the day its price was made.
- **Sending.** Notifications are sent at the end of each check, and also
  every 60 seconds by a timer of their own, which no setting changes: so a
  notice that no check wrote, such as a split's, does not wait for one, and
  one that failed is tried again on time. Sending asks no source of prices
  anything. A notification that could not be sent is tried again about 1, 5,
  30, 120 and 360 minutes after the try before, each within a minute or so of
  its time, since it goes out with the next sending, and is then given up; one try takes
  no longer than `STOCKER_NOTIFY_TIMEOUT_SECONDS` (`30`, from 1 to 50). The
  timer runs with the scheduler: where the scheduler is switched off, nothing
  is sent.

Each source also has its own limit, which stocker keeps to by itself. It is
two numbers: how many requests a minute it may send over time, and how many it
may send at once (a "burst"). A request that would have to wait more than ten
seconds for its turn is not sent. An alert check that loses a price this way
tries again at the next check.

| Source | Requests a minute | Burst |
|---|---|---|
| `yfinance` | 30 | 10 |
| `frankfurter` | 30 | 5 |
| `fawazahmed0` | 30 | 5 |
| `open_er_api` | 2 | 1 |
| `finnhub` | 50 | 10 |
| `coingecko` | 10 | 5 |

Show a source's limit with `stocker providers limits yfinance`. Change it
with `stocker providers limits yfinance --per-minute 15 --burst 5`. The
change is saved in the database, not in an environment variable.

Two things are fixed and cannot be changed here. A price more than an hour
old never fires an alert, and neither does a price made while its exchange
was closed, the ten minutes after the close apart: so an alert on a closed
market waits for the open. Where an exchange's opening hours are not known,
and for a coin or a fund, only the first of the two applies.
A CoinGecko price that stocker has fetched is not fetched again for five
minutes, whatever `STOCKER_QUOTE_CACHE_SECONDS` says.

That five-minute memory is narrower than it sounds. It lives in one running
stocker, and it is kept for each stored coin separately:

- Every `stocker quote` on the command line is a new process with no memory,
  so it asks CoinGecko again each time it is run.
- A coin that is not stored yet is never remembered. Each time the alerts
  page checks the price of one, it asks again.
- Coins whose prices were first fetched at different moments come due at
  different moments, and are then asked for in separate requests.

What this means for the monthly allowance of your Demo key: one server
whose coins are all fetched together sends 288 requests a day, which is
8,640 in a 30-day month. Every command-line run, every price check of a
coin that is not stored, and every coin that is out of step with the others
comes on top of that, and a request that fails counts too. If you script
`stocker quote` for a CoinGecko coin, count those runs yourself: nothing in
stocker counts requests by the month.

## What to do for each result

Read the report from the top. Find the first row below that matches.

| Report shows | Do |
|---|---|
| Gaps in the data | The script was not running. Run it for longer, by the total of the gaps, before judging anything else. |
| One symbol failing on every poll, the rest fine | Nothing here. The symbol is wrong, or the share is no longer listed. `NoData` for that symbol alone says the same. |
| Under 1% failed, and no all-symbol outage over 2 hours | Keep every default. |
| 1% to 5% failed, mostly `YFRateLimitError` | Yahoo is refusing this machine's address at the test's rate. Halve what stocker may send: `stocker providers limits yfinance --per-minute 15 --burst 5`. Set `STOCKER_ALERT_INTERVAL_SECONDS=240`. Run the test again with `--interval 240`. |
| 1% to 5% failed, mostly `BatchDeadline`, `SymbolDeadline`, `BatchStillHung` or network errors | The trouble is this machine's network, not Yahoo's limits. Keep every default. No setting helps: stocker waits after a refusal, not after a lost connection. It tries again at the next check, so alerts arrive late by as long as the trouble lasts. Look at the network. |
| 1% to 5% failed, mostly `NoData` across all symbols at once | Yahoo answered with nothing for a while. No setting changes that. Keep every default, run the test for another week, and judge that run by these same rows. |
| An all-symbol outage longer than 2 hours, of `YFRateLimitError` | Yahoo blocked this address for that long. Set `STOCKER_BACKOFF_MAX_SECONDS` to at least the length of the outage in seconds, but no more than `14400` (four hours), so stocker stays quiet for as long as a block lasts. Run the test again. |
| An all-symbol outage longer than 2 hours, of deadlines or network errors | The network was down, or Yahoo was. Nothing to change. Check what happened to the machine at the time the report gives. |
| Over 5% failed, or a second run that fails | Stop. Asking Yahoo without a key may not be good enough from this machine. That is a decision for the owner of the project, not a setting. |

## How to make a change

1. **An environment variable.** In `docker-compose.yml`, add a line under
   `environment:`, for example `STOCKER_ALERT_INTERVAL_SECONDS: "240"`. With
   plain Docker, add `-e STOCKER_ALERT_INTERVAL_SECONDS=240` to `docker run`.
2. **A source's limit.** Run the command inside the container:
   `docker compose exec stocker stocker providers limits yfinance --per-minute 15 --burst 5`.
3. **Restart.** `docker compose up -d` after a change to the file. A running
   stocker reads a changed limit when it next starts, so after step 2 run
   `docker compose restart stocker`.
4. **Watch for a day.** `docker compose exec stocker stocker providers` shows
   each source's state:

   | State | Meaning |
   |---|---|
   | ok | Its last request was answered. |
   | resting until a time | It refused a request. stocker is leaving it alone until then. |
   | resting after a refusal | The same, when the time is not known. |
   | failing | It did not answer, or answered with something that could not be used. |
   | switched off, needs a key | It is not in use. |

   Then read the log (`docker compose logs stocker`). Each check leaves one
   line with how many alerts were checked, fired, were armed again, could not
   be checked, had their exchange closed, and had no cost to follow. A line
   starting `Prices from` with `none to be had` marks the start of an outage,
   with its cause in brackets, and `working again` marks its end.

## When the batched request stops working

The batched request relies on a part of yfinance that can change when the
library is updated. If it stops working, stocker says so once in the log
("Yahoo's batched quote call is unavailable") and asks for each symbol on its
own instead, which is the kind of request the soak test made.

This is a reduced service, not a full replacement. Yahoo's limit of 30
requests a minute still holds, so each check prices only as many symbols as
the limit allows (10 to 15 with the defaults) and takes the symbols in turn,
so that none is left out for good. With more symbols than that, each alert is
checked less often than the interval says. stocker goes back to the batched
request by itself once it works again.

If you see that line in the log and watch more than about ten symbols, raise
`STOCKER_ALERT_INTERVAL_SECONDS` rather than the limit, and report the
problem: it usually means stocker needs an update.
