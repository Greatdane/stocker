"""The documents under ``docs/`` say what the code does, and go on saying it."""

import dataclasses
import io
import re
import tokenize
from pathlib import Path

from stocker.config import Settings
from stocker.domain.exchanges import load_exchange_table
from stocker.providers.market import finnhub_provider
from stocker.providers.registry import ProviderSpec, load_registry

ROOT = Path(__file__).parent.parent
SOURCE = ROOT / "src" / "stocker"
POLLING = ROOT / "docs" / "polling.md"
GUIDE = ROOT / "docs" / "providers.md"
README = ROOT / "README.md"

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
    "daily_sync_hours",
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
