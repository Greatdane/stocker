"""The documents under ``docs/`` say what the code does, and go on saying it."""

import dataclasses
import io
import re
import tokenize
import tomllib
from datetime import timedelta
from pathlib import Path

from stocker import after_trade
from stocker.config import Settings
from stocker.domain import dividend_maths, exact
from stocker.domain.exchanges import load_exchange_table
from stocker.providers.market import finnhub_provider
from stocker.providers.registry import ProviderSpec, load_registry
from stocker.scheduler import runner
from stocker.services import (
    access,
    alert_eval,
    alerts,
    calendars,
    csv_reader,
    dividends,
    outbox,
    splits,
    trade_import,
    user_settings,
)
from stocker.services.corporate_actions import SAME_SPLIT_DAYS
from stocker.web import access as gate
from stocker.web import alert_form, routes_import, settings_view, uploads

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
    "password",
    "password_hash",
    "session_days",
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
        "Shanghai and Shenzhen",
    ):
        assert known in said, known
    # A day closes early by the usual close of its day of the week: a short Friday every
    # week is no longer a limit.
    assert "is shown as closing early" not in said
    # Bucharest's 6 and 7 January are closed by the exchange table: no longer a limit.
    assert "Bucharest is shown as trading" not in said


def test_the_readme_says_which_days_stocker_closes_itself() -> None:
    said = " ".join(README.read_text().split())
    bucharest = load_exchange_table().get("XBSE")
    assert bucharest is not None
    assert dict(bucharest.closed_yearly) == {(1, 6): 2024, (1, 7): 2024}
    assert "stocker closes Bucharest on 6 and 7 January itself" in said
    assert "public holidays in Romania since 2024" in said


def test_the_readme_says_which_single_days_stocker_closes_itself() -> None:
    said = " ".join(README.read_text().split())
    table = load_exchange_table()
    closed = {e.mic: sorted(day.isoformat() for day in e.closed) for e in table.all() if e.closed}
    assert closed == {"XBKK": ["2026-12-16"], "XBSE": ["2026-12-24", "2026-12-31"]}
    assert "Bangkok on 16 December 2026" in said
    assert "Bucharest on 24 and 31 December 2026" in said
    # And how a user's own exchange entry keeps them or opens them.
    guide = " ".join(GUIDE.read_text().split())
    assert "`closed = []`" in guide and 'closed = ["2026-12-16"]' in guide
    assert "before the entry's first `[XBER. …]` table" in guide


def test_the_readme_and_the_money_doc_say_open_is_the_regular_session_in_the_us() -> None:
    for doc in (README, MONEY):
        said = " ".join(doc.read_text().split())
        for fact in (
            "Since 6 December 2026",
            "Nasdaq, NYSE Arca, Cboe EDGX, MEMX and 24X",
            "21:00 to 04:00",
            "on the five nights from Sunday evening to Friday morning",
            "(December 2026), Yahoo Finance had no overnight prices",
            "09:30 to 16:00",
            "official close",
            "Yahoo Finance",
        ):
            assert fact in said, (doc.name, fact)
        assert "24 hours a day" not in said, doc.name
        # Six nights it is not, and what Yahoo has may change.
        assert "nights from Sunday to Friday" not in said, doc.name
        assert "currently has no overnight" not in said, doc.name


def test_the_readmes_port_sentence_does_not_part_the_command_from_what_it_is_for() -> None:
    said = " ".join(README.read_text().split())
    assert "from another device. That is the command for a home server" in said
    assert "If port 7865 is already used on the machine" in said


def test_the_changelog_names_the_single_closed_days_and_the_overnight_session() -> None:
    said = " ".join((ROOT / "CHANGELOG.md").read_text().split())
    first = said.split("## 0.1.0", 1)[1]
    assert "Bangkok on 16 December 2026" in first
    assert "Bucharest on 24 and 31 December 2026" in first
    assert "overnight" in first and "regular session" in first
    limits = first.split("### Known limits", 1)[1]
    for exchange in ("Bombay", "NSE", "Singapore", "Shanghai", "Shenzhen", "Dubai"):
        assert exchange in limits, exchange
    assert "2026-12-31" in limits and "opening hours unknown" in limits


