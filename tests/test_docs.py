"""The documents under ``docs/`` say what the code does, and go on saying it."""

import dataclasses
import io
import re
import tokenize
from datetime import timedelta
from pathlib import Path

from stocker.config import Settings
from stocker.domain import dividend_maths, exact
from stocker.domain.exchanges import load_exchange_table
from stocker.providers.market import finnhub_provider
from stocker.providers.registry import ProviderSpec, load_registry
from stocker.scheduler import runner
from stocker.services import dividends, splits

ROOT = Path(__file__).parent.parent
SOURCE = ROOT / "src" / "stocker"
POLLING = ROOT / "docs" / "polling.md"
GUIDE = ROOT / "docs" / "providers.md"
README = ROOT / "README.md"
MONEY = ROOT / "docs" / "money.md"

# Every setting a result of the reliability test, or what the log shows afterwards, can
# be a reason to change. The rest of ``Settings`` says where stocker runs, not how often
# it asks.
POLLING_SETTINGS = (
    "alert_interval_seconds",
    "quote_batch_size",
    "quote_cache_seconds",
    "fx_live_cache_seconds",
    "fx_max_rate_age_days",
    "fx_final_after_days",
    "backoff_initial_seconds",
    "backoff_max_seconds",
    "backoff_ceiling_hours",
    "history_refetch_days",
    "history_intraday_days",
    "history_recheck_minutes",
    "split_guard_minutes",
    "split_guard_hold_minutes",
    "daily_sync_hours",
    "page_refresh_seconds",
    "fundamentals_refresh_hours",
)
NOT_POLLING = {
    "data_dir",
    "allowed_hosts",
    "provider",
    "secret_key",
    "locale",
    "scheduler_enabled",
    "host",
    "port",
    "notify_timeout_seconds",
    "public_url",
}

# The defaults the polling document's advice starts from.
SOAK_NUMBERS = {"120", "3600", "900"}
NO_LITERALS_IN = (
    "providers/router.py",
    "services/quotes.py",
    "services/fx.py",
    "scheduler/jobs.py",
)


def test_polling_doc_names_every_tunable_setting() -> None:
    text = POLLING.read_text()
    for field in POLLING_SETTINGS:
        assert f"`STOCKER_{field.upper()}`" in text, field
    assert "stocker providers limits" in text


def test_every_setting_is_either_in_the_polling_doc_or_known_not_to_belong() -> None:
    # A setting added later has to be put on one side or the other.
    assert set(Settings.model_fields) == set(POLLING_SETTINGS) | NOT_POLLING


def test_polling_doc_states_each_default_as_the_code_has_it() -> None:
    text = POLLING.read_text()
    stated = dict(re.findall(r"^\| `STOCKER_([A-Z_]+)` \| `(\d+)` \|", text, flags=re.MULTILINE))
    assert set(stated) == {field.upper() for field in POLLING_SETTINGS}
    for field in POLLING_SETTINGS:
        assert int(stated[field.upper()]) == Settings.model_fields[field].default, field


def test_the_page_refresh_is_described_where_settings_are() -> None:
    default = Settings.model_fields["page_refresh_seconds"].default
    assert f"| `STOCKER_PAGE_REFRESH_SECONDS` | `{default}` |" in README.read_text()
    flowing = " ".join(POLLING.read_text().split())
    # An open page asking again is not a request to a source: the quote cache decides that.
    assert "An open page asks for its prices again" in flowing
    assert "`STOCKER_QUOTE_CACHE_SECONDS` still decides whether a source is asked" in flowing


def test_the_settings_for_alerts_and_notifications_are_described_where_settings_are() -> None:
    readme = README.read_text()
    for field in ("split_guard_hold_minutes", "notify_timeout_seconds"):
        default = Settings.model_fields[field].default
        assert f"| `STOCKER_{field.upper()}` | `{default}` |" in readme, field
    assert "| `STOCKER_PUBLIC_URL` | none |" in readme
    flowing = " ".join(POLLING.read_text().split())
    # Holding an alert back asks for splits again; giving up is what bounds it.
    assert "the alert fires on the price alone" in flowing


