# Data providers: what ships, and how to write one

A provider is a source of figures: prices, price history, splits, dividends,
exchange rates, or a company's market value and price to earnings. This page is for someone who wants to add one. It also
lists the providers that ship with stocker and the terms each one sets.

For how often stocker asks them, and how to change that, see
[polling.md](polling.md).

## 1. What a provider is

A provider is **one Python module** under `src/stocker/providers/` that
holds a class and a value named `SPEC`, plus **one line** naming that module
in `PROVIDER_MODULES` (in `src/stocker/providers/registry.py`). Adding a
provider needs nothing else. Outside `src/stocker/providers/`, a provider's
id appears in only two places, both by design: the default of the
`STOCKER_PROVIDER` setting in `src/stocker/config.py`, which is `yfinance`,
and the default chains in `src/stocker/services/provider_config.py`. A new
provider is put in neither: the user adds it to a chain. A test keeps it
that way.

### What it can do

Each thing a provider can do is a *capability*. Each capability is one
method. The method signatures are the protocols in
`src/stocker/providers/base.py`, and `METHOD_FOR` there maps each capability
to its method:

| Capability | Method | Returns |
|---|---|---|
| `quote` | `get_quotes(requests)` | A `QuoteBatch`: a price for each symbol that has one, and an error for each that has not. |
| `describe` | `describe(symbol)` | A `SymbolInfo`: name, kind, currency, exchange. |
| `search` | `search(query, limit)` | A list of `SearchHit`, best first. May be empty. |
| `history_daily` | `get_history(symbol, "1d", start, end)` | A `BarSeries`, oldest bar first, adjusted for splits and not for dividends. |
| `history_intraday` | `get_history(symbol, "30m" or "5m", start, end)` | The same, for bars shorter than a day. |
| `splits` | `get_splits(symbol, since)` | A list of `Split`, oldest first. |
| `dividends` | `get_dividends(symbol, since)` | A list of `Dividend`: the amount paid per share on the ex-date, not adjusted for later splits. |
| `fx_live` | `get_rates(base, quotes)` | A list of `FxRate`. A pair it has no rate for is left out. |
| `fx_historical` | `get_historical(base, quote, on)` | One `FxRate` for that day, or for the nearest earlier day it has, dated as the day it is really for. |
| `fundamentals` | `get_fundamentals(symbol)` | A `Fundamentals`: the market value, in the major unit of the currency named beside it, and the trailing price to earnings. Either is `None` when the source has none, and an answer with both `None` is still an answer. It carries the time the source answered. |

A provider does only the ones it declares. It never turns a rate round, and
never works one out through a third currency: it answers for the pair it was
asked about, or says it cannot.

### The errors, and what happens after each

A provider raises only the errors in `src/stocker/domain/errors.py`. The
router (`src/stocker/providers/router.py`) asks the providers of a *chain*
in order, and what it does next depends on the error:

| Error | Raise it when | What the router does |
|---|---|---|
| `SymbolNotSupported` | The source does not know the symbol, pair or day. | Asks the next provider. Nothing is held against this one. |
| `CapabilityNotSupported` | The source, or this key, cannot do this at all. | The same. |
| `RateLimited` | The source refused for asking too often. Pass `retry_after` if it said how long. | Leaves this provider alone for a while (longer after each refusal in a row), shows it as resting, asks the next. |
| `AuthError` | The source refused the key. | Counts one failure against it, asks the next. |
| `ProviderUnavailable` | No answer, a timeout, or an answer that cannot be read. | The same. |
| anything else | Never on purpose. | It is a bug, and is not caught. |

`get_quotes` is the one method that reports per symbol. A symbol that cannot
be priced goes in the batch's `failures` with its error, and the rest are
still returned. Raise from `get_quotes` only when the whole source is
unusable. If every symbol in a batch failed with an outage, a refused key or
a refusal for rate, the router counts that as one failure of the provider.

An unknown symbol is never an outage, and an outage is never an unknown
symbol. Getting this wrong matters: an outage reported as "unknown" is never
backed off from, and "unknown" reported as an outage makes a healthy source
look broken.

## 2. Write one, step by step