def test_the_newest_paragraph_of_the_money_doc_keeps_its_lines_short() -> None:
    text = MONEY.read_text()
    paragraph = text.split("Two cases are left in which", 1)[1].split("\n\n", 1)[0]
    assert max(len(line) for line in paragraph.splitlines()) <= 79
    assert "ahead in both" not in " ".join(paragraph.split())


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
        # Today: what is in it, what is not, and how it is measured on the day of a split.
        "previous close",
        "the day's movement of the exchange rate is not in it",
        "Today is measured across the split",
        "not a fall of half",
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
    # Today on the day of a split is no longer a figure that can be wrong.
    assert "Today can be wrong" not in said
    splits_part = said.split("## Splits", 1)[1].split(" ## ", 1)[0]
    # Announced once, in the app and to each notifier; a failure is tried again.
    assert "announced once" in splits_part
    assert "is tried again, as an alert's is" in splits_part
    assert "logged, not retried" not in splits_part
    assert "--two-splits" in splits_part


def _minutes(span: timedelta) -> int:
    assert span % timedelta(minutes=1) == timedelta(0)
    return span // timedelta(minutes=1)


def _retry_minutes() -> str:
    """The waits before each new try, as both documents list them: "1, 5, 30, 120 and 360"."""
    waits = [str(_minutes(wait)) for wait in outbox.RETRY_AFTER]
    return ", ".join(waits[:-1]) + " and " + waits[-1]


def test_the_money_doc_states_how_an_alert_is_judged_as_the_code_has_it() -> None:
    text = MONEY.read_text()
    assert "\n## Alerts\n" in text
    said = " ".join(text.split())
    part = said.split(" ## Alerts ", 1)[1].split(" ## ", 1)[0]
    fields = Settings.model_fields
    # How often, how old a price may be, and the minutes either side of a session.
    assert f"every {fields['alert_interval_seconds'].default} seconds" in part
    age = _minutes(alert_eval.MAX_QUOTE_AGE)
    assert f"a price more than {age} minutes old never fires an alert" in part
    assert f"any price no more than {age} minutes old" in part
    closing = _minutes(calendars.CLOSING_GRACE)
    assert f"no more than {closing} minutes after it closed" in part
    opening = _minutes(alert_eval.OPENING_WINDOW)
    assert f"no more than {opening} minutes after the exchange first opened that day" in part
    # The worked times are those two numbers on New York's day: 14:30 to 21:00 UTC.
    assert (opening, closing) == (10, 10)
    for moment in ("14:29:59", "14:30:00", "21:10:00", "21:10:01"):
        assert moment in part, moment
    # Keep alerting: what a new alert starts with.
    defaults = user_settings.AlertDefaults()
    assert defaults.after_fire == "spend"
    assert (
        f"Both are {defaults.rearm_margin_pct}% and {defaults.cooldown_minutes} minutes "
        "unless you say otherwise"
    ) in part
    assert alert_eval.rearm_level("rises_to", 400, defaults.rearm_margin_pct) == 392
    assert alert_eval.rearm_level("falls_to", 300, defaults.rearm_margin_pct) == 306
    assert "392.00" in part and "306.00" in part
    # A followed target is rounded as a split's is.
    assert f"{splits.ALERT_PLACES:f}" == "0.000001" and "rounded to six decimal places" in part
    # The split check's hour.
    hold = fields["split_guard_hold_minutes"].default
    assert f"held for {hold} minutes (`STOCKER_SPLIT_GUARD_HOLD_MINUTES`)" in part
    assert _minutes(splits._LEAST_HOLD_GAP) == 10 and "more than ten minutes" in part
    # The sentence a message gains is the one the code writes.
    unchecked = "Its splits could not be checked first, so a split may be behind this."
    assert unchecked in part
    assert unchecked in (SOURCE / "services" / "alert_dispatch.py").read_text()
    # Sending again: the waits, how many tries they make, and what they add up to.
    assert f"longer than {fields['notify_timeout_seconds'].default} seconds" in part
    assert f"tried again {_retry_minutes()} minutes after the try before it" in part
    assert outbox.MAX_ATTEMPTS == len(outbox.RETRY_AFTER) + 1 == 6 and "six of them" in part
    total = _minutes(sum(outbox.RETRY_AFTER, timedelta(0)))
    assert f"= {total} minutes, or {total // 60} hours {total % 60} minutes" in part
    assert "Sending is at least once" in part
    # What is known to go wrong with an alert is said.
    wrong = said.split("## What can go wrong", 1)[1]
    for known in (
        "not the official opening price",
        "not judged on a price made outside its exchange's hours",
        "the pages mix two bases",
        "can arrive twice, or not at all",
        f"{total // 60} hours {total % 60} minutes",
    ):
        assert known in wrong, known
    # A split never scales a percentage, and an edited target is typed afresh.
    splits_part = said.split("## Splits", 1)[1].split(" ## ", 1)[0]
    assert "A percentage is never scaled" in splits_part
    assert "Changing an alert's target is typing it afresh" in splits_part
    assert "it can reach a notifier twice" in splits_part
    # The sentence the stock's page says on the day of a split, as the page has it.
    page = " ".join((SOURCE / "web" / "stock_view.py").read_text().split())
    assert "split today. Until a price from today arrives, the price shown is from before" in page
    on_the_day = "Until a price from today arrives, the price shown is from before the split."
    assert said.count(f"split today. {on_the_day}") == 2