def test_how_often_market_value_is_asked_for_is_described_where_settings_are() -> None:
    default = Settings.model_fields["fundamentals_refresh_hours"].default
    assert f"| `STOCKER_FUNDAMENTALS_REFRESH_HOURS` | `{default}` |" in README.read_text()
    flowing = " ".join(POLLING.read_text().split())
    assert "at most one request a day for each stock whose page is opened" in flowing
    guide = " ".join(GUIDE.read_text().split())
    # The provider guide says who asks, and no longer that nobody does.
    assert "Nothing asks for them yet" not in guide
    assert "`STOCKER_FUNDAMENTALS_REFRESH_HOURS`" in guide


def test_polling_doc_states_each_providers_limits_as_its_spec_has_them() -> None:
    text = POLLING.read_text()
    stated = {
        provider_id: (int(per_minute), int(burst))
        for provider_id, per_minute, burst in re.findall(
            r"^\| `([a-z0-9_]+)` \| (\d+) \| (\d+) \|", text, flags=re.MULTILINE
        )
    }
    specs = load_registry().all()
    assert stated == {spec.id: (spec.limits.per_minute, spec.limits.burst) for spec in specs}


def test_polling_doc_covers_every_soak_error_class() -> None:
    text = POLLING.read_text()
    for name in ("YFRateLimitError", "BatchDeadline", "SymbolDeadline", "BatchStillHung", "NoData"):
        assert f"`{name}`" in text


def test_no_number_the_soak_could_change_is_hard_coded() -> None:
    for name in NO_LITERALS_IN:
        source = (SOURCE / name).read_text()
        numbers = {
            token.string
            for token in tokenize.generate_tokens(io.StringIO(source).readline)
            if token.type == tokenize.NUMBER
        }
        assert not numbers & SOAK_NUMBERS, name


# The ids of the providers a contributor could add after Yahoo. None of them may be named
# in code outside the providers package, bar the one file that holds the default chains.
ADDED_PROVIDERS = ("finnhub", "coingecko", "frankfurter", "fawazahmed0", "open_er_api")
MAY_NAME_PROVIDERS = SOURCE / "services" / "provider_config.py"


def test_provider_guide_covers_every_shipped_provider_and_spec_field() -> None:
    text = GUIDE.read_text()
    for spec in load_registry().all():
        assert f"`{spec.id}`" in text, spec.id
        assert spec.terms_url in text, spec.id
        if spec.credit is not None:
            assert spec.credit.text in text, spec.id
    for field in dataclasses.fields(ProviderSpec):
        assert f"`{field.name}`" in text, field.name
    for name in (
        "PROVIDER_MODULES",
        "ContractCase",
        "exchanges.toml",
        "Kraken",
        "Coinbase",
        "Binance",
        "CoinCap",
        "CryptoCompare",
    ):
        assert name in text, name


def test_provider_guide_states_each_providers_limits_as_its_spec_has_them() -> None:
    text = GUIDE.read_text()
    for spec in load_registry().all():
        row = re.search(rf"^\| `{spec.id}` \|.*$", text, flags=re.MULTILINE)
        assert row, spec.id
        limits = f"{spec.limits.per_minute} a minute, bursts of {spec.limits.burst}"
        assert limits in row[0], spec.id


def test_readme_states_each_sources_terms() -> None:
    readme = README.read_text()
    for sentence in (
        "stocker ships no market data.",
        "Rates By Exchange Rate API",
        "Price data by CoinGecko",
        "at most 24 hours",
        "fawazahmed0 (CC0)",
        "offers only what your key can do",
        "(docs/providers.md)",
        "(docs/polling.md)",
    ):
        assert sentence in readme, sentence


# What the README calls each provider in its notices.
SOURCE_NAMES = {
    "yfinance": "Yahoo Finance",
    "frankfurter": "Frankfurter",
    "fawazahmed0": "Currency API by fawazahmed0",
    "open_er_api": "ExchangeRate-API",
    "finnhub": "Finnhub",
    "coingecko": "CoinGecko",
}