These are the steps the Finnhub and CoinGecko providers took. Each of them
added one module, one line, one contract case and its own tests, and changed
no other source file. Read `src/stocker/providers/fx/frankfurter.py` first:
it is the shortest complete example.

### Step 1: the module

Create `src/stocker/providers/market/<id>_provider.py` for prices, or
`src/stocker/providers/fx/<id>.py` for exchange rates. Start it with a
docstring that says where its facts come from (the source's documentation,
with addresses), what its terms are, and what is *not known*.

The class has three class attributes and a method for each capability:

```python
class ExampleProvider:
    id: ClassVar[str] = "example"  # lower-case letters, digits, underscores
    display_name: ClassVar[str] = "Example"
    requires_api_key: ClassVar[bool] = False

    def __init__(self, client: JsonClient, clock: Clock) -> None:
        self._client = client
        self._clock = clock

    async def get_rates(self, base: str, quotes: list[str]) -> list[FxRate]: ...
```

Every value it returns carries `source=self.id`.

### Step 2: build it from a `ProviderContext`

The spec's `factory` is given a `ProviderContext` and returns the provider.
The context holds:

| Field | Use |
|---|---|
| `throttle` | Await it once before **every** request you send. It keeps the provider inside its limits, and raises if the provider is resting after a refusal. Let what it raises pass through. |
| `http` | The shared `httpx.AsyncClient`. |
| `api_key` | The user's key, or `None`. The only place a key comes from. |
| `clock` | The time. Never call `datetime.now()` yourself: tests set the clock. |
| `settings` | The settings, for example `quote_batch_size`. |
| `exchanges` | The exchange table. |

For a source that speaks JSON over HTTP, use `JsonClient`
(`src/stocker/providers/http.py`). It awaits the throttle for you, sends one
request, and turns the answer into the right error: 429 becomes
`RateLimited` (with `retry_after` when the source names a number of
seconds), 401 and 403 become `AuthError`, 404 becomes `SymbolNotSupported`,
and everything else that is not a good answer becomes `ProviderUnavailable`.
Each error carries `status` and `body` for the provider that has to tell one
refusal from another. Neither is ever part of the message.

```python
def _build(context: ProviderContext) -> ExampleProvider:
    headers = {} if context.api_key is None else {"X-Example-Key": context.api_key}
    client = JsonClient(ExampleProvider.id, context.http, context.throttle, headers=headers)
    return ExampleProvider(client, context.clock)
```

Send a key in a header, never in the address.

### Step 3: numbers

- **Never a float.** Money, prices, amounts and rates are `Decimal`.
  `JsonClient` parses JSON with `parse_float=Decimal`, so a number arrives
  as the text the source sent. If you parse JSON yourself, do the same. No
  float may leave a provider, and the contract suite looks for one in
  everything you return.
- **Refuse what is not a usable number.** Zero, a negative number, NaN and
  infinity are not prices. `usable_rate` in `src/stocker/providers/fx/`
  checks this for a value `JsonClient` parsed.
- **Minor units.** Some markets quote in pence or cents. stocker stores
  every price in the major unit (pounds, not pence). Convert with `to_major`
  from `src/stocker/domain/minor_units.py`, which also gives the scale to
  put on a `SymbolInfo`. Refuse a currency code that `is_currency` rejects,
  with `SymbolNotSupported`: a price read in the wrong unit is a hundred
  times out, so never guess. For an exchange rate use
  `major_currency_or_none`, which refuses minor units too.
- **Market value.** It is in the major unit too, with its currency beside
  it. A source may quote a share in pence and still state the company's
  value in pounds, so find out which it does before you declare
  `fundamentals`: set the value beside the price times the number of shares.
  For a unit you could not check, return no market value. A figure a hundred
  times out is worse than none. Do not take a source's dividend yield:
  stocker works one out from the dividends it has stored.
- **Splits.** A split is two whole numbers. Use `split_ratio` from
  `src/stocker/domain/actions.py`, and leave out a row it refuses.

### Step 4: times

- Every time is timezone-aware.
- A quote's `as_of` is the time **the source gives** for the price, never
  the time you fetched it. stocker will not fire an alert on a price more
  than an hour old, and that rule only works if the time is real. A price
  that comes with no usable time is a failure for that symbol.