def test_the_readme_describes_alerts_as_the_code_has_them() -> None:
    readme = README.read_text()
    pages = " ".join(readme.split("\n## The pages\n", 1)[1].split("\n## ", 1)[0].split())
    for known in (
        "(`/alerts`)",
        "(`/notifications/log`",
        "**Settings** (`/settings`)",
        "Its **Notifications** section is where you say where a notification is sent",
        "Follow my cost if I buy or sell more",
        "After it fires",
        "Telegram",
        "a webhook",
    ):
        assert known in pages, known
    # The numbers are the code's: the suggestions, the defaults, and the waits.
    steps = [str(step) for step in alert_form._STEPS]
    assert (
        f"({', '.join(f'{step}%' for step in steps[:-1])} and {steps[-1]}% from the price now"
        in (pages)
    )
    assert f"{alert_form._FROM_COST}% from your cost" in pages
    defaults = user_settings.AlertDefaults()
    assert (
        f"{defaults.rearm_margin_pct}% and {defaults.cooldown_minutes} minutes unless you say "
        "otherwise"
    ) in pages
    assert f"tried again {_retry_minutes()} minutes after the try before" in pages
    assert "`stocker settings alert-defaults spend\\|keep [--margin N] [--cooldown MINUTES]`" in (
        readme
    )
    assert f"0 to {alerts.MAX_REARM_MARGIN_PCT}" in readme
    assert f"from 0 to {alerts.MAX_COOLDOWN_MINUTES}" in readme
    # When an alert does not fire: the two rules about a price, and where to look.
    flowing = " ".join(readme.split())
    quiet = flowing.split("### When an alert does not fire", 1)[1].split(" ## ", 1)[0]
    assert _minutes(alert_eval.MAX_QUOTE_AGE) == 60 and "more than an hour old" in quiet
    assert _minutes(calendars.CLOSING_GRACE) == 10
    assert "the ten minutes after the close apart" in quiet
    assert "(`/notifications/log`)" in quiet and "(docs/money.md)" in quiet
    # A split's notice is sent again as an alert is, and no longer said not to be.
    assert "is not sent again" not in flowing
    assert "tried again later, as an alert's is" in flowing
    # The polling document says the same of sending and of the two fixed rules.
    polling = " ".join(POLLING.read_text().split())
    assert f"tried again about {_retry_minutes()} minutes after the try before" in polling
    assert f"every {_minutes(runner.DELIVERY_INTERVAL) * 60} seconds by a timer of their own" in (
        polling
    )
    assert "the ten minutes after the close apart" in polling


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


# --- settings, the password, and what is taken out and brought in ---------------------------

_MEGABYTE = 1_048_576


def _flowing(path: Path) -> str:
    return " ".join(path.read_text().split())


def _grouped(number: int) -> str:
    """A whole number as both documents write one: 2,000."""
    return f"{number:,}"


