# stocker

stocker is a stock dashboard you run yourself, on your own computer or home
server. You type in the shares you bought, and it shows what they are worth,
what they did today and since you bought them, in your own currency. You tell
it a share and a price, and it tells you when the price rises or falls to it:
on the page, and on your phone or wherever else you choose, through any of the
services [Apprise](https://github.com/caronc/apprise) supports (ntfy,
Pushover, email and many more). Everything it knows stays in one folder on
your machine. Its prices come from Yahoo Finance unless you choose otherwise:
[Data sources](#data-sources) says on what terms.

![The dashboard: what two made-up holdings are worth, what they did today and since they were bought, a pinned stock, the nearest alert and a watchlist](docs/screenshots/dashboard.png)

![A stock's own page on a phone: its price in euros and in pounds, and its chart with an alert's target and the cost drawn on it](docs/screenshots/stock-phone.png)

The pictures in this README show made-up stocks, with made-up prices and
made-up trades: they are taken from stocker's fake provider, as
[The pages](#the-pages) describes, and nothing in them is anyone's real
portfolio.

The code lives at <https://github.com/Greatdane/stocker>.

## Status

This is stocker 0.1.0, the first release. It holds a dashboard, a stock's own
page with its chart, the holdings of your portfolios, watchlists, price alerts
with a notification log, and a Settings page, described in "The pages" below,
at phone and laptop width and in a light and a dark look. A new stocker opens
on four short steps. Your portfolios and their trades, splits and dividends
can be kept from the pages or from the command line, and what you keep can be
taken out and brought in: a backup, a JSON export and a CSV file of trades,
under [Your data](#your-data).

Three things are still set only from the command line or a file, because the
pages for them are not built yet: the order data sources are asked in, how
often each may be asked, and the opening hours of exchanges.

## Run it

You need Docker. Each release of stocker is made into an image for amd64 and
arm64 machines by this repository's release workflow, and put on GitHub's
container registry under two tags:

| Image | What it is |
|---|---|
| `ghcr.io/greatdane/stocker:0.1.0` | Exactly this version. It never changes. |
| `ghcr.io/greatdane/stocker:0.1` | The newest `0.1.x`, so it moves when a fix is released. |

There is no `latest` tag, on purpose: a newer stocker changes its database
when it first starts, so moving to one is something you decide, by writing the
new version yourself, after making a backup. `0.1.0-amd64` and `0.1.0-arm64`
are the same version for one kind of machine; Docker picks the right one from
`0.1.0` without being told.

**stocker has no login unless you set a password.** Without one, anyone who
can reach its port can read and change everything in it. With one
(`STOCKER_PASSWORD`, under [A password](#a-password)), every page and the API
are closed to whoever has not typed it. Either way, run it only on a home
network or behind a VPN, and never expose the port to the internet: do not
forward it on your router, and do not put it behind a public address.

### With Docker

```bash
mkdir -p data && chmod 700 data
sudo chown 1000:1000 data    # Linux only, see "The data folder" below
docker run -d --name stocker --restart unless-stopped \
  -p 7865:7865 -v "$PWD/data":/data ghcr.io/greatdane/stocker:0.1.0
```

Then open <http://localhost:7865>, or `http://<your server's address>:7865`
from another device. That is the command for a home server: any device on
your network can open stocker. On a single machine, where only the computer
it runs on should reach it, publish the port on that computer alone:

```bash
docker run -d --name stocker --restart unless-stopped \
  -p 127.0.0.1:7865:7865 -v "$PWD/data":/data ghcr.io/greatdane/stocker:0.1.0
```

If port 7865 is already used on the machine, change the number before
`:7865` in either command, for example `-p 7999:7865` or
`-p 127.0.0.1:7999:7865`, and open <http://localhost:7999> (on Unraid, set
"Web page port" in the template instead).

### With Docker Compose

```bash
git clone https://github.com/Greatdane/stocker.git
cd stocker
mkdir -p data && chmod 700 data
sudo chown 1000:1000 data    # Linux only, see "The data folder" below
docker compose up -d
```

`docker-compose.yml` runs the published image by its version and builds
nothing. It offers two ways to publish the port. Use one:

| Line in `docker-compose.yml` | Use it for | Who can open stocker |
|---|---|---|
| `"7865:7865"` (the default) | A home server | Any device on your network |
| `"127.0.0.1:7865:7865"` | A single machine | Only the computer it runs on |

### On Unraid

This repository carries a template for Unraid's Docker page,
[`unraid/stocker.xml`](unraid/stocker.xml). Copy it to the flash drive among
your own templates, from the Unraid terminal:

```bash
wget -O /boot/config/plugins/dockerMan/templates-user/my-stocker.xml \
  https://raw.githubusercontent.com/Greatdane/stocker/main/unraid/stocker.xml
```

Then, on the Docker tab, press "Add Container" and choose `stocker` under
"User templates" in the "Template" list.

Set a password in "Password" before you press "Apply", unless no one else can
reach your network. Your data is kept in `/mnt/user/appdata/stocker`. The
template runs `ghcr.io/greatdane/stocker:0.1`, so a `0.1.x` fix is taken when
Unraid updates the container, and a version that changes the database is
never taken without your say.

The template runs stocker as Unraid's own user and group, 99:100, the owners of
a folder Unraid creates in appdata. If the container stops at once and its log
names `/data`, the folder belongs to someone else; give it to 99:100 from the
Unraid terminal and start the container again:

```bash
chown -R 99:100 /mnt/user/appdata/stocker
```

Folders in appdata are usually open to the other users of the server. stocker
says so in its log the first time it starts, and not again while the folder
stays as it is. You can close it to them once it belongs to 99:100, as
["The data folder"](#the-data-folder) advises:

```bash
chmod 700 /mnt/user/appdata/stocker
```

The template and the image can be fetched only once this repository and its
package are public. The template has not yet been tried on a real Unraid
server: if a step here is not what your Unraid shows, please say so in an
issue.

### Building the image yourself

From a checkout of this repository, on an amd64 or arm64 machine:

```bash
docker build -t stocker:dev .
```

Then write `stocker:dev` where the commands above have
`ghcr.io/greatdane/stocker:0.1.0`. Compose takes the image's name from
`STOCKER_IMAGE`:

```bash
STOCKER_IMAGE=stocker:dev docker compose up -d
```

### The data folder

Everything stocker stores is in the folder mounted at `/data`. With stocker
stopped, a copy of that folder is a backup of all of it. While stocker runs,
make a backup as [Your data](#your-data) describes instead: a copy of the
folder taken while stocker is writing can be a database that does not open.

The folder holds your alerts and the notification addresses you save, so keep
it closed to the other users of the machine: that is what `chmod 700 data`
above does. stocker creates its files in it readable by their owner alone, and
when it has to create the folder itself it closes that too. A folder that is
already there is left as you made it; if others can open it, stocker says so
in its log once, and again if the folder's permissions change. It remembers
having said it in a small file in the folder, `.said-open-to-others`, which it
removes once the folder is closed. If it cannot keep that file, it says so
each time it starts.

Inside the container stocker runs as an ordinary user, number 1000, not as
root. On Linux the folder you mount must be writable by that user, which is
what this line does:

```bash
sudo chown 1000:1000 data
```

If you would rather keep the folder owned by your own user, leave it as it is
and run the container as yourself instead: add `--user "$(id -u):$(id -g)"`
to `docker run`, or a `user:` line holding your own two numbers (shown by
`id -u` and `id -g`) to the service in `docker-compose.yml`. Docker Desktop on
macOS and Windows needs neither.

With `--user`, mount a folder that user owns, as the commands above do, and
not a Docker volume: Docker fills a new volume, named or made because no `-v`
was given, from the image's own `/data`, which belongs to user 1000, so any
other user is refused it. Mounting the volume with `:nocopy` does not help: an
empty volume belongs to root.

When stocker cannot write in the folder, or in its database there, it does
not start: it stops at once and says why in one line of its log, which names
the folder. When the folder or the database belongs to another user, the line
also gives the number of the user stocker runs as.

### Which addresses it answers to

Password or not, stocker accepts requests only when they are
addressed to a home-network name or address, and refuses the rest:

- names without a dot, such as `localhost` or `homeserver`;
- names ending in `.local`, `.lan`, `.home.arpa` or `.internal`;
- private and local addresses, such as `192.168.1.20`, `10.0.0.5` or
  `127.0.0.1`.

If you reach stocker by any other name, for example through a VPN's own
domain or a reverse proxy, add that name to `STOCKER_ALLOWED_HOSTS` and
restart stocker.

### When an alert does not fire

stocker writes what it is doing to its log: `docker compose logs stocker`, or
`docker logs stocker`. Each check leaves one line saying how many alerts were
checked, how many fired, how many were armed again, how many could not be
checked, how many had their exchange closed and how many had no cost to
follow. A stock whose price
cannot be had (a symbol Yahoo no longer knows, or Yahoo refusing to answer) is
named in a warning when the trouble starts, and again when it is over.

Every price carries the time Yahoo gives for it, which is when it was last
traded, not when stocker fetched it. A price more than an hour old never fires
an alert, and neither does a price made while its exchange was closed, the ten
minutes after the close apart. So an alert on a market that is closed waits
until that market opens again: it fires on the first price of the new session
that meets it, not on the last price of the day before and not on a price
from before the open. Where the opening hours of an exchange are not known,
and for a coin or a fund, an alert is judged on any price no more than an hour
old.

The Alerts page says what each alert is doing: paused, fired, or fired and
waiting for the price to go back past a level before it can fire again. An
alert that follows your cost while you hold nothing of the stock says there is
no cost to follow. An alert that has fired and did not reach you is in the
notification log (`/notifications/log`), which says for each place it was sent
to whether it arrived, when it will be tried again, or that it was given up.
[docs/money.md](docs/money.md) has every rule an alert is judged and sent by,
with an example each, under "Alerts".

A time written into a notification is in UTC, and says so. In the bell and the
notification log, a time is in the time zone chosen under Settings (UTC until
one is), and names it. The API gives times in UTC.

## The pages

Every page has the same top: a row of the markets you follow and whether each
is open, a notice when a source is not answering or a split changed something
of yours, the bell of notifications, and a switch for the currency figures are
shown in. Every price says where it came from and when.

**Dashboard** (`/`) is what your holdings are worth, what they did today and
since you bought, and where that came from (share prices or exchange rates).
Under it are the stocks you have pinned, the alerts closest to firing and those
fired lately, the biggest movers on your watchlists, and each portfolio. "Edit
dashboard" hides a part you do not want and brings it back.

**A stock's page** (`/stocks/…`, opened from the search box at the top of every
page) has its price in its own currency and in yours, its chart over eight
ranges as a line or as candles, with your trades, your cost and your alerts
drawn on it, another stock to compare it with and its volume if you ask, and
its key figures. Under the chart are what you hold of it and what it has
gained, its alerts, your trades in it, its splits and its dividends. Trades
are added, changed and deleted here, and a split or a dividend is confirmed,
corrected or ignored here.

![A made-up stock's own page: its price, its chart over six months with the cost and an alert's target, what is held of it and its key figures](docs/screenshots/stock.png)

**Holdings** (`/holdings`) is every holding of one portfolio or of all of them:
what each cost, what it is worth, and its gain, divided into what the share
price and what the exchange rate did, with its gain in the currency you paid in
if you ask for that column. Beside the table is the allocation, by market or by
currency. Portfolios are added, renamed, deleted and given their way of working
out cost here. [docs/money.md](docs/money.md) says how every figure comes
about.

![Holdings of a made-up portfolio: two made-up stocks with their cost, price, value and gain, divided into share price and exchange rate](docs/screenshots/holdings.png)

**Watchlists** (`/watchlists`) are named lists of stocks you follow without
holding them, each with its price, its change today, a small chart and how
near its nearest alert is, in an order of your own or sorted.

**Alerts** (`/alerts`) lists every alert you have: what it waits for, the
price now and when that price is from, how far the price is from the target,
when the alert was made and when it last fired, and your note. Those switched
on come first, the nearest to firing at the top, then the paused, then those
that have fired. An alert can be paused and resumed, switched back on after it
fired, changed and deleted, and several can be ticked and deleted at once.
"Add an alert" offers the stocks you already hold, watch, pin or have an alert
on, and a link to the search for any other. A stock's own page has the same
form and the same buttons for its alerts.

![The Alerts page with one alert on a made-up stock: its target, the price now, how far away it is and its buttons](docs/screenshots/alerts.png)

The form asks what to wait for: the price rising to a target, falling to one,
or moving by a percentage within a day, up or down. For a rise or a fall it
offers targets to fill in with one click (5%, 10% and 20% from the price now,
20% from your cost, and the high or low of the last 52 weeks, each where it is
known), and shows the target in your display currency. With "Follow my cost if
I buy or sell more" the target is a percentage above or below what your shares
cost, in one portfolio or in all, and moves when you buy or sell. Under "After
it fires" an alert either stops after it fires once or keeps alerting: it then
fires again once the price has gone back by a percentage of the target and a
number of minutes have passed, 2% and 60 minutes unless you say otherwise
there, or for every new alert under "New alerts" on the Settings page or with
`stocker settings alert-defaults`. A target is typed in the
stock's own currency: pounds for a share quoted in pence, which is asked about
when it looks typed in pence. A target the price has met already is asked
about too, since it would fire at the first price it can be judged on.

An alert that fires shows up under the bell at the top of every page, and is
sent to the places you have saved. The **notification log**
(`/notifications/log`, linked from the Alerts page) has every
notification, each place it was sent to and what came of it. An entry can be
deleted there, which never deletes an alert. A notification that could not be
sent is tried again 1, 5, 30, 120 and 360 minutes after the try before, and
then given up.

**Settings** (`/settings`) is one page of eight sections: Look and times, What
the pages show, New alerts, Notifications, Data sources, Access, Your data and
This install. [Settings](#settings) below says what each one holds.

Its **Notifications** section is where you say where a notification is sent
beside the app.
Under "Add a place to send alerts" there is a short form for each of ntfy,
email, Telegram and a webhook, and one that takes any other address in the
form Apprise uses. For Telegram, give the token BotFather gave your bot and
the ID of the chat it writes to: a number, or the name of a public channel
starting with `@`. For a webhook, give the address stocker is to send to,
starting with `http://` or `https://`; what it is sent is described under
"Notifications for a script" below. Each saved place has "Send a test". A
token or an address is a secret: once saved it is stored as
`STOCKER_SECRET_KEY` below describes, and no page shows it again, only how it
starts, such as `tgram://…` or `https://…`. To change one, delete the place
and add it again.

**The first steps** (`/setup`). A stocker with nothing in it yet opens on four
short steps, not on an empty dashboard: the currency totals are shown in; your
time zone, which is the one your device reports unless you write another;
light or dark, and a first portfolio with its way of working out cost; and
where alerts are sent, with a key for each data source that needs one. Each
step can be skipped, "Skip the rest" ends them, and whatever they ask can be
changed later in Settings. They are offered once, from the first page alone,
and only while nothing is stored that you made or set; `/setup` itself can be
opened at any time. With a password set, they come after signing in.

**Import** (`/import`, linked from Holdings and from "Your data" in Settings)
brings in the trades of a CSV file in three steps: the file, which of its
columns is which, and every row with what would become of it, before anything
is written. [Trades from a CSV file](#trades-from-a-csv-file) has the columns
and the limits.

To try them without your own data or a real price source, start stocker with
`STOCKER_PROVIDER=fake` (a line `STOCKER_PROVIDER: fake` under `environment:` in
`docker-compose.yml`, or `-e STOCKER_PROVIDER=fake` for plain Docker), search
for `demo`, and open one of the three made-up stocks it
finds. Each has a made-up price that never moves and a made-up previous close,
so the day's change it shows is made up as well, and the same every day. The
pictures in this README are made this way, by `scripts/screenshots.py` (a
tool for working on stocker, not part of the image): from the fake provider,
with made-up stocks and made-up trades only.

The look of the pages is set under "Look and times" on the Settings page, or
from the command line: `stocker settings theme`, `stocker settings colours`
(red for a rise, as some markets show it) and `stocker settings time-zone`. An
open page asks for its prices again every `STOCKER_PAGE_REFRESH_SECONDS` while
a market it shows is open, or may be.

![The dashboard in the dark look, with the same made-up holdings](docs/screenshots/dashboard-dark.png)

## Notifications for a script

The notifications the bell lists can be read as JSON:

```
curl http://localhost:7865/api/v1/notifications
curl "http://localhost:7865/api/v1/notifications?since=2026-03-04T14:40:00Z"
```

The answer is a list, the newest first, of at most a hundred. With `since`,
only what came later than that moment; a time written without a zone is read
as UTC. It holds what was written into the app and nothing about where else a
notification was sent.

With no password set, the address answers anyone who can reach stocker, as the
pages do. Once a password is set (`STOCKER_PASSWORD` below), it asks for an
access token, and answers `401` without one:

```
curl -H "Authorization: Bearer stk_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA" \
  http://localhost:7865/api/v1/notifications
```

That token is made up (a real one is `stk_` and 43 letters, digits, `-` and
`_`). Make your own at `/settings`, under "Access": give it a name and choose
"Make a token". The token is shown once, when it is made, so copy it then.
Afterwards the page lists only its name, its last four characters, when it
was made and when it was last used. "Delete" there ends it at once: the next
request that shows it is refused. A token made before a password is set is
ready for when one is. There can be 20 tokens. stocker stores only a
fingerprint of each, so a token is in no backup that was made without
secrets and in no JSON export at all, and one that is lost cannot be shown
again: delete it and make another.

A token is sent in the `Authorization` header and nowhere else: one in the
address (`?token=…`) is not read, because addresses end up in logs. It reads
the API and opens no page. A browser that is signed in can read the address
without one.

A webhook is sent the same facts when an alert fires or a split is applied,
as one JSON document in a `POST`. Add one on the Settings page (`/settings`),
in its "Notifications" section: choose "Webhook" under "Add a place to send
alerts" and give its address.
Any answer from 200 to 299 counts as delivered; anything else, a redirect
included, is tried again later. "Send a test" posts
`{"event": "test", "title": "Test from stocker", "body": "This is a test from stocker.", "link": null}`
and nothing more. The fields of both:

| Field | In `/api/v1/notifications` | In a webhook | What it is |
| --- | --- | --- | --- |
| `id` | `id` | not sent | The number of the entry in stocker's log. |
| `event` | not given | `event` | `"alert"` for an alert that fired, `"split"` for a split that was applied. |
| `cause` | `cause` | `cause` | Why: `"target_reached"`, `"opened_past"` (the day opened past the target), `"moved_in_a_day"` or `"split_applied"`. |
| `title`, `body` | `title`, `body` | `title`, `body` | The notification in words, as the bell shows it. |
| `price` | `price` | `price` | The price that fired the alert, as a string, in the major unit of the currency: `"0.69"` for 69p. Null for a split. |
| `target` | `target` | `target` | The target price, as a string in the major unit of the currency as `price` is, with the decimals stocker holds for it: `"95"` for a target typed as 95, beside a `price` of `"100.00"`. It is only ever a price: null for an alert on a move within a day, whose threshold is a percentage, and for a split. |
| `percent` | not given | `alert.percent` | The percentage of an alert on a move within a day, or how far from your cost an alert that follows it is set, as a string. Null for an alert on a price. |
| `currency` | `currency` | `stock.currency` | The currency the stock is priced in, for example `"USD"`. |
| `symbol` | `symbol` | `stock.symbol` | The stock's ticker, as the pages show it. |
| `name` | not given | `stock.name` | The stock's name. |
| `instrument_id` | `instrument_id` | not sent | The number of the stock in stocker, as in the address of its page. |
| `alert_id` | `alert_id` | `alert.id` | The number of the alert. In the list it is null for a split, and once the alert is deleted. |
| `kind`, `direction` | not given | `alert.kind`, `alert.direction` | `"price"`, `"pct_day"` (a move within a day) or `"pct_cost"` (a distance from your cost); and `"rises_to"`, `"falls_to"` or `"moves"`. |
| `sent_at` | `sent_at` | `time` | When it happened, in UTC, in ISO 8601: `"2026-03-04T14:40:00.186598+00:00"`, with the fraction of a second when there is one. |
| `note` | not given | `note` | The note you gave the alert. Empty when there is none. |
| `link` | `link` | `link` | The stock's page. A whole address when `STOCKER_PUBLIC_URL` is set, otherwise a path such as `/stocks/1`. |
| `read` | `read` | not sent | Whether it has been marked as read in the bell. |

In the list, `currency`, `symbol`, `instrument_id` and `link` stay when the
alert is deleted, and are null only when the entry is about no stock stocker
still knows. In a webhook, `alert` is null for a split.

## Settings

What you might change while stocker runs is on the Settings page (`/settings`)
and is kept in the database. What says where and how stocker runs is an
environment variable, read when stocker starts: the page shows the main ones
under "This install" and cannot change them.

| Section of the page | What is set there | The same from the command line |
|---|---|---|
| Look and times | Light, dark or as the device has it. Red for a rise. The time zone times are shown in. The currency totals are shown in. | `stocker settings theme`, `colours`, `time-zone` and `display-currency` |
| What the pages show | Whether dividends count in the gains. The line for shares you sold. Each holding's gain in the currency you paid in. Which parts the dashboard has. Which exchanges the markets row shows. | `stocker settings count-dividends`, `sold-line` and `exchanges`. The gain in the currency paid and the parts of the dashboard have no command: they are also set on Holdings and on the dashboard. |
| New alerts | What the form for a new alert starts with: fires once or keeps alerting, how far back before it can fire again, and the least minutes between two firings. | `stocker settings alert-defaults` |
| Notifications | The places an alert is sent to beside the app, each with "Send a test". | None |
| Data sources | Each source switched on or off. Its key saved, tried and forgotten. Whether it is answering, and its credit while it is on. The order the sources are asked in is shown, not changed. | `stocker providers`, and there alone the order (`providers chain`) and how often a source may be asked (`providers limits`) |
| Access | Whether a password is set, and how to set one. Access tokens for the API, made and deleted. | None: the password is a variable, below |
| Your data | A backup, a JSON export and the trades as CSV, downloaded. A CSV file of trades or a JSON export, brought in. | `stocker backup`, `stocker restore`, `stocker import` and `stocker trade import` |
| This install | Nothing: it shows the address a browser reaches stocker at, the further host names answered, how often alerts are checked and an open page refreshed, whether a secret key and a password are set, the data folder and the version. | The variables below |

A change made on the page is in force at once. A change made to a data source
with `stocker providers` beside a running stocker is read when that stocker
next starts.

### Environment variables

All of them are optional.

| Variable | Default | What it does |
|---|---|---|
| `STOCKER_DATA_DIR` | `data` (`/data` in the image) | The folder that holds the database. |
| `STOCKER_ALLOWED_HOSTS` | none | Further host names or addresses to accept requests for, separated by commas. An entry that starts with a dot, such as `.example.net`, accepts every name ending in it. |
| `STOCKER_SECRET_KEY` | none | A passphrase used to encrypt the notification addresses you save. See below. |
| `STOCKER_ALERT_INTERVAL_SECONDS` | `120` | How often, in seconds, prices are checked against your alerts. The least it can be is `30`. |
| `STOCKER_LOCALE` | `en_GB` | How numbers, money and dates are written, for example `en_US` or `de_DE`. |
| `STOCKER_PROVIDER` | `yfinance` | Where prices come from. `fake` is for trying stocker out without Yahoo Finance: it knows three made-up stocks and nothing else, `DEMO.A` (always 100 euros), `DEMO.B` (always 2.50 pounds) and `DEMO-USD` (always 25,000 dollars). Each has a made-up previous close as well (98 euros, 2.55 pounds and 24,750 dollars), so every day shows the same day's change. |
| `STOCKER_SCHEDULER_ENABLED` | `true` | Set to `false` to stop checking alerts, and to stop the fetching of splits, dividends and price history that stocker otherwise does by itself once a day. Notifications waiting to be sent, the notice of a split that a page fetched among them, are sent only while it is `true`. The pages still work. |
| `STOCKER_HOST` | `127.0.0.1` (`0.0.0.0` in the image) | The address stocker listens on. Outside Docker the default lets only the computer it runs on reach it; `0.0.0.0` lets other devices in. In Docker leave it alone, and choose who can reach stocker where you publish the port. |
| `STOCKER_PORT` | `7865` | The port stocker listens on. In Docker leave it alone and change the first number of the published port instead, for example `-p 9000:7865`. |
| `STOCKER_QUOTE_BATCH_SIZE` | `50` | The most symbols stocker asks a price source about in one request, from `1` to `200`. |
| `STOCKER_QUOTE_CACHE_SECONDS` | `60` | A price younger than this many seconds is used again instead of being fetched. `0` fetches every time. |
| `STOCKER_FX_LIVE_CACHE_SECONDS` | `900` | The same for a current exchange rate. |
| `STOCKER_FX_MAX_RATE_AGE_DAYS` | `7` | An exchange rate dated more than this many days before the day it is wanted for is not used. This covers a weekend or holiday answered with an earlier day's rate, and a daily or stored rate shown in place of a current one while no source has a newer one. |
| `STOCKER_FX_FINAL_AFTER_DAYS` | `2` | The exchange rate for a past day is stored for good once that day is at least this many days past (in UTC). Before that the rate may still change at its source, so it is fetched again when wanted. The least it can be is `1`: today's rate is never stored for good. |
| `STOCKER_BACKOFF_INITIAL_SECONDS` | `60` | How long, in seconds, stocker leaves a source alone after it refuses a request for asking too often. The time doubles with each refusal in a row and starts again once the source answers. |
| `STOCKER_BACKOFF_MAX_SECONDS` | `3600` | The longest stocker leaves a source alone after refusals in a row, unless the source itself asks for longer. |
| `STOCKER_BACKOFF_CEILING_HOURS` | `24` | When a source says how long to stay away, stocker believes it, but never for longer than this many hours. The least it can be is `1`. |
| `STOCKER_HISTORY_REFETCH_DAYS` | `7` | Stored prices, daily ones and those within the day alike, that were last fetched whole more than this many days ago are fetched whole again instead of being added to. |
| `STOCKER_HISTORY_INTRADAY_DAYS` | `10` | How many days of 30-minute and 5-minute prices stocker fetches and keeps. Older ones are deleted as newer ones arrive. The least it can be is `1`. |
| `STOCKER_HISTORY_RECHECK_MINUTES` | `30` | Stored 30-minute and 5-minute prices whose newest bar is older than this many minutes are brought up to date before they are used. No stored price history, daily prices included, is asked for more often than this. `0` asks every time. |
| `STOCKER_DAILY_SYNC_HOURS` | `24` | How often, in hours, stocker fetches the splits and dividends of every instrument you hold, watch, pin or have an alert on, and then brings its stored daily prices up to date. It remembers when it last did, so a restart does not make it do so again before that many hours have passed; when it never has, it does so two minutes after it starts. A coin, an index or a currency pair has no splits or dividends: only its prices are fetched. The least it can be is `1`. |
| `STOCKER_SPLIT_GUARD_MINUTES` | `30` | Before an alert fires on a price more than 40% away from the previous close, or on one whose previous close is not known, the stock's splits are fetched again if they were last fetched more than this many minutes ago. Whatever this is, they are fetched before the first alert of each day at the stock's exchange fires. The least it can be is `1`. |
| `STOCKER_SPLIT_GUARD_HOLD_MINUTES` | `60` | An alert is held back while its stock's splits cannot be fetched for the check above. It is held for about this many minutes, counted from the first time it was held, and no more than one check longer: after that the alert fires on the price alone, and its message says the splits could not be checked. The count starts again when a check has a price for the stock and no alert is due on it, when the stock's alerts were last held more than three checks and more than ten minutes ago, as after a night, and when stocker is restarted. A check that has no price for the stock leaves the count running. This is for an alert that is due to fire. One that has fired and waits to be armed again is not armed on the price alone after any number of minutes: it waits until its splits can be fetched. The least it can be is `1`. |
| `STOCKER_PAGE_REFRESH_SECONDS` | `120` | How often, in seconds, a page left open asks for its prices again. Asking again does not by itself send a request to a price source: a price younger than `STOCKER_QUOTE_CACHE_SECONDS` is used as it is. The least it can be is `30`. |
| `STOCKER_FUNDAMENTALS_REFRESH_HOURS` | `24` | How long, in hours, a stock's market value and price to earnings are kept before their source is asked for them again. They are asked for only when the stock's page is opened: at most one request in that many hours for each stock whose page you open, and none for a stock you never open. The least it can be is `1`. |
| `STOCKER_NOTIFY_TIMEOUT_SECONDS` | `30` | How long, in seconds, one try at sending a notification may take before it counts as failed and is tried again later. From `1` to `50`: the first new try comes about a minute after a failed one, two at most, and a try must be over by then. What is waiting is sent every minute, and at the end of each check of the alerts. |
| `STOCKER_PUBLIC_URL` | none | The address your browser reaches stocker at, for example `https://stocks.example.net` or `http://192.168.1.20:7865`: `http://` or `https://`, the host, a port if it needs one, and nothing after it. A link in a notification starts with it. Without it a webhook is sent a link that is only a path, and a push carries no link. |
| `STOCKER_PASSWORD` | none | One password that every page then asks for: a page opened without it goes to a sign-in page, and back to where it was going once the password is typed. Each page then has a "Sign out". At least 8 characters, taken exactly as written, spaces and all. Unset or blank: no password, and no login. Only the sign-in page, the stylesheets and scripts under `/static/`, the colours of the chosen theme at `/chrome/look.css`, and `/healthz` are answered without it. After 5 wrong passwords from one address within 5 minutes, nothing typed from that address is looked at, the right password included, until fewer than 5 are that recent. Behind a reverse proxy every browser has the proxy's address, so they are counted together, and one person's wrong tries make everyone wait. Set this or `STOCKER_PASSWORD_HASH`, never both: stocker does not start with both. |
| `STOCKER_PASSWORD_HASH` | none | The same, without the password itself being written down: set it to exactly what `stocker password hash` prints. That command reads the password from standard input, never from the command line. The hash has no `$` in it, so a compose file takes it as it is. |
| `STOCKER_SESSION_DAYS` | `30` | How many days a browser stays signed in once the password is typed. From `1` to `365`. Changing the password signs every browser out; "Sign out" signs out the one browser it is pressed in. The cookie that keeps a browser signed in is sent only over https when the page was reached over https, or through an `https://` `STOCKER_PUBLIC_URL`; reached at another address over plain http, it is sent over that. |

With Docker Compose, put `STOCKER_ALLOWED_HOSTS`, `STOCKER_SECRET_KEY`,
`STOCKER_PASSWORD` and `STOCKER_PASSWORD_HASH` in a file named `.env` beside
`docker-compose.yml`:

```
STOCKER_ALLOWED_HOSTS=stocks.example.net
STOCKER_SECRET_KEY=a long passphrase of your own
```

Those four are the ones `docker-compose.yml` hands on to stocker. Any other
variable of the table needs a line of its own under `environment:` in that
file, for example `STOCKER_PUBLIC_URL: http://192.168.1.20:7865`: in `.env`
alone it never reaches stocker.

With plain Docker, pass each one with `-e`, for example
`-e STOCKER_ALLOWED_HOSTS=stocks.example.net`.

### A password

stocker asks for no password until you set one, with `STOCKER_PASSWORD` or
`STOCKER_PASSWORD_HASH`. It is set where stocker is started and never on a
page; the "Access" section of Settings says whether one is set.

`STOCKER_PASSWORD_HASH` keeps the password itself out of your compose file.
Have stocker make the hash, which asks for the password twice without showing
it, or reads it from a pipe:

```bash
docker compose exec stocker stocker password hash
```

The first line it prints is the hash, and starts `scrypt:16384:8:1:`. Put that
line after `STOCKER_PASSWORD_HASH=` exactly as it is printed, in `.env`, in a compose file
or in a shell: it has no `$` in it, so nothing in it needs escaping or
doubling. Then start stocker again; with Compose that is `docker compose up -d`
once more. A plain `STOCKER_PASSWORD` that has a `$`
in it is another matter: Compose reads `$` as the start of a variable's name,
and stocker is then given a different password from the one you wrote. Use
the hash for such a password.

What a password does:

- Every page and the API are closed to a browser that has not typed it. Only
  the sign-in page, `/static/`, `/chrome/look.css` and `/healthz` answer
  without it. A script reads the API with an access token
  ("Notifications for a script" above).
- A browser stays signed in for 30 days (`STOCKER_SESSION_DAYS`). "Sign out"
  ends that for the one browser, and changing the password ends it for all of
  them.
- After 5 wrong passwords from one address within 5 minutes, that address is
  made to wait. Behind a reverse proxy every browser has the proxy's address
  and they wait together.

What it does not do:

- It does not make stocker safe on the open internet. It is one password with
  no second step, the count of wrong tries is kept in memory and is forgotten
  when stocker restarts, and over plain `http://` the password and the cookie
  cross your network unencrypted. Keep stocker on a home network or behind a
  VPN all the same.
- It does not encrypt anything. Whoever can read the data folder can read
  everything in it without the password. The addresses and keys you save are
  encrypted only when `STOCKER_SECRET_KEY` is set, as the next part says;
  without it they rely on the permissions of the data folder.
- It does not protect a file you take out. A backup or an export is as open
  as the place you keep it in.
- It does not change which addresses stocker answers to
  ("Which addresses it answers to" above), or what the command line can do:
  whoever can run `stocker` on the machine needs no password.

A data source that needs an API key can be given it in a variable named
`STOCKER_<SOURCE>_API_KEY`, with the source's name in capital letters; a key
you save in stocker itself is used instead of the one in the variable.

### `STOCKER_SECRET_KEY`

A notification address often contains a password or a private token, and an
API key for a data source is a secret too. When `STOCKER_SECRET_KEY` is set,
stocker encrypts each address and each API key you save in it with that
passphrase before storing them. Without it, addresses and API keys are stored
in plain form, protected only by the permissions on the files in the data
folder.

Keep the key somewhere safe. If you change or lose it, stocker can no longer
read the addresses and API keys it encrypted, and you will have to enter them
again.

## Your data

Under "Your data" on the Settings page, and from the command line, what you
keep in stocker can be taken out and brought in. No secret is in any file
unless you ask for it, and the stored password and the sign-ins never are.

### A backup, and restoring one

A backup is one file with everything stocker has stored: portfolios and
trades, dividends, watchlists, alerts, settings and the price history. It is
made while stocker runs. "Download a backup" saves it as
`stocker-backup-2026-03-04-1440.db`, named for the day and time in UTC, and
`stocker backup FILE` writes it to a file on the machine stocker runs on.

Your saved places for notifications, the keys of your data sources and your
access tokens are left out unless you tick "Include saved places, keys and
access tokens" or give `--with-secrets`; the download is then named
`stocker-backup-with-secrets-…`. Sign-ins and the password are never in a
backup, so everybody signs in again after a restore. When `STOCKER_SECRET_KEY`
is set, the saved places and keys in a backup are encrypted with it, and only
a stocker started with the same key can read them.

In the container, write the backup into the data folder, which is the folder
you mounted:

```bash
docker compose exec stocker stocker backup /data/stocker-backup.db
```

Restoring is a command, never a page, because the database cannot be changed
under a stocker that is running:

```bash
docker compose stop stocker
docker compose run --rm stocker stocker restore /data/stocker-backup.db
docker compose up -d
```

The container reads the backup from the data folder, so put the file there
first; it is only read. Stop every stocker that uses the data folder, one
started with `STOCKER_SCHEDULER_ENABLED=false` included: `stocker restore`
refuses while one runs. It checks the file before it touches anything, and refuses one that is
not a whole stocker database or that a newer stocker made; a backup from an
older stocker is brought up to date. The database that was there is kept
beside the new one, as `stocker.db.before-restore-20260304-144000`. Restored
into an empty data folder, there is none to keep.

After a restore the alerts are as they were when the backup was made, so one
can fire again for a crossing you were already told of since then. A
notification that was still waiting to be sent when the backup was made is
not sent after a restore: the log shows it as not delivered, and says why.

A restore from a backup made with secrets brings back every access token the
backup held, and each works again, also any you deleted after the backup was
made. `stocker restore` lists them by name and last four characters: delete
any you no longer use, under Access in Settings.

### A JSON export

"Download an export" saves what you made and set as one JSON file, named like
`stocker-export-2026-03-04-1440.json`: portfolios and trades, the dividends
you added, confirmed or ignored, the splits of your stocks, watchlists, pinned
stocks, alerts and settings. It holds no prices, no history and no exchange
rates. Every amount in it is text, with every digit you typed.

The addresses of your saved places and the saved keys of your data sources are
left out unless you tick the box. **In an export they are plain text**, as you
typed them, whether or not `STOCKER_SECRET_KEY` is set: anyone who has that
file can read and use them. Access tokens, sign-ins, the password and a key
given in an environment variable are never in an export.

An export is brought in on the same page ("Bring in an export") or with
`stocker import FILE.json`, and only into a stocker that has no portfolio,
trade, watchlist, pinned stock or alert yet: whole or not at all. In the first
steps of a new stocker, leave the portfolio's name empty if you mean to bring
one in. A file of 20 MB at most. Its settings take the place of the ones there.
Every alert comes in paused, for you to switch on the ones you still want. A
saved place comes in only when the file has its address, and switched off when
that stocker has a saved place already. No data source is asked for anything
while the file is read and written. [docs/money.md](docs/money.md) says what
an import does to trades, splits and alerts, under "Bringing trades in".

### Trades from a CSV file

"Export trades as CSV" on Holdings and in Settings saves your trades as a table
a spreadsheet opens, one row a trade, of one portfolio or of all. A text cell
that a spreadsheet would run as a formula is written with a `'` before it.

"Import trades from a CSV file" (`/import`) adds the trades of a file to a
portfolio. The file's first line heads its columns, and you say which column
is which, so a file from a broker or a spreadsheet will usually do as it is:

| Column | Needed | What it holds |
|---|---|---|
| `symbol` | Yes | The stock with its exchange, `XLON:VOD`; or its ticker alone, with the exchange in a column of its own or when exactly one stored stock has that ticker. Nothing is guessed from a search. |
| `date` | Yes | The day of the trade: `2026-03-04`, or day or month first with `/`, `.` or `-`. |
| `quantity` | Yes | How many. |
| `price` | Yes | The price of one, in the stock's own currency. |
| `side` | No | `buy`, `sell` or `received`. Without the column, a row is a buy, or a sell when its quantity is below zero. |
| `exchange` | No | The exchange's market identifier code, for a file that has only tickers. |
| `fees`, `fee currency` | No | The fees, and their currency when it is not the stock's. |
| `paid currency`, `paid total`, `fx rate` | No | What you really paid in another currency, as the trade form takes it. |
| `note` | No | A note to yourself. |
| `portfolio` | No | The name of the portfolio a row goes into, when it is not the one you chose. It must be there already. |

A file to start from, with made-up stocks, is on the first step ("Download a
sample file"):

```
symbol,date,side,quantity,price,fees,note
XLON:ZZZA,2026-01-05,buy,20,50.00,1.50,A made-up stock: put your own trades in place of these rows
XLON:ZZZA,2026-02-02,buy,20,70.00,1.50,
XLON:ZZZA,2026-03-02,sell,10,80.00,1.50,
XNAS:ZZZB,2026-01-12,buy,5,120.25,0,
```

Its stocks are made up, so no data source knows them, and the preview leaves
every row out until you put your own trades in their place.

The file may be separated by commas, semicolons or tabs, and be written in
UTF-8 or as Windows writes it. It can be 2 MB at most, with 2,000 rows, 40
columns, 1,000 characters in a cell and 100 different stocks. A file that was
sent is kept in the data folder, under `imports/`, until it is brought in,
until you choose "Start again", or for 24 hours; no more than 20 are kept.

Three things are asked and never assumed. Whether the dates are day first or
month first, and whether the decimal sign is a point or a comma, are each
asked when the file can be read two ways. Whether prices are in pounds or in
pence is asked when one of the file's stocks is quoted in pence, unless the
file has exactly the columns stocker writes its own CSV with, which is in
pounds. That answer is on the page again when you go back from the preview
with "Change the columns", and can be changed there. Then every row is shown
with what would become of it. A row equal to a trade that is already there is left out, so the
same file brought in twice adds nothing the second time. A row that cannot be
read, or that no typed trade could be (a sell of more than is held), is left
out with its line and the reason. The rest come in together, or none does.
Bringing trades in fires no alert and arms none.

Once a file is in, stocker shows a page of its own that says how many trades
came in and how many rows were left. Reloading that page brings nothing in a
second time. stocker remembers what the last 20 imports did until it is
restarted; after that the page says the result is no longer kept, and what was
brought in is on Holdings as before. The same holds for a JSON export brought
in on the Settings page.

`stocker trade import FILE.csv --portfolio NAME` does the same from the command
line, with `--date-form`, `--decimal` and `--pence-in` for the three questions:
where the file leaves one open and its option is not given, the command stops
and names the option. A file with the columns of stocker's own CSV of trades
has its prices in pounds always, and `--pence-in pence` is refused for it. It
reads the columns by their headings and cannot be told which is which: a file
whose headings it does not know is brought in on the page, or has its headings
renamed. It ends with:

| Exit code | When |
|---|---|
| `0` | A row came in. Or none did because every row that could was already there: the file was brought in before. Or it was a `--dry-run`, whatever it showed, rows that cannot be brought in included. |
| `1` | No trade was written. Nothing could come in and nothing was already there: every row was refused. Or the file, the portfolio or an option was at fault; when the fault is found only once the rows are looked at, as a missing `--pence-in` is, a stock looked up for them may have been stored, as after a `--dry-run`. Or what is stored changed between showing the rows and writing them: run the command again. |
| `2` | The command was mistyped. |

`--dry-run` writes no trade, and is not without effect: a stock the file names
that stocker has not stored yet is stored, and the splits and dividends of the
file's stocks are fetched and stored, since each row is judged by them. The
import page does the same when it shows the rows.

## Command line

Besides `stocker serve`, the `stocker` command can show what the data providers
say, set them up, and keep your portfolios and their trades. Each command does one thing and exits: with 0 when it
worked, with 1 when something could not be had (the reason is one sentence on
standard error), with 2 when it was mistyped. It can run beside a running
stocker. In the container, put `docker compose exec stocker` in front.

An instrument is written as its exchange's market identifier code, a colon and
the ticker: `XTKS:7203`, `XLON:VOD`. What trades on no exchange has a venue of
its own: `CRYPTO:BTC-USD`, `FX:GBPJPY`, `INDEX:FTSE`, `FUND:VFIAX`. A symbol
exactly as one provider writes it goes under that provider's name in capitals:
`YFINANCE:VOD.L`.

| Command | What it does | Example |
|---|---|---|
| `stocker quote CANONICAL…` | The current price of each instrument, with its time and source | `stocker quote XLON:VOD CRYPTO:BTC-USD` |
| `stocker fx BASE QUOTE [--on YYYY-MM-DD]` | An exchange rate, now or for a day, with the day it is from | `stocker fx GBP JPY --on 2026-11-06` |
| `stocker history CANONICAL [--interval 1d\|30m\|5m] [--days N]` | Price history, split-adjusted (30 days of daily prices unless told) | `stocker history XETR:SAP --days 5` |
| `stocker splits CANONICAL` | Share splits | `stocker splits XNAS:TSLA` |
| `stocker dividends CANONICAL` | Dividends per share, as paid | `stocker dividends XLON:VOD` |
| `stocker search QUERY [--limit N]` | Instruments by name or ticker, each with the way to write it | `stocker search toyota` |
| `stocker providers` | Every provider: whether it is in use, its key (masked), what it can do | `stocker providers` |
| `stocker providers key ID [--clear]` | Save a provider's API key and try it, or forget it | `stocker providers key finnhub` |
| `stocker providers enable\|disable ID` | Switch a provider on or off | `stocker providers enable open_er_api` |
| `stocker providers chain CAPABILITY [ID…] [--exchange MIC \| --kind KIND] [--reset]` | Show, save or put back to the default which providers are asked, in order | `stocker providers chain fx_live frankfurter yfinance` |
| `stocker providers limits ID [--per-minute N] [--burst N]` | Show or set how often a provider may be asked | `stocker providers limits yfinance --per-minute 20` |
| `stocker providers test ID [SYMBOL]` | Try a provider and say what works | `stocker providers test yfinance VOD.L` |
| `stocker instruments repair [--all]` | Work out the exchange and ticker of stored instruments that lack them | `stocker instruments repair` |
| `stocker instruments link CANONICAL PROVIDER SYMBOL` | Tell stocker what a provider calls a stored instrument | `stocker instruments link XNAS:AAPL finnhub AAPL` |
| `stocker exchanges` | The exchanges stocker knows, and whether each is open now | `stocker exchanges` |
| `stocker portfolio [list]` | Every portfolio, how it works out cost, and how many trades it has | `stocker portfolio` |
| `stocker portfolio add NAME [--method fifo\|average]` | Add a portfolio (first in, first out unless told) | `stocker portfolio add "Broker A"` |
| `stocker portfolio method NAME fifo\|average` | Change how a portfolio works out the cost of shares you sold | `stocker portfolio method "Broker A" average` |
| `stocker portfolio rename OLD NEW` | Give a portfolio another name | `stocker portfolio rename "Broker A" Pension` |
| `stocker portfolio delete NAME [--with-trades]` | Delete a portfolio; one with trades only when told | `stocker portfolio delete Pension --with-trades` |
| `stocker trade add PORTFOLIO CANONICAL buy\|sell\|received YYYY-MM-DD QUANTITY PRICE [--fees N] [--fee-currency CCY] [--paid-currency CCY] [--paid-total N \| --fx-rate N] [--note TEXT]` | Add a trade, storing the instrument if it is new and fetching the splits of a share or fund first | `stocker trade add "Broker A" XLON:VOD buy 2026-11-06 100 0.7256 --fees 5` |
| `stocker trade list [PORTFOLIO] [CANONICAL]` | Trades as they were traded, with what each is now after any split | `stocker trade list "Broker A"` |
| `stocker trade delete ID` | Delete a trade, unless a sell needs the shares it bought | `stocker trade delete 12` |
| `stocker trade import FILE.csv --portfolio NAME [--date-form iso\|dmy\|mdy] [--decimal point\|comma] [--pence-in pounds\|pence] [--dry-run]` | Bring in the trades of a CSV file, as the import page does: every row is shown with what becomes of it, a row equal to a trade already there or one that cannot be brought in is left out with its line and why, and the rest come in, all or none. Where the file does not say how its dates or numbers are written, or whether the prices of a share quoted in pence are in pounds or in pence, the option has to be given: nothing is assumed. `--dry-run` shows it all and brings no trade in. A file of 2 MB and 2,000 rows at most. The exit codes are under [Trades from a CSV file](#trades-from-a-csv-file) | `stocker trade import ~/trades.csv --portfolio "Broker A" --dry-run` |
| `stocker holdings [PORTFOLIO] [--in CCY]` | What is held, what it cost and what it has gained, for one portfolio or all, with the totals | `stocker holdings "Broker A" --in GBP` |
| `stocker settings` | Every setting below, as it is now | `stocker settings` |
| `stocker settings display-currency CCY` | Choose the currency holdings and gains are shown in (US dollars until told) | `stocker settings display-currency GBP` |
| `stocker settings count-dividends on\|off` | Count the dividends received in the gains shown, or not | `stocker settings count-dividends on` |
| `stocker settings theme light\|dark\|system` | Choose whether the pages are light or dark, or follow the device you read them on (light until told) | `stocker settings theme dark` |
| `stocker settings colours green-up\|red-up` | Choose the colour a rise is shown in: green with a fall in red, or red with a fall in green (green until told) | `stocker settings colours red-up` |
| `stocker settings time-zone ZONE` | Choose the time zone times are shown in, by its name (UTC until told) | `stocker settings time-zone Europe/London` |
| `stocker settings sold-line on\|off` | Show the line for shares you sold, or leave it off (shown until told) | `stocker settings sold-line off` |
| `stocker settings exchanges hide\|show MIC` | Hide an exchange from the markets shown, or show it again (none is hidden until told) | `stocker settings exchanges hide XLON` |
| `stocker settings alert-defaults spend\|keep [--margin N] [--cooldown MINUTES]` | Choose what a new alert starts with: `spend`, it fires once, or `keep`, it keeps alerting. For one that keeps alerting, `--margin` is how far back across its target the price has to move before the alert is armed again, in percent of the target from 0 to 50, and `--cooldown` the least number of minutes between two firings, from 0 to 10080. What you leave out stays as it is, and no alert you already have is changed (fires once, 2% and 60 minutes until told) | `stocker settings alert-defaults keep --margin 3 --cooldown 30` |
| `stocker split add CANONICAL YYYY-MM-DD RATIO` | Add a split no provider reported, new shares for old | `stocker split add XNAS:TSLA 2022-08-25 3-for-1` |
| `stocker split correct CANONICAL YYYY-MM-DD RATIO [--two-splits]` | Change the ratio of a stored split. `--two-splits` when one of the same ratio already applies within 7 days and they really are two | `stocker split correct XLON:VOD 2026-03-02 1-for-10` |
| `stocker split ignore CANONICAL YYYY-MM-DD` | Stop a stored split from applying, without deleting it | `stocker split ignore XNAS:TSLA 2022-08-25` |
| `stocker split restore CANONICAL YYYY-MM-DD [--two-splits]` | Make an ignored split apply again. `--two-splits` as for `correct` | `stocker split restore XNAS:TSLA 2022-08-25` |
| `stocker split sync CANONICAL` | Fetch and store the splits and dividends of a stored instrument now | `stocker split sync XNAS:TSLA` |
| `stocker sync` | Do now, however lately it was last done, what stocker does by itself once a day: fetch the splits and dividends of everything you hold, watch, pin or have an alert on, then bring its stored daily prices up to date | `stocker sync` |
| `stocker dividend [list] [PORTFOLIO]` | Every dividend entry: what it was worked out from, what was received, and whether it is an estimate | `stocker dividend list "Broker A"` |
| `stocker dividend confirm ID TOTAL [--currency CCY] [--tax N] [--paid YYYY-MM-DD]` | Say what you really received for an entry, which confirms it | `stocker dividend confirm 3 21.93 --paid 2026-06-10` |
| `stocker dividend ignore ID` | Leave an entry out of the dividends received, without deleting it | `stocker dividend ignore 3` |
| `stocker dividend restore ID` | Make an ignored entry count again | `stocker dividend restore 3` |
| `stocker dividend add PORTFOLIO CANONICAL EX-DATE PER-SHARE SHARES TOTAL [--currency CCY] [--received-currency CCY] [--tax N] [--paid YYYY-MM-DD]` | Add a dividend no provider reported | `stocker dividend add "Broker A" XLON:VOD 2026-06-04 0.0225 1000 22.50` |
| `stocker dividend delete ID` | Delete a dividend entry you added | `stocker dividend delete 4` |
| `stocker watchlist [list]` | Every watchlist, and how many instruments are on it | `stocker watchlist` |
| `stocker watchlist add NAME` | Add a watchlist, with nothing on it yet | `stocker watchlist add Tech` |
| `stocker watchlist rename OLD NEW` | Give a watchlist another name | `stocker watchlist rename Tech Chips` |
| `stocker watchlist delete NAME` | Delete a watchlist and what is on it; no instrument is deleted | `stocker watchlist delete Chips` |
| `stocker watchlist put NAME CANONICAL [--note TEXT]` | Put an instrument at the end of a watchlist, storing it if it is new; one already on it stays as it is | `stocker watchlist put Tech XNAS:AAPL --note "wait for 180"` |
| `stocker watchlist drop NAME CANONICAL` | Take an instrument off a watchlist; it stays stored | `stocker watchlist drop Tech XNAS:AAPL` |
| `stocker watchlist show [NAME]` | What is on one watchlist, or on any of them (each instrument once), each with its price now | `stocker watchlist show Tech` |
| `stocker backup FILE [--with-secrets]` | Write a backup of the database to a file, while stocker runs or not. Saved places for notifications, keys of data sources and access tokens are left out unless `--with-secrets` is given; sign-ins and the password are never in it | `stocker backup ~/stocker-backup.db` |
| `stocker restore FILE` | Put a backup in the place of the database. **Stop every stocker that uses this data folder first**, one run with `STOCKER_SCHEDULER_ENABLED=false` included; it refuses while one runs. The database that was there is kept beside the new one as `stocker.db.before-restore-<date>-<time>` | `stocker restore ~/stocker-backup.db` |
| `stocker password hash` | Print what `STOCKER_PASSWORD_HASH` takes for a password, which is asked for twice without being shown, or read from a pipe. It is never given on the command line. Nothing is stored | `stocker password hash` |
| `stocker import FILE.json` | Bring a JSON export that stocker wrote into a stocker with nothing in it yet (no portfolio, trade, watchlist, pinned stock or alert): whole or not at all. Its settings take the place of the ones here, every alert comes in paused, and no data source is asked for anything. A file of 20 MB at most | `stocker import ~/stocker-export.json` |

### Portfolios and trades

A portfolio is a named set of trades, for example one for each broker. You
type in what you bought, sold and received, and stocker works out what you
hold, what it cost and what it has gained:

```bash
stocker portfolio add "Broker A"
stocker trade add "Broker A" XLON:VOD buy 2026-11-06 100 0.7256 --fees 5
stocker trade add "Broker A" XETR:SAP buy 2026-11-06 4 210 --paid-currency GBP --paid-total 745.50
stocker holdings "Broker A" --in GBP
```

[docs/money.md](docs/money.md) explains every figure these commands print,
with a worked example each: what a cost is and when it is exact or estimated,
how a gain divides into what came from the share price and what came from
exchange rates, the two ways of working out the cost of shares you sold, how
splits and dividends are applied, what each mark beside a figure means, and
where a figure can be wrong.

A quantity, a price or an amount given to `stocker trade add` is written with a
full stop and no grouping (`1234.56`), whatever the locale, and is stored as
typed: up to 18 decimal places, never rounded. A price is in the major unit of
the instrument's currency: pounds, never pence.

`stocker holdings` works its figures out afresh each time, from the trades, the
splits, the price now and the exchange rates: none of them is stored. A gain
since you bought is shown with how much of it came from the share price and how
much from exchange rates, and the two always add up to the total as printed. A
cost that had to be worked out with the exchange rate of the day of the trade,
not from what you really paid, is marked `estimated`, and one from a rate too
recent to be settled `a recent day's rate, not final`. A figure that cannot be worked
out, for want of a price or of a rate, is never shown as zero: it is left out
of the totals, and a line under them says which holding and why. A rate is
asked for as the pair that is needed and is never worked out from the opposite
pair or from two others.

A split is stored once and applied each time a figure is worked out: trades stay
as they were traded. An alert's target is a price per share, so a split scales
it, and the target as you typed it is kept. A split is written new shares for
old: `3-for-1`, or `1-for-10` for a consolidation. One you add, correct, ignore
or restore stays as you left it, whatever a provider reports later, and the
stored price history of the instrument is fetched again. After each such change
the alert targets of the instrument are worked out again, from each target as
you typed it and the splits that now apply: ignoring a split takes it out of
them, and correcting one puts the corrected ratio in.

For each dividend of a share or a fund, each portfolio that held it when the
ex-date began has an entry: an estimate, the amount per share as it was paid
times the shares held that day, counted as they were counted then. The
estimates follow the trades and the splits: `stocker trade add`,
`stocker trade delete` and every `stocker split` command work them out again.
A dividend whose ex-date has not yet begun at the share's exchange has no entry
until it has. With `stocker dividend confirm` you say what you really
received, which is often less than the estimate because your broker withheld
some of it; with `stocker dividend ignore` an entry is left out; and
`stocker dividend add` stores one no provider reported. What you said of an
entry stays as you left it. A dividend is shown in another currency at the
exchange rate of the day it was paid, or of its ex-date when no pay date is
given, and is then marked `estimated`.

Sources disagree about the unit a dividend is in, so each estimate is put
beside the share's closing price of its ex-date. One that is less than 0.01% or
more than 50% of that price is marked `check this amount` in
`stocker dividend list` and is left out of the dividends received until you
confirm it, with the amount as it stands or corrected, or ignore it. One that
cannot be checked, for want of a closing price or of a rate, is counted.

`stocker holdings` shows the dividends received on a line of their own, beside
the gains: a dividend is never part of what a holding is worth. After
`stocker settings count-dividends on` they are counted in the gains instead, as
a part of their own: those of a holding you still have in the gain since you
bought, and those of one you sold all of in the gain from shares you sold.

On the day a split takes effect the price falls to a fraction of what it was,
which would set off an alert that waits for a fall. So before an alert on a
share or a fund fires, stocker fetches its splits if it has not done so yet
that day at the stock's exchange, or if the price is more than 40% away from the
previous close. The target is scaled first, and the alert fires only if the
price still meets it. If the splits cannot be fetched just then, the alert is
held back and tried again at the next check, for about an hour
(`STOCKER_SPLIT_GUARD_HOLD_MINUTES`): after that it fires on the price alone,
and its message says that its splits could not be checked. If no source in use has the
stock's splits at all, the alert fires on the price alone, and the log says so.
An alert that has fired and waits to be armed again has its splits fetched every
time before it is armed, and is not armed while they cannot be fetched, however
long that lasts: armed on a price from after a split, it would fire twice.

A split is announced too. When stocker first hears of a split that took effect
in the last 30 days, and you held the stock when it did or had an alert on it
whose target is a price you typed before that day,
it says so once: on the pages, and through every notification address you have
saved, as an alert is sent. It says how many shares you had and have, and how
many alert targets were moved. A message that could not be delivered is
recorded with its reason and tried again later, as an alert's is. Nothing is announced for a stock you only watch, for an old split met on
a stock's first fetch, or for a split you add, correct, ignore or restore
yourself. Whatever makes stocker fetch a stock's splits can be what announces
one: its daily fetch, the check before an alert fires, `stocker sync`,
`stocker split sync` and `stocker trade add`.

An API key is never given as an argument, where the shell's history and other
users of the machine could read it. `stocker providers key` asks for it without
showing what you type, or reads it from a pipe:
`stocker providers key finnhub < key.txt`. Afterwards only its last four
characters are ever shown.

A search that finds nothing is not proof that there is nothing: providers
sometimes come back empty. Try again, or another spelling.

Where a source's terms ask for a credit, it is printed under the figures that
source gave. A running stocker reads what `stocker providers` changed when it
next starts; the same change made on the Settings page is in force at once.

## Opening hours of exchanges

stocker knows when each stock exchange is open: its holidays, the days it
closes early, its lunch break if it has one, and its own daylight saving. The
hours come from the exchange_calendars library, which is installed with
stocker; nothing is fetched for them. `stocker exchanges` shows each exchange
as open, on its lunch break, closed or closed for a holiday, with the time
that next changes in the exchange's own time zone. It takes a few seconds,
because every calendar is read.

Where stocker cannot know, it says "opening hours unknown" and why. It never
guesses that an exchange is open.

- **No calendar.** stocker follows none for six exchanges in the table: Qatar
  (`DSMD`), Dubai (`XDFM`), Hanover (`XHAN`), Kuwait (`XKUW`), Munich (`XMUN`)
  and Ho Chi Minh City (`XSTC`). The library has none for five of them. It has
  one for Dubai, new in the version stocker installs, which stocker does not
  use yet.
- **The calendar could not be read.** The library has a calendar but cannot
  build it. As this is written it builds every calendar stocker follows. When
  one fails, stocker's log names it once.
- **The calendar ends before now.** A calendar is read when it is first
  needed and runs about a year ahead: restart stocker to read it afresh. A
  few calendars in the library stop at the end of the year they were written
  in, and need a newer version of the library to go on. With the version
  stocker installs (exchange_calendars 4.13.4), five exchanges have a calendar
  that ends on 31 December 2026: Bombay (`XBOM`), the National Stock Exchange
  of India (`XNSE`), Singapore (`XSES`), Shanghai (`XSHG`) and Shenzhen
  (`XSHE`). From 1 January 2027 they read "opening hours unknown", and an
  alert on one of their stocks is judged on every fresh price, whether or not
  the exchange was trading when the price was made. Every other calendar
  reaches at least 28 February 2027.

"Open" always means the regular session. Since 6 December 2026, Nasdaq, NYSE
Arca, Cboe EDGX, MEMX and 24X also trade overnight, from 21:00 to 04:00
Eastern Time, on the five nights from Sunday evening to Friday morning. The
regular session, from 09:30 to 16:00 Eastern Time, and the official close are
unchanged. stocker follows the regular session, for the status it shows and
for alerts. When this was written (December 2026), Yahoo Finance had no
overnight prices, so overnight moves do not reach stocker.

Crypto trades on no exchange and never has opening hours.

### Your own closed days and hours

If a calendar is wrong, or an exchange announces a closure the library does
not have yet, put the days in a file named `calendars.toml` in the data
folder (`data/calendars.toml`) and restart stocker:

```toml
[XLON]
closed = ["2026-12-28"]          # whole days with no trading

[XLON.hours]
"2026-12-24" = "08:00-12:30"     # that day's hours, in the exchange's own time
```

Each section is named by the exchange's code, as `stocker exchanges` lists
them. A day under `closed` has no trading. A day under `hours` trades for
exactly those hours, with no lunch break, and that opens a day the calendar
has closed. A day named in both is closed. Every other day follows the
calendar.

You can give days to an exchange whose opening hours are unknown too: the
days you name are then known, and every other day stays unknown.

If `calendars.toml` cannot be read, or anything in it is not a date or a pair
of times with the end after the start, stocker ignores the whole file, uses
the calendars alone, and says so once in its log, naming the fault. A section
for a code stocker does not know is skipped with a warning, and the rest is
used.

stocker closes Bucharest on 6 and 7 January itself. They have been public
holidays in Romania since 2024, and the library has them as trading days.
It also closes single days an exchange announced after the library was
written: Bangkok on 16 December 2026, a special holiday of the Stock Exchange
of Thailand, and Bucharest on 24 and 31 December 2026, by decision of its
exchange. Hours you give one of those days in `calendars.toml` open it, as
they open any closed day.

## Data sources

Prices come from Yahoo Finance through the unofficial yfinance library. They are for your personal use, may be delayed or wrong, and you are responsible for how you use them. stocker ships no market data.

Everything stocker shows is fetched by your own copy, from your own machine,
and every figure is labelled with the source it came from. Yahoo is also
where price history, splits, dividends and current exchange rates come from.
stocker asks it seldom, and stays away for a while when it refuses.

Exchange rates for past dates come from Frankfurter. The Currency API by fawazahmed0 (CC0) is the backup. Neither needs a key or asks for a credit. If neither has a rate, Yahoo is asked last.

ExchangeRate-API's open endpoint is an optional backup, off by default. When it is on, stocker shows the credit 'Rates By Exchange Rate API' and never passes its rates on. The credit links to <https://www.exchangerate-api.com>. Its terms require both.

CoinGecko is an optional source for crypto prices that needs your own free key. When it is on, stocker shows 'Price data by CoinGecko' beside those prices, keeps them for at most 24 hours and never stores them as price history. The credit links to <https://www.coingecko.com>. Its terms require the credit and the 24-hour limit.

Finnhub is an optional source that needs your own key. stocker offers only what your key can do. It covers shares listed in the United States. Its terms allow personal use only and forbid passing its data on.

CoinGecko and Finnhub are built from their published documentation. This
project had no key for either, so neither has been tried against the real
service yet.

The three optional sources are never asked for anything unless you switch
them on or give them a key. You are responsible for keeping to the terms of
each source you use.

- [docs/providers.md](docs/providers.md): every source, its limits and
  terms, the exchanges stocker knows, and how to add a source.
- [docs/polling.md](docs/polling.md): how often stocker asks, and how to
  change it.
- [docs/money.md](docs/money.md): how cost, gains, splits and dividends are
  worked out.

stocker is not financial or tax advice and never places trades.

## Tests

`uv run pytest` runs the tests that need nothing but this checkout. Two kinds
are left out unless asked for by name:

- `uv run pytest -m browser` opens every page in a real browser, at phone and
  laptop width and in both themes, against a stocker started on the fake
  provider's made-up prices. It needs the stylesheet built
  (`scripts/fetch_tailwind.sh`, then the `bin/tailwindcss` command written at
  the top of that script) and Chromium fetched once: `uv run playwright install
  chromium`. The browser is a tool for these tests only and is not in the
  image.
- `uv run pytest -m live` asks a real price source, and is for checking that
  a source still answers as stocker expects.

## Licence

stocker is released under the MIT licence: see [LICENSE](LICENSE).

It is built on other people's work. The licences of everything that ships in
the image are in [THIRD_PARTY_LICENSES](THIRD_PARTY_LICENSES).
Two libraries in it, libidn2 and libiconv, are under the GNU LGPL: the last
section of that file, "Corresponding source for LGPL components", says how to
put your own build of them in the image. Their source is attached to every
release: the source archives for each version of the image are attached to
that version's GitHub release, at
<https://github.com/Greatdane/stocker/releases>.

The scripts and fonts stocker serves are kept in this repository, under
`src/stocker/web/static/`, each with its sha256 in a `CHECKSUMS` file beside
it; no page loads anything from another site. The fonts are IBM Plex Sans,
cut down to Latin, and IBM Plex Sans JP in two weights, whole, which a browser
fetches only for a page with Japanese in it; both are under the SIL Open Font
License 1.1. The chart library is a cut-down
build of Apache ECharts made by `scripts/echarts/build.sh`. Node is needed only
to remake that file, never to build, test or run stocker. No icon set is
bundled: the few icons on the pages, and the Unraid icon in `unraid/`, are
drawn for stocker and are under its own MIT licence.

How to work on stocker, and what never goes into the repository, is in
[CONTRIBUTING.md](CONTRIBUTING.md).