- An exchange rate's `rate_date` is the day the source says the rate is for,
  never the day that was asked for.
- `fetched_at` is `clock.now()`.

### Step 5: the `SPEC`

At the bottom of the module:

```python
SPEC = ProviderSpec(
    id=ExampleProvider.id,
    display_name=ExampleProvider.display_name,
    requires_api_key=ExampleProvider.requires_api_key,
    capabilities=frozenset({"fx_live"}),
    factory=_build,
    limits=Limits(per_minute=30, burst=5),
    terms_url="https://example.net/terms",
)
```

Every field:

| Field | Meaning |
|---|---|
| `id` | The provider's id. It is written on every figure, and is part of the name of the key's environment variable (`STOCKER_<ID>_API_KEY`). |
| `display_name` | The name people see. A proper noun, never translated. |
| `requires_api_key` | `True` if it cannot be used without a key. Such a provider is not built until the user saves one. |
| `capabilities` | The most it can do. Declare only what you have tested. |
| `factory` | The function that builds it from a `ProviderContext`. |
| `limits` | `Limits(per_minute, burst)`: how often it may be asked. Set them well under what the source allows. The user can change them with `stocker providers limits`. |
| `enabled_by_default` | `False` for a source that must be switched on by hand (`stocker providers enable`). Default `True`. |
| `credit` | A `Credit(text, url, where)` if the terms ask for one. `where` is `"beside_prices"` or `"settings"`. Default none. |
| `storage` | `"permanent"` (the default), or `"cache_24h"` if the terms forbid keeping the data longer than a day. |
| `redistributable` | `False` if the terms forbid passing the data on. Default `True`. |
| `terms_url` | Where the terms can be read. |
| `quote_cache_seconds` | The least time between two requests for the same price, when the source needs longer than the user's `STOCKER_QUOTE_CACHE_SECONDS`. Default none. |
| `pseudo_formats` | How it writes a symbol that trades on no exchange, by venue: `{"INDEX": "^{ticker}", "FX": "{ticker}=X", "CRYPTO": "{ticker}", "FUND": "{ticker}"}`. Leave a venue out if a symbol cannot be worked out from a ticker. |

Under the spec, add the type-checked proof that the class fulfils the
protocols it claims (see the `if TYPE_CHECKING:` block at the end of any
shipped provider). mypy then checks every signature.

Two optional extras, both in `base.py`:

- If what the provider can do depends on the user's key, give it `probe()`
  and `check()`. stocker then tries a key when it is saved and offers only
  what worked. Finnhub does this.
- If its key can be tried with one cheap `describe` call, name the symbol in
  a class attribute `probe_symbol`. CoinGecko does this.

### Step 6: the one line

Add the module's path to `PROVIDER_MODULES` in
`src/stocker/providers/registry.py`. That is the whole registration.

A registered provider is used once a chain names it. The user does that:
`stocker providers chain quote example yfinance`. The default chains are in
`DEFAULT_CHAINS` in `src/stocker/services/provider_config.py`, the one other
file allowed to name a provider. Putting a new provider into a default chain
is a decision about every user's data, so propose it separately. No keyed
provider is in one.

### Step 7: symbols on exchanges

If the provider serves shares on stock exchanges, it needs to know how to
write a symbol on each one. That is data, not code. For each exchange it
serves, add an entry to `src/stocker/data/exchanges.toml`:

```toml
[XLON.symbols.example]
format = "{ticker}.L"
```

`format` is the ticker followed by the provider's suffix, if it has one.
The file's first lines describe the other keys. Only add an exchange you
have tried on a real listing.

No Python file outside the providers package may name an exchange, a suffix
or a provider's exchange code.

How stocker finds the provider's symbol for an instrument:

- For an instrument that is not stored yet (`stocker quote XLON:VOD`), from
  the exchange table, or from `pseudo_formats` for `CRYPTO:`, `FX:`, `INDEX:`
  and `FUND:`.