def test_the_settings_page_is_described_by_its_own_sections() -> None:
    readme = README.read_text()
    flowing = _flowing(README)
    titles = [section.title for section in settings_view.SECTIONS]
    assert len(titles) == 8 and "one page of eight sections" in flowing
    # Named in the page's order where the page is described, and each has its row.
    assert ", ".join(titles[:-2]) + f", {titles[-2]} and {titles[-1]}" in flowing
    for title in titles:
        assert f"\n| {title} | " in readme, title
    # The old address of the notifications is named nowhere: it only sends on.
    assert "/settings/notifications" not in readme
    assert "/settings/notifications" not in MONEY.read_text()
    # What only a variable sets is said to be shown and not changed.
    assert 'the page shows the main ones under "This install" and cannot change them' in flowing
    # The first steps and the import page are pages too.
    pages = " ".join(readme.split("\n## The pages\n", 1)[1].split("\n## ", 1)[0].split())
    assert "**The first steps** (`/setup`)" in pages and "four short steps" in pages
    assert "**Import** (`/import`" in pages
    # Where a webhook is added, now that the panel is a section of the page.
    assert ('Add one on the Settings page (`/settings`), in its "Notifications" section') in flowing


def test_the_readme_states_the_numbers_of_a_password_as_the_code_has_them() -> None:
    flowing = _flowing(README)
    fields = Settings.model_fields
    assert f"At least {access.MIN_PASSWORD_LENGTH} characters" in flowing
    days = fields["session_days"].default
    assert f"| `STOCKER_SESSION_DAYS` | `{days}` |" in flowing
    assert f"stays signed in for {days} days (`STOCKER_SESSION_DAYS`)" in flowing
    window = _minutes(gate.TRIES_WINDOW)
    wrong = f"After {gate.MAX_TRIES} wrong passwords from one address within {window} minutes"
    assert (gate.MAX_TRIES, window) == (5, 5) and flowing.count(wrong) == 2
    assert "every browser has the proxy's address" in flowing
    # What opens without it: the gate's own list.
    for path in sorted(gate.OPEN_PATHS) + sorted(gate.OPEN_PREFIXES):
        shown = "sign-in page" if path == "/login" else f"`{path}`"
        assert flowing.count(shown) >= 2, path
    # A token: how it is written, and how many there can be.
    assert access.TOKEN_PREFIX == "stk_" and access._RANDOM_CHARACTERS == 43
    assert "a real one is `stk_` and 43 letters, digits, `-` and `_`" in flowing
    assert f"There can be {access.MAX_TOKENS} tokens." in flowing
    # The hash is pasted as it is: it is written with no ``$`` (ruling 149).
    assert "$" not in access.hash_password("a made-up phrase")
    assert access.hash_password("a made-up phrase").startswith("scrypt:16384:8:1:")
    assert "starts `scrypt:16384:8:1:`" in flowing and "it has no `$` in it" in flowing
    # What a password is not.
    part = flowing.split("### A password", 1)[1].split(" ### ", 1)[0]
    for known in (
        "It does not make stocker safe on the open internet.",
        "It does not encrypt anything.",
        "without it they rely on the permissions of the data folder",
        "It does not protect a file you take out.",
    ):
        assert known in part, known


def test_the_compose_file_hands_on_what_the_readme_says_it_does() -> None:
    compose = (ROOT / "docker-compose.yml").read_text()
    handed_on = re.findall(r"^\s+(STOCKER_[A-Z_]+): \$\{\1:-\}$", compose, flags=re.MULTILINE)
    assert handed_on == [
        "STOCKER_ALLOWED_HOSTS",
        "STOCKER_SECRET_KEY",
        "STOCKER_PASSWORD",
        "STOCKER_PASSWORD_HASH",
    ]
    flowing = _flowing(README)
    named = ", ".join(f"`{name}`" for name in handed_on[:-1]) + f" and `{handed_on[-1]}`"
    assert f"With Docker Compose, put {named} in a file named `.env`" in flowing
    assert "in `.env` alone it never reaches stocker" in flowing
    # A variable left empty there is one that is not set.
    assert access.configured_hash(Settings(password="", password_hash="  ")) is None