def test_readme_names_every_source_that_can_supply_a_figure() -> None:
    readme = README.read_text()
    section = readme.split("## Data sources", 1)[1].split("\n## ", 1)[0]
    for provider_id, name in SOURCE_NAMES.items():
        assert name in section, provider_id
    # A provider added later has to be given a name here, and so a notice there.
    assert set(SOURCE_NAMES) == {spec.id for spec in load_registry().all()}


def test_every_credit_in_the_registry_is_in_the_readme() -> None:
    readme = README.read_text()
    credits = [spec.credit for spec in load_registry().all() if spec.credit is not None]
    assert credits
    for credit in credits:
        assert credit.text in readme
        assert credit.url in readme


def test_adding_a_provider_touches_nothing_but_the_module_list() -> None:
    # Python files only: the exchange table is data, and holds each provider's symbols.
    scanned = 0
    for path in sorted(SOURCE.rglob("*.py")):
        if SOURCE / "providers" in path.parents or path == MAY_NAME_PROVIDERS:
            continue
        scanned += 1
        text = path.read_text().lower()
        for provider_id in ADDED_PROVIDERS:
            assert provider_id not in text, f"{path.relative_to(ROOT)} names {provider_id}"
    assert scanned
    # The one exception is real, or it should not be one.
    assert "frankfurter" in MAY_NAME_PROVIDERS.read_text()


# The id every default starts from. The guide says where it may appear.
FIRST_PROVIDER = "yfinance"
DEFAULT_PROVIDER_SETTING = SOURCE / "config.py"


def test_the_first_provider_is_named_only_where_the_guide_says() -> None:
    naming = {
        path
        for path in SOURCE.rglob("*.py")
        if SOURCE / "providers" not in path.parents and FIRST_PROVIDER in path.read_text()
    }
    assert naming == {DEFAULT_PROVIDER_SETTING, MAY_NAME_PROVIDERS}
    assert Settings.model_fields["provider"].default == FIRST_PROVIDER
    guide = GUIDE.read_text()
    for path in sorted(naming):
        assert f"`{path.relative_to(ROOT)}`" in guide, path.name


def test_readme_links_a_listing_finnhub_serves() -> None:
    example = re.search(
        r"`stocker instruments link ([A-Z]+):(\S+) ([a-z0-9_]+) (\S+)`", README.read_text()
    )
    assert example
    mic, ticker, provider_id, symbol = example.groups()
    assert provider_id == finnhub_provider.SPEC.id
    exchanges = load_exchange_table()
    exchange = exchanges.get(mic)
    # Finnhub lists one market's symbols, and a symbol it does not list is not linked.
    assert exchange is not None and exchange.country == finnhub_provider.MARKET
    assert exchanges.to_symbol(provider_id, mic, ticker) == symbol


def test_polling_doc_states_what_five_minutes_comes_to_in_a_month() -> None:
    text = POLLING.read_text()
    (spec,) = (spec for spec in load_registry().all() if spec.quote_cache_seconds is not None)
    assert spec.quote_cache_seconds == 5 * 60
    a_day = 24 * 3600 // spec.quote_cache_seconds
    assert f"{a_day} requests a day" in text
    assert f"{30 * a_day:,} in a 30-day month" in text
    # The memory is one process's, and only a stored instrument's.
    assert "new process with no memory" in text
    assert "A coin that is not stored yet is never remembered." in text


# --- how the money figures are described ---------------------------------------------------

# "First in, first out" and "average cost" are ways of working out cost. Nothing that is
# shipped or published presents either as any country's tax method, names a tax rule or
# a tax authority, or speaks of a "tax lot". The first group is matched whatever the
# capitals; the second is initials, which only mean an authority or a method in capitals.
NOT_SAID = [
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"Section 104",
        r"S104",
        r"tax method",
        r"tax lot",
        r"tax year",
        r"HMRC",
        r"capital gains tax",
        r"tax rule",
        r"tax purposes",
        r"tax return",
        r"tax basis",
        r"\btaxable\b",
        r"Internal Revenue",
        r"Revenue (and|&) Customs",
        r"wash sale",
        r"bed and breakfast",
    )
]
NOT_SAID += [re.compile(r"\bIRS\b"), re.compile(r"\bACB\b")]