- For a stored instrument, only from the symbols saved for it. It has the
  symbol of the provider it was first found through. Another provider's is
  added with `stocker instruments link XLON:VOD example VOD.L`, which asks
  the provider to describe the symbol and refuses a different kind of thing
  or a different currency.

### Step 8: the contract suite

`tests/providers/contract.py` holds the rules every provider keeps, written
once: prices are `Decimal`, positive and in a major currency; nothing is a
float; every value names its source; times are aware; an unknown symbol does
not lose the rest of a batch; bars ascend; a rate carries its day; a market
value comes with its currency or not at all; a refusal is `RateLimited`; a
failed connection is `ProviderUnavailable`.
`tests/providers/test_contract.py` runs each rule against every entry in
`CASES`.

To add your provider:

1. Write a `_build_<id>(monkeypatch)` function in `contract.py` that returns
   your provider wired to **made-up answers**. For an HTTP source use
   `Served` from `tests/providers/fx_stubs.py`: it answers through
   `httpx.MockTransport`, so nothing reaches the network. Give it the body
   for each address as text, so the test controls how each number is spelt.
   The docstring at the top of `contract.py` says what the answers must
   contain (a symbol priced `12.34`, and so on).
2. Append a `ContractCase` to `CASES`:

   ```python
   ContractCase(
       name="example",
       build=_build_example,
       capabilities=example.SPEC.capabilities,
       symbol="ZZZT",  # made up
       minor_symbol=None,  # a symbol quoted in pence, if it has such markets
       unknown_symbol="NOPE",
       fx_pair=("GBP", "JPY"),  # None if it has no exchange rates
       refuse=_refuse_http,  # makes the next call be refused for rate
       break_=_break_http,  # makes the next call fail to connect
   )
   ```

3. Run it: `uv run pytest tests/providers/test_contract.py -k example`.

The contract is the floor. Write the provider's own tests too, in
`tests/providers/test_<id>_provider.py`: every shape of bad answer, the
terms on the spec, and that the key appears in no error and no log line.

### Step 9: an opt-in live test

Add `tests/live/test_<id>_live.py` with one test marked
`@pytest.mark.live`. It asserts the **shape** of a real answer and never a
value, stores nothing, and sends as few requests as it can. If the provider
needs a key, the test reads it from `STOCKER_<ID>_API_KEY` and calls
`pytest.skip` when that is not set. Live tests do not run by default. Run
one with `uv run pytest -m live tests/live/test_<id>_live.py`.

Say in your pull request whether you ran it, and against which plan.

### Step 10: the documents

Add the provider to the table in section 4 below, to the limits table in
[polling.md](polling.md), and to "Data sources" in the README, with what its
terms require. `tests/test_docs.py` fails until you have.

Then run the full check:

```bash
uv run pytest -q && uv run ruff check . && uv run ruff format --check . && uv run mypy
```

## 3. Rules that are not negotiable

- **No real responses in the repository.** Not in a test, a fixture, a
  docstring or a commit message. Tests use made-up symbols (`ZZZT`,
  `ZZZP.L`) and made-up values. A ticker symbol and the currency a listing
  trades in are public facts and may be named; a price, a rate or a company
  description copied from a source may not.
- **Keys come only through `ctx.api_key`** (the `api_key` of the
  `ProviderContext`). Never read the environment yourself. Never log a key,
  never put one in an error message, never put one in an address.
- **Read the terms before writing code**, and record them on the spec:
  - a source whose terms limit how long data may be kept declares
    `storage="cache_24h"`. stocker then deletes its prices after 24 hours
    and never writes them to price history;
  - the same terms decide whether a source may declare `fundamentals` at
    all: a market value is its data like a price, so one from a
    `cache_24h` source may not be kept past 24 hours either. stocker
    stops showing such a row and deletes it once it was fetched more than
    24 hours ago;
  - a source whose terms ask for a credit declares `credit`. stocker then
    shows it in these places, and today in no others: on the command line,
    under the figures that source gave and in the `stocker providers`
    list while the source is in use; and, for a credit declared
    `"beside_prices"`, in every alert notification and in-app notification
    whose price came from that source, and beside the alerts page's
    question about a price that has already reached the target; and on
    the pages, beside every price that source gave and under every total
    worked out from one;
  - a source whose terms forbid passing data on declares
    `redistributable=False`.