def test_the_readme_states_the_limits_of_a_file_as_the_code_has_them() -> None:
    readme = README.read_text()
    flowing = _flowing(README)
    part = flowing.split("## Your data", 1)[1].split(" ## Command line", 1)[0]
    megabytes = uploads.MAX_CSV_BYTES // _MEGABYTE
    assert uploads.MAX_CSV_BYTES == megabytes * _MEGABYTE == 2_097_152
    assert (
        f"It can be {megabytes} MB at most, with {_grouped(csv_reader.MAX_ROWS)} rows, "
        f"{csv_reader.MAX_COLUMNS} columns, {_grouped(csv_reader.MAX_CELL)} characters in a "
        f"cell and {trade_import.MAX_STOCKS} different stocks"
    ) in part
    assert f"A file of {megabytes} MB and {_grouped(csv_reader.MAX_ROWS)} rows at most" in flowing
    json_megabytes = uploads.MAX_JSON_BYTES // _MEGABYTE
    assert uploads.MAX_JSON_BYTES == json_megabytes * _MEGABYTE == 20_971_520
    assert flowing.count(f"A file of {json_megabytes} MB at most") == 2
    hours = routes_import.STAGED_FOR // timedelta(hours=1)
    assert f"or for {hours} hours; no more than {routes_import.MAX_STAGED} are kept" in part
    assert f"under `{routes_import.IMPORTS}/`" in part
    # Every column a file can have is in the table, and the needed ones are said to be.
    for name in csv_reader.FIELDS:
        row = re.search(rf"^\|[^|]*`{name.replace('_', ' ')}`[^|]*\| (Yes|No) \|", readme, re.M)
        assert row is not None, name
        assert (row[1] == "Yes") == (name in csv_reader.REQUIRED), name
    # The sample is the file the page offers.
    sample = (SOURCE / "web" / "static" / "sample-trades.csv").read_text()
    assert routes_import.SAMPLE_PATH == "/static/sample-trades.csv"
    assert f"```\n{sample.strip()}\n```" in readme
    # How the command ends, and that a dry run is not without effect.
    for code in ("| `0` |", "| `1` |", "| `2` |"):
        assert code in part, code
    assert "every row was refused" in part
    assert "`--dry-run` writes no trade, and is not without effect" in part
    said_by_help = " ".join((SOURCE / "cli.py").read_text().split())
    assert "is still stored" in said_by_help
    # A secret in an export is as it was typed; in a backup it is as it is stored.
    assert "**In an export they are plain text**" in part
    assert "only a stocker started with the same key can read them" in part
    assert "`stocker restore` refuses while one runs" in part
    # A restore can bring deleted access tokens back, and the command says which.
    assert (
        "A restore from a backup made with secrets brings back every access token the "
        "backup held, and each works again, also any you deleted after the backup was "
        "made. `stocker restore` lists them by name and last four characters"
    ) in part
    for name in (
        "stocker-backup-2026-03-04-1440.db",
        "stocker-export-2026-03-04-1440.json",
        "stocker.db.before-restore-20260304-144000",
    ):
        assert name in part, name