def presented_as_tax(text: str) -> list[str]:
    """Every phrase in ``text`` that the wording rule refuses, however its lines are broken."""
    flowing = " ".join(text.split())
    return [found[0] for pattern in NOT_SAID for found in pattern.finditer(flowing)]


def wording_is_checked_in() -> list[Path]:
    """The README, the documents at the top of ``docs/`` and everything the package ships.

    Only the top of ``docs/``: the folders under it hold working papers that are not
    published, and that say what was taken out and why.
    """
    documents = sorted((ROOT / "docs").glob("*.md"))
    shipped = sorted(path for kind in ("*.py", "*.html") for path in SOURCE.rglob(kind))
    return [README, *documents, *shipped]


def test_cost_methods_are_never_presented_as_a_tax_method() -> None:
    paths = wording_is_checked_in()
    assert MONEY in paths and POLLING in paths and SOURCE / "domain" / "lots.py" in paths
    assert any(path.suffix == ".html" for path in paths)
    assert all(
        path.parent == ROOT / "docs" for path in paths if path.suffix == ".md" and path != README
    )
    for path in paths:
        assert presented_as_tax(path.read_text()) == [], path.relative_to(ROOT)


def test_the_wording_rule_allows_the_tax_a_broker_withheld_and_nothing_more() -> None:
    # The dividend field, in each of the ways it is written, and the README's disclaimer.
    for allowed in (
        "tax withheld {amount}",
        "tax_withheld=args.tax",
        "[--tax N] [--paid YYYY-MM-DD]",
        "`--tax` records the tax withheld, for your own reference",
        "stocker is not financial or tax advice and never places trades.",
        "Average cost: a sell takes the same part of every purchase you still hold.",
        "the oldest acquisition still held, the first slice of it",
    ):
        assert presented_as_tax(allowed) == [], allowed
    # A method presented as a tax method, a rule or an authority named, and the words
    # themselves, whatever the capitals and wherever the line breaks.
    for refused in (
        "Average cost is the tax method in some countries.",
        "the FIFO tax\nmethod",
        "each tax lot is matched in turn",
        "Tax Lots",
        "This is Section 104 pooling.",
        "the s104 pool",
        "as HMRC requires",
        "what the IRS calls first in, first out",
        "the ACB of a holding",
        "gains for the tax year",
        "your capital gains tax",
        "for tax purposes",
        "a taxable gain",
        "the Internal Revenue Service",
        "the 30-day bed and breakfast rule",
    ):
        assert presented_as_tax(refused) != [], refused
    # And the field is really there to be allowed.
    assert "tax withheld" in (SOURCE / "cli_portfolio.py").read_text()
    assert "tax withheld" in MONEY.read_text() and "--tax" in README.read_text()


def test_the_money_doc_names_both_methods_as_ways_of_working_out_cost() -> None:
    text = MONEY.read_text()
    assert "First in, first out" in text and "Average cost" in text
    assert "changes the gains already shown for shares you sold" in " ".join(text.split())
    assert "two ways of calculating" in text


def test_the_money_doc_explains_every_mark_the_commands_print() -> None:
    text = MONEY.read_text()
    said = " ".join(text.split()).lower()
    for mark in (
        "estimated",
        "a recent day's rate, not final",
        "check this amount",
        "left out",
        "your real rate",
        "today",
        "worth",
    ):
        assert mark in said, mark
    # Each is a mark the commands really print, word for word.
    printed = (SOURCE / "cli_portfolio.py").read_text()
    for mark in (
        "(estimated)",
        "(a recent day's rate, not final)",
        "(estimated; a recent day's rate, not final)",
        "check this amount: it is unusually small for the share price",
        "your real rate: 1 {quote} = {rate} {paid}",
        "From shares you sold",
        "Dividends received",
    ):
        assert mark in printed, mark
    for mark in (
        "(estimated)",
        "(estimated; a recent day's rate, not final)",
        "check this amount: it is unusually small for the share price",
        "your real rate: 1 EUR = 0.86 GBP",
        "From shares you sold",
        "Dividends received",
    ):
        assert mark in text, mark


