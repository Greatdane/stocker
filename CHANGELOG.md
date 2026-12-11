# Changelog

Every release of stocker, the newest first. The form is that of
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the versions
follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## 0.1.0 — 2026-12-10

The first release.

### Added

- The pages: a dashboard, a stock's own page with its chart, the holdings of your portfolios, watchlists, price alerts, the notification log and a Settings page, at phone and laptop width, in a light and a dark look.
- Alerts on the price rising to a target, falling to one, or moving by a percentage within a day, which can follow your cost and can keep alerting after they fire.
- Where an alert is sent: the bell at the top of every page, and ntfy, email, Telegram, a webhook or any other service Apprise supports, each with "Send a test", and a notification that could not be sent tried again.
- Portfolios of trades, with what each holding cost and has gained, in the currency you paid in or yours, worked out by FIFO or by average cost.
- Splits and dividends, fetched once a day and confirmed, corrected or ignored by you, and applied to what you hold and to your alerts.
- Data sources: Yahoo Finance through yfinance for prices, Frankfurter and the Currency API for past exchange rates, and ExchangeRate-API, CoinGecko and Finnhub as optional sources that are off until you switch them on; every figure says which source it came from, and the README gives each source's terms.
- The opening hours of stock exchanges, from exchange_calendars, so an alert waits for its exchange to be open.
- Single closed days that an exchange announced after exchange_calendars 4.13.4 was written, read as holidays: Bangkok on 16 December 2026, and Bucharest on 24 and 31 December 2026. Your own `data/exchanges.toml` can keep them, replace them or remove them.
- "Open" means the regular session everywhere. The overnight session that Nasdaq, NYSE Arca, Cboe EDGX, MEMX and 24X began on 6 December 2026 changes neither the status shown nor when an alert is judged, and when this was written (December 2026), Yahoo Finance had no overnight prices.
- A password every page asks for once it is set, and access tokens for reading notifications from a script.
- A backup and its restore, a JSON export and its import, and trades brought in from a CSV file.
- An image for amd64 and arm64, `ghcr.io/greatdane/stocker:0.1.0` and `:0.1`, that runs as a user other than root and listens on port 7865, and a template for Unraid.

### Known limits

- The calendars of Bombay, the National Stock Exchange of India (NSE), Singapore, Shanghai and Shenzhen end on 2026-12-31 in exchange-calendars 4.13.4, the version stocker installs. From 1 January 2027 those exchanges read "opening hours unknown" until a newer version goes on, and an alert on one of their stocks is judged on every fresh price.
- Dubai is not followed in 0.1.0, because its calendar in exchange-calendars 4.13.4 also ends on 2026-12-31; it reads "opening hours unknown".