def test_the_money_doc_says_what_bringing_trades_in_does() -> None:
    text = MONEY.read_text()
    assert "\n## Bringing trades in\n" in text
    said = _flowing(MONEY)
    part = said.split(" ## Bringing trades in ", 1)[1].split(" ## ", 1)[0]
    fields = Settings.model_fields
    # H12 and H13, by both ways of working out cost; H11; H15.
    for figure in (
        "€1,900.00",
        "€300.00",
        "€1,800.00",
        "€200.00",
        "1.20 = €76.00 where the portfolio is first in, first out",
        "1.20 = €72.00 where it is average cost",
        "100 = £0.742",
        "£14.84",
        "£1,484.00",
        "1 = 1 row is added",
    ):
        assert figure in part, figure
    # Once for a stock, and the rates a few at a time.
    assert f"{after_trade.RATES_AT_ONCE} at a time" in part
    guard = fields["split_guard_minutes"].default
    assert f"in the last {guard} minutes (`STOCKER_SPLIT_GUARD_MINUTES`)" in part
    assert f"within {SAME_SPLIT_DAYS} days of a stored one of the same ratio" in part
    for known in (
        "A row is judged as a typed trade is.",
        "by day, a day's sells last",
        "What is shown is what is written.",
        "is asked, never assumed",
        "Bringing trades in fires no alert and arms none.",
        "Every alert comes in paused",
        "Bringing a file in arms nothing",
        "the file's come in switched off",
        "Reading and writing the file asks no source for anything.",
    ):
        assert known in part, known
    # A re-arm fetches what a sync fetches, and is no longer said to be one request.
    splits_part = said.split("## Splits", 1)[1].split(" ## ", 1)[0]
    assert "That is one request" not in said
    assert "its splits and its dividends, which is two requests or more" in splits_part
    refetch = fields["history_refetch_days"].default
    assert f"in the last {refetch} days (`STOCKER_HISTORY_REFETCH_DAYS`)" in splits_part
    assert "The other splits of the stock are announced all the same." in splits_part
    # In the README too, where the hour an alert is held for is set.
    row = _flowing(README).split("| `STOCKER_SPLIT_GUARD_HOLD_MINUTES` |", 1)[1]
    held = row.split(" | | `STOCKER_", 1)[0]
    assert "is not armed on the price alone after any number of minutes" in held
    # H6, on the pages.
    pages = said.split("## On the pages", 1)[1].split(" ## ", 1)[0]
    for time in ("14:40 UTC", "15:40 in Berlin", "23:40 in Tokyo", "09:40 in New York", "08:30"):
        assert time in pages, time
    # Where what a new alert starts with is set.
    alerts_part = said.split(" ## Alerts ", 1)[1].split(" ## ", 1)[0]
    assert 'under "New alerts" on the Settings page' in alerts_part
    # What is known to go wrong with a file.
    wrong = said.split("## What can go wrong", 1)[1]
    assert "A CSV file read the wrong way gives wrong trades." in wrong
    assert "A backup with secrets needs the same `STOCKER_SECRET_KEY`." in wrong
    # The first steps say of average cost what this document says of it.
    steps = (SOURCE / "web" / "templates" / "_setup_step.html").read_text()
    assert "Average cost: a sell takes the same part of every purchase you still hold." in steps
    assert "a sell takes the same part of every purchase you still hold" in said


def _commands(readme: str) -> list[str]:
    """Every command in the README's ``bash`` blocks, a continued one joined into one line."""
    found: list[str] = []
    for block in re.findall(r"^```bash\n(.*?)^```$", readme, flags=re.MULTILINE | re.DOTALL):
        found.extend(
            " ".join(line.split()) for line in block.replace("\\\n", " ").splitlines() if line
        )
    return found


def test_every_docker_command_in_the_readme_names_the_version_or_the_local_tag() -> None:
    readme = README.read_text()
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    published = f"ghcr.io/greatdane/stocker:{version}"
    assert ":latest" not in readme
    # Every image named anywhere in the README carries a tag, and a tag that exists.
    minor = version.rsplit(".", 1)[0]
    tags = {version, minor, f"{version}-amd64", f"{version}-arm64"}
    for tag in re.findall(r"ghcr\.io/greatdane/stocker(\S*)", readme):
        assert tag.rstrip("`.,)") in {f":{known}" for known in tags}, tag
    for tag in re.findall(r"(?<![/\w.-])stocker:([\w.-]+)", readme):
        assert tag == "dev", tag
    commands = _commands(readme)
    runs = [command for command in commands if command.startswith("docker run ")]
    builds = [command for command in commands if command.startswith("docker build ")]
    assert runs and builds
    for command in runs:
        assert command.split()[-1] in (published, "stocker:dev"), command
    for command in builds:
        assert "-t stocker:dev " in command, command
    # Compose is given the image by the compose file, or by STOCKER_IMAGE for a local build.
    assert "STOCKER_IMAGE=stocker:dev docker compose up -d" in commands
    assert not [command for command in commands if "--build" in command]
    flowing = _flowing(README)
    assert f"`{published}`" in flowing and f"`ghcr.io/greatdane/stocker:{minor}`" in flowing
    assert "There is no `latest` tag" in flowing


