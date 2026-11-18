"""The documents under ``docs/`` say what the code does, and go on saying it."""

import io
import re
import tokenize
from pathlib import Path

from stocker.config import Settings
from stocker.providers.registry import load_registry

ROOT = Path(__file__).parent.parent
SOURCE = ROOT / "src" / "stocker"
POLLING = ROOT / "docs" / "polling.md"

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