- **Conservative limits.** stocker is one home user's program. Set `limits`
  well below what the source allows.
- **Never guess.** Not a currency, not a unit, not a time, not which coin a
  ticker means. Refuse, and say what is not known in the module's docstring.
- **Say what you verified.** If you could not try the provider against the
  real service, say so in the module and in section 4.

## 4. The providers that ship

| Id | What it does | Key | Default state | Limits | Terms | Credit |
|---|---|---|---|---|---|---|
| `yfinance` | Yahoo Finance, through the yfinance library: prices, descriptions, search, daily and intraday history, splits, dividends, current and past exchange rates, market value and price to earnings | None | On. First in every default chain but past exchange rates, where it is last | 30 a minute, bursts of 10 | <https://legal.yahoo.com/us/en/yahoo/terms/otos/index.html> | None. Every price is labelled with its source |
| `frankfurter` | Frankfurter: daily exchange rates, current and past | None | On. First for past exchange rates, second for current ones | 30 a minute, bursts of 5 | <https://frankfurter.dev/> | None |
| `fawazahmed0` | The Currency API by fawazahmed0: daily exchange rates, current and past | None | On. The backup after Frankfurter | 30 a minute, bursts of 5 | <https://github.com/fawazahmed0/exchange-api> (CC0-1.0) | None |
| `open_er_api` | ExchangeRate-API's open endpoint: current daily exchange rates | None | **Off**, and in no default chain | 2 a minute, bursts of 1 | <https://www.exchangerate-api.com/docs/free> | "Rates By Exchange Rate API", linking to <https://www.exchangerate-api.com> |
| `finnhub` | Finnhub: prices, descriptions and search for shares listed in the United States; splits and daily history where the key's plan includes them | Your own | Not built until you save a key, and in no default chain | 50 a minute, bursts of 10 | <https://finnhub.io/terms-of-service> | None |
| `coingecko` | CoinGecko: crypto prices, descriptions and search | Your own Demo key | Not built until you save a key, and in no default chain | 10 a minute, bursts of 5 | <https://www.coingecko.com/en/api_terms> | "Price data by CoinGecko", linking to <https://www.coingecko.com>, beside its prices |

### Yahoo (`yfinance`)

- Access is unofficial and for personal use. Each user is responsible for
  their own use.
- Prices for many symbols come from **one batched request**. That request
  uses a part of the yfinance library that is not meant for outside use. If
  an update to the library changes it, stocker says so once in the log and
  falls back to one request per symbol. The fallback is a reduced service:
  each check prices only as many symbols as the limits allow, in rotation.
  See [polling.md](polling.md).
- Every price carries Yahoo's own time for it. A price more than an hour old
  never fires an alert, so alerts on a closed market wait for the open.
- History is adjusted for splits and **not** for dividends.
- Dividends are returned and stored **as paid** per share on the ex-date.
  Yahoo states them divided by later splits; the provider undoes that.
- **Market value and price to earnings** are read from the same batched
  request as prices, asked about one symbol: one row of the batched quote
  call per stock whose page is opened, at most once a day. The provider
  answers each time it is asked; it is the service that stores the answer
  which asks, and only when a stock's page is opened and what is stored is
  older than `STOCKER_FUNDAMENTALS_REFRESH_HOURS` (24 by default). A stock
  nobody opens is never asked about, the daily job does not ask, and a
  request that failed is not made again for
  `STOCKER_HISTORY_RECHECK_MINUTES`. See [polling.md](polling.md).
  If the batched request stops working they are read from
  the library's slower description of one symbol, as a description is.
  Yahoo's own dividend yield is not taken.