def test_the_readme_has_both_run_commands_and_the_warning() -> None:
    readme = README.read_text()
    commands = _commands(readme)
    image = "ghcr.io/greatdane/stocker:0.1.0"
    assert (
        "docker run -d --name stocker --restart unless-stopped "
        f'-p 7865:7865 -v "$PWD/data":/data {image}'
    ) in commands
    assert (
        "docker run -d --name stocker --restart unless-stopped "
        f'-p 127.0.0.1:7865:7865 -v "$PWD/data":/data {image}'
    ) in commands
    assert "never expose the port to the internet" in _flowing(README)
    # The published image comes first, then Compose, then building it yourself.
    order = [
        readme.index("### With Docker\n"),
        readme.index("### With Docker Compose\n"),
        readme.index("### Building the image yourself\n"),
        readme.index("### The data folder\n"),
    ]
    assert order == sorted(order)


def test_the_docker_check_runs_the_commands_the_readme_gives() -> None:
    """What `scripts/docker_check.sh` runs is what the README tells its reader to type."""
    script = (ROOT / "scripts" / "docker_check.sh").read_text()
    commands = _commands(README.read_text())
    for command in (
        "mkdir -p data && chmod 700 data",
        "docker compose up -d",
        "docker compose stop stocker",
        "docker compose run --rm stocker stocker restore /data/stocker-backup.db",
    ):
        assert command in commands, command
        assert command in script, command
    assert "docker compose exec stocker stocker password hash" in commands
    assert "docker compose exec -T stocker stocker password hash" in script
    assert "docker compose exec stocker stocker backup /data/stocker-backup.db" in commands
    assert "docker compose exec -T stocker stocker backup /data/stocker-backup.db" in script
    # The single-machine run, with its name, its port and its image changed.
    assert "--restart unless-stopped" in script and '-v "$PWD/data":/data' in script


def test_the_readme_says_the_open_folder_warning_is_said_once_and_where_it_is_remembered() -> None:
    from stocker.data_dir import SAID_FILE

    flowing = _flowing(README)
    assert "says so in its log once, and again if the folder's permissions change" in flowing
    assert "If it cannot keep that file, it says so each time it starts." in flowing
    assert f"`{SAID_FILE}`" in flowing
    # On Unraid the folder is open as Unraid makes it, and the line to close it is given.
    assert "chmod 700 /mnt/user/appdata/stocker" in _commands(README.read_text())


def test_the_readme_says_another_user_needs_a_folder_of_its_own_and_not_a_volume() -> None:
    """Docker fills a new volume from the image's /data, which belongs to user 1000."""
    flowing = _flowing(README)
    assert (
        "With `--user`, mount a folder that user owns, as the commands above do, and not a "
        "Docker volume"
    ) in flowing
    assert "`:nocopy`" in flowing
    # What scripts/docker_check.sh does to try another user on a volume: nocopy, and a chown.
    script = (ROOT / "scripts" / "docker_check.sh").read_text()
    assert ":/data:nocopy" in script and 'sh -c "chown $2 /data && chmod 700 /data"' in script


def test_the_readme_says_where_each_versions_lgpl_sources_are() -> None:
    flowing = _flowing(README)
    assert (
        "the source archives for each version of the image are attached to that version's "
        "GitHub release, at <https://github.com/Greatdane/stocker/releases>."
    ) in flowing


# --- the top of the README, read as a stranger would -------------------------------------


def _status() -> str:
    return " ".join(README.read_text().split("## Status", 1)[1].split("\n## ", 1)[0].split())


def test_the_status_no_longer_says_images_are_not_published() -> None:
    status = _status()
    for stale in ("not published", "no image", "Early."):
        assert stale not in status, stale
    # What is still set only from the command line is named.
    assert "set only from the command line" in status


def test_the_readme_names_the_version_the_package_has() -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert f"stocker {version}" in _status()


def test_the_readme_says_of_restored_tokens_what_a_restore_says() -> None:
    flowing = _flowing(README)
    restore = (SOURCE / "cli_admin.py").read_text()
    # Ruling 203: none may have been deleted, so none is said to have been.
    assert "deleted since included" not in flowing
    assert "any you deleted after the backup was made" in restore
    assert "also any you deleted after the backup was made" in flowing
    assert "Delete any you no longer use, under Access in Settings." in restore
    assert "delete any you no longer use, under Access in Settings" in flowing
