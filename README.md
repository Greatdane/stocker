# stocker

stocker is a stock dashboard you run yourself, on your own computer or home
server. You tell it a share and a price, and it tells you when the price rises
or falls to it: on the page, and on your phone or wherever else you choose,
through any of the services [Apprise](https://github.com/caronc/apprise)
supports (ntfy, Pushover, email and many more). Everything it knows stays in
one folder on your machine.

The code lives at <https://github.com/Greatdane/stocker>.

## Status

Early: price alerts only. Portfolios, charts, watchlists and the rest are
planned and not built yet.

## Run it

You need Docker. There are no published images yet, so you build the image on
your own machine; published, versioned images will come later.

**stocker has no login.** Anyone who can reach its port can read and change
everything in it. Run it only on a home network or behind a VPN, and never
expose the port to the internet: do not forward it on your router, and do not
put it behind a public address.

### With Docker Compose

```bash
git clone https://github.com/Greatdane/stocker.git
cd stocker
mkdir -p data
sudo chown 1000:1000 data    # Linux only, see "The data folder" below
docker compose up -d --build
```

Then open <http://localhost:8080>, or `http://<your server's address>:8080`
from another device.

`docker-compose.yml` offers two ways to publish the port. Use one:

| Line in `docker-compose.yml` | Use it for | Who can open stocker |
|---|---|---|
| `"8080:8080"` (the default) | A home server | Any device on your network |
| `"127.0.0.1:8080:8080"` | A single machine | Only the computer it runs on |

### With plain Docker

```bash
docker build -t stocker:dev .
mkdir -p data
sudo chown 1000:1000 data    # Linux only
docker run -d --name stocker --restart unless-stopped \
  -p 8080:8080 -v "$PWD/data":/data stocker:dev
```

Write `-p 127.0.0.1:8080:8080` instead if only this computer should reach it.

The image builds and runs on both amd64 and arm64 machines.

### The data folder

Everything stocker stores is in the folder mounted at `/data`: back up that
folder and you have backed up stocker.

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

### Which addresses it answers to

Because there is no login, stocker accepts requests only when they are
addressed to a home-network name or address, and refuses the rest:

- names without a dot, such as `localhost` or `homeserver`;
- names ending in `.local`, `.lan`, `.home.arpa` or `.internal`;
- private and local addresses, such as `192.168.1.20`, `10.0.0.5` or
  `127.0.0.1`.

If you reach stocker by any other name, for example through a VPN's own
domain or a reverse proxy, add that name to `STOCKER_ALLOWED_HOSTS` and
restart stocker.

## Settings

stocker is set up with environment variables. All of them are optional.

| Variable | Default | What it does |
|---|---|---|
| `STOCKER_DATA_DIR` | `data` (`/data` in the image) | The folder that holds the database. |
| `STOCKER_ALLOWED_HOSTS` | none | Further host names or addresses to accept requests for, separated by commas. An entry that starts with a dot, such as `.example.net`, accepts every name ending in it. |
| `STOCKER_SECRET_KEY` | none | A passphrase used to encrypt the notification addresses you save. See below. |
| `STOCKER_ALERT_INTERVAL_SECONDS` | `120` | How often, in seconds, prices are checked against your alerts. |
| `STOCKER_LOCALE` | `en_GB` | How numbers, money and dates are written, for example `en_US` or `de_DE`. |
| `STOCKER_PROVIDER` | `yfinance` | Where prices come from. `fake` gives made-up prices, for trying stocker out without Yahoo Finance. |
| `STOCKER_SCHEDULER_ENABLED` | `true` | Set to `false` to stop checking alerts. The pages still work. |

With Docker Compose, put `STOCKER_ALLOWED_HOSTS` and `STOCKER_SECRET_KEY` in a
file named `.env` beside `docker-compose.yml`:

```
STOCKER_ALLOWED_HOSTS=stocks.example.net
STOCKER_SECRET_KEY=a long passphrase of your own
```

With plain Docker, pass each one with `-e`, for example
`-e STOCKER_ALLOWED_HOSTS=stocks.example.net`.

### `STOCKER_SECRET_KEY`

A notification address often contains a password or a private token. When
`STOCKER_SECRET_KEY` is set, stocker encrypts each address with it before
storing it. Without it, addresses are stored in plain form, protected only by
the permissions on the files in the data folder.

Keep the key somewhere safe. If you change or lose it, stocker can no longer
read the addresses it encrypted, and you will have to enter them again.

## Where the prices come from

Prices come from Yahoo Finance through the unofficial yfinance library. They are for your personal use, may be delayed or wrong, and you are responsible for how you use them. stocker ships no market data.

stocker is not financial or tax advice and never places trades.

## Licence

stocker is released under the MIT licence: see [LICENSE](LICENSE).

It is built on other people's work. The licences of everything that ships in
the image are in [THIRD_PARTY_LICENSES](THIRD_PARTY_LICENSES).