- **The unit of a market value, checked against the live service on
  19 November 2026.** The check set the market value beside the price times
  the number of shares, both from the same answer:
  - a share quoted in dollars (`AAPL`): the two agree, so the value is in
    dollars;
  - a share quoted in pence (`VOD.L`, `BP.L`, `SHEL.L`): the value is a
    hundredth of that product, so **Yahoo states it in pounds, not pence**;
  - the same holds for the other minor units Yahoo quotes in: South African
    cents (`ZAc`) and Israeli agorot (`ILA`) at a hundredth, Kuwaiti fils
    (`KWF`) at a thousandth, one or two listings each.

  So the provider takes a market value as Yahoo states it and never divides
  it. For a share quoted in a minor unit that was not checked (today only
  `GBX`, which Yahoo was not seen to use) it gives no market value. This
  goes by the unit Yahoo names in its answer, not by what stocker has
  stored. The opt-in check is `uv run pytest -m live -k fundamentals`; it
  compares orders of magnitude and records nothing.
- **Every market value is checked against its own row.** Whether every
  listing follows the rule above is not known. So when Yahoo's answer also
  has the price and the number of shares, the provider multiplies them (the
  price in the major unit) and gives no market value if the stated one is
  more than ten times larger or smaller. It then logs how many times out it
  was, and no figure. A company with several classes of share, of which
  Yahoo counts one, is two or three times out and is kept. Without a price
  or a number of shares there is nothing to check against, and the value is
  kept.
- **The price to earnings of a company that reports in another currency,
  checked against the live service on 19 November 2026.** Yahoo's answer
  names the currency a company reports in (`financialCurrency`), and for
  some listings it is not the one the shares trade in: `TM` and `SONY` trade
  in dollars and report in yen, `BP.L` and `SHEL.L` trade in pence and
  report in dollars. **Yahoo converts the earnings.** Each of those four
  ratios stood within 5% of the ratio of the same company's listing in its
  reporting currency (`7203.T`, `6758.T`, `BP`, `SHEL`). Unconverted, the
  first two would have been about 160 times out and the last two about a
  quarter. So the ratio is given as Yahoo states it, whatever currency the
  company reports in.
- Verified against the live service: prices, search, history, splits and
  dividends, the unit of a market value and the price to earnings of a
  company reporting in another currency as above, and one real listing on
  each of the 69 exchanges in the table.

### Exchange rates (`yfinance`, `frankfurter`, `fawazahmed0`, `open_er_api`)

- Current rates come from Yahoo first, then Frankfurter, then the Currency
  API. Rates for a past day (a trade date) come from Frankfurter first, then
  the Currency API, then Yahoo.
- The Currency API has nothing before 2 March 2024.
- A rate for a past day is kept for good once that day is two days past.
  Before that it is provisional and is fetched again when wanted.
- `open_er_api` is off by default because its terms require a credit and
  forbid passing its rates on. It also asks for no more than one request an
  hour, which is far less often than stocker's limit for it can express. If
  you switch it on, also set `STOCKER_FX_LIVE_CACHE_SECONDS=3600` or more.
  It has no rates for past days.
- The three keyless rate sources were each tried once against the live
  service.

### Finnhub (`finnhub`)

- **Not verified against the live service.** The project had no key. It is
  built from Finnhub's published API description, and its tests use made-up
  answers only.
- It serves **listings in the United States only**. Finnhub's price call
  covers those alone on ordinary plans, and the provider asks Finnhub for
  that one market's list of symbols (Finnhub's market code `US`) to learn
  each symbol's price currency. A symbol not in that list is "not
  supported". The entries for other exchanges in `exchanges.toml` therefore
  lead nowhere today.
- A market that quotes in a minor unit (pence, cents) is refused, not
  guessed at: a symbol priced in GBP, ZAR, ILS or KWD is "not supported".
- **Dividends are not offered.** Finnhub gives two amounts for a dividend
  and does not say what the second is adjusted for.
- **Market value and price to earnings are not offered.** Nothing for them
  is built.
- **Splits and daily history** are offered only if the key's plan includes
  them. Finnhub marks both as paid features. Intraday history is never
  offered, because Finnhub does not adjust it for splits.
- stocker offers only what your key can do. Saving a key tries it, and
  `stocker providers test finnhub` shows what works, what is not allowed
  with the key, and what could not be checked just now.
- Its prices are asked for one symbol at a time. With the default limits,
  about 18 symbols are priced per check and the rest wait for the next.
- Its terms allow personal use only and forbid passing its data on.

### CoinGecko (`coingecko`)