def test_the_money_doc_states_the_limits_the_code_has() -> None:
    said = " ".join(MONEY.read_text().split())
    # Each number in the document is the one in the code.
    assert f"{dividend_maths.YIELD_FLOOR * 100:f}".rstrip("0") + "%" in said
    assert f"{dividend_maths.YIELD_CEILING * 100:f}".rstrip("0").rstrip(".") + "%" in said
    assert f"{splits.SPLIT_GUARD_MOVE * 100:f}".rstrip("0").rstrip(".") + "%" in said
    assert f"{splits.ALERT_PLACES:f}" in said and "six decimal places" in said
    assert f"{-exact.EXACT.adjusted()} decimal places" in said
    assert f"{exact.MAX_PLACES} decimal places" in said
    assert f"{runner.DAILY_RETRY_DELAY // timedelta(minutes=1)} minutes" in said
    assert f"every {Settings.model_fields['daily_sync_hours'].default} hours" in said
    assert Settings.model_fields["fx_final_after_days"].default == 2 and "two days past" in said
    assert dividends.CLOSE_REACH.days == 7 and "in the week before it" in said
    # What is known to go wrong is said, not left to be found out.
    for known in (
        "lists it a day late",
        "100 times too small",
        "second process",
        "31 December 2026",
        "Athens and Bucharest",
    ):
        assert known in said, known


def test_the_readme_links_the_money_doc() -> None:
    readme = README.read_text()
    assert "(docs/money.md)" in readme
    assert "### Portfolios and trades" in readme
    # What is built is said to be built.
    status = readme.split("## Status", 1)[1].split("\n## ", 1)[0]
    assert "not built yet" in status and "portfolios" in status and "watchlists" in status
    assert "Portfolios," not in status


def test_the_money_doc_says_what_the_pages_add() -> None:
    text = MONEY.read_text()
    said = " ".join(text.split())
    assert "\n## On the pages\n" in text
    pages = said.split("## On the pages", 1)[1].split(" ## ", 1)[0]
    # The pages print what the command prints, marked the same way.
    assert "`stocker holdings`" in pages and "the same marks" in pages
    for known in (
        # Today: what is in it, what is not, and when it can be wrong.
        "previous close",
        "the day's movement of the exchange rate is not in it",
        "on the old basis",
        "CoinGecko",
        # A holding with a value and nothing more.
        "its value alone",
        # A per-share cost, cut for reading and held in full.
        "held in full",
        # The yield, from stored dividends over a year.
        "365 days",
        "trailing dividend yield",
        # Weights and allocation, rounded together.
        "by largest remainder",
        # The pence view, and the trade form's question.
        "74.2p",
        "£0.742",
        "a hundred times",
        # Market value and price to earnings: the source's own, at most once a day.
        "market value and price to earnings",
        "once a day",
        "not worked out by stocker",
        # The markets row.
        "short city names",
    ):
        assert known in said, known
    splits_part = said.split("## Splits", 1)[1].split(" ## ", 1)[0]
    # Announced once, in the app and to each notifier; a failure is tried again.
    assert "announced once" in splits_part
    assert "is tried again, as an alert's is" in splits_part
    assert "logged, not retried" not in splits_part
    assert "--two-splits" in splits_part


def test_the_readme_describes_the_pages_and_the_new_settings() -> None:
    readme = README.read_text()
    assert "\n## The pages\n" in readme
    pages = " ".join(readme.split("\n## The pages\n", 1)[1].split("\n## ", 1)[0].split())
    for page in ("Dashboard", "Holdings", "Watchlists", "Alerts", "A stock's page"):
        assert f"**{page}**" in pages, page
    assert "STOCKER_PROVIDER=fake" in pages and "screenshots" in pages
    for command in (
        "`stocker settings theme light\\|dark\\|system`",
        "`stocker settings colours green-up\\|red-up`",
        "`stocker settings time-zone ZONE`",
    ):
        assert command in readme, command
    assert "`STOCKER_PAGE_REFRESH_SECONDS`" in readme
    # Nothing of anybody's own machine or money.
    for private in ("/Users/", "/home/", "C:\\"):
        assert private not in readme, private