- **Not verified against the live service.** The project had no key. It is
  built from CoinGecko's documentation for the Demo plan.
- It is opt-in: you need your own free Demo key
  (`stocker providers key coingecko`).
- **The 24-hour rule.** Its terms allow its data to be kept for a day at
  most. stocker deletes its prices once they are 24 hours old and never
  writes them to price history. It has no history, splits or dividends,
  and offers no market value: nothing for it is built, and under this rule
  one could not be kept past a day.
- A price it gave is not fetched again for five minutes, by one running
  stocker and for each stored coin. One request prices every coin that is
  due. See [polling.md](polling.md) for what that means for the monthly
  allowance.
- "Price data by CoinGecko", with the address of its site, is shown with
  every price it gave, wherever stocker shows a price today: on the command
  line, in alert notifications and the in-app list, and beside the alerts
  page's question about a price that has already reached the target, and
  on the pages, beside each price it gave and under the totals that use one.
- **The explicit link step.** A CoinGecko symbol is a coin's id and a
  currency, such as `bitcoin:usd`. Two coins can share a ticker, so stocker
  never works a coin out from a ticker. You attach it to a stored
  instrument yourself. Look up the coin's id on CoinGecko's site, then run
  `stocker instruments link CRYPTO:BTC-USD coingecko bitcoin:usd`, then name
  it in a chain: `stocker providers chain quote coingecko yfinance --kind crypto`.
  The link is refused if the currencies differ.

### Exchanges left out, and how to add one

The exchange table (`src/stocker/data/exchanges.toml`) holds 69 exchanges.
Each is there because a real listing on it was priced through Yahoo. Three
were removed for failing that test:

| Exchange | Why it was left out |
|---|---|
| Berlin (`XBER`) | No Yahoo listing could be found. |
| Philippines (`XPHS`) | No Yahoo listing could be found. |
| Cairo (`XCAI`) | What Yahoo lists there cannot be used: the ticker listings carry prices that stopped long ago, and the current ones carry no currency. |

To add an exchange, or to change one, you do not need to change stocker. Put
an entry of the same shape in a file named `exchanges.toml` in the data
folder (`data/exchanges.toml`) and restart. It replaces the whole bundled
entry with the same code, except the days closed every year, which it keeps
unless it gives its own `closed_yearly` (an empty `[XBSE.closed_yearly]`
table closes none), and the single closed days, which it keeps unless it
gives its own `closed` list (`closed = []` closes none). The bundled table
closes three single days that the calendar library has as trading days:
Bangkok (`XBKK`) with `closed = ["2026-12-16"]`, and Bucharest (`XBSE`) with
`closed = ["2026-12-24", "2026-12-31"]`. Like the days closed every year,
they apply on the calendar's trading days only, and hours given for such a
day in `calendars.toml` open it. An entry that cannot be read, such as a
`closed` that is not a list of dates written as `2026-12-24`, is named in
the log, and the whole file is left out. For example:

```toml
[XBER]
name = "Boerse Berlin"
short_name = "Berlin"
country = "DE"
timezone = "Europe/Berlin"
currency = "EUR"
[XBER.symbols.yfinance]
format = "{ticker}.BE"
```

A `closed` list goes with the plain keys, before the entry's first
`[XBER. …]` table such as `[XBER.symbols.yfinance]`: written after one, TOML
reads it as a key of that table, and the file is refused.

`short_name` is what the row of markets at the top of every page calls the
exchange ("Berlin open, closes in 4h 30m"). It can be left out: the row then
uses `name`.

Then try it on a real listing: `stocker quote XBER:<ticker>`. A wrong entry
cannot give a wrong price for another exchange; it can only fail to find
this one. `stocker exchanges` lists the exchanges stocker knows.

## 5. Not built, and why

| Source | Why not |
|---|---|
| Kraken, Coinbase, Binance | Their terms for use by third-party programs are restrictive or unclear, and some block whole regions. A program shipped to anyone cannot rely on them. |
| CoinCap, CryptoCompare | Both now need a key, so neither is the keyless crypto source it once was. |

Crypto prices come from Yahoo by default, and from CoinGecko for a user who
opts in with their own key.
