from pathlib import Path

import pytest

from stocker.config import Settings
from stocker.secrets import SecretError, mask, seal, unseal

ADDRESS = "ntfy://ntfy.sh/my-topic"


def settings_with(tmp_path: Path, secret_key: str | None) -> Settings:
    return Settings(data_dir=tmp_path, secret_key=secret_key)


def test_seal_roundtrip_with_key(tmp_path: Path) -> None:
    settings = settings_with(tmp_path, "a long passphrase")
    sealed = seal(ADDRESS, settings)
    assert sealed.startswith("fernet:")
    assert "my-topic" not in sealed
    assert unseal(sealed, settings) == ADDRESS


def test_seal_without_key_is_marked_plain(tmp_path: Path) -> None:
    settings = settings_with(tmp_path, None)
    sealed = seal(ADDRESS, settings)
    assert sealed == f"plain:{ADDRESS}"
    assert unseal(sealed, settings) == ADDRESS


def test_plain_value_is_still_readable_after_a_key_is_set(tmp_path: Path) -> None:
    sealed = seal(ADDRESS, settings_with(tmp_path, None))
    assert unseal(sealed, settings_with(tmp_path, "a long passphrase")) == ADDRESS


def test_unseal_with_wrong_key_raises(tmp_path: Path) -> None:
    sealed = seal(ADDRESS, settings_with(tmp_path, "a long passphrase"))
    with pytest.raises(SecretError) as excinfo:
        unseal(sealed, settings_with(tmp_path, "another passphrase"))
    assert sealed not in str(excinfo.value)


def test_unseal_fernet_value_without_a_key_raises(tmp_path: Path) -> None:
    sealed = seal(ADDRESS, settings_with(tmp_path, "a long passphrase"))
    with pytest.raises(SecretError):
        unseal(sealed, settings_with(tmp_path, None))


def test_unseal_refuses_a_value_with_no_known_marker(tmp_path: Path) -> None:
    with pytest.raises(SecretError) as excinfo:
        unseal(ADDRESS, settings_with(tmp_path, None))
    assert "my-topic" not in str(excinfo.value)


def test_mask_hides_everything_after_scheme() -> None:
    assert mask("ntfy://ntfy.sh/my-topic") == "ntfy://…"


def test_mask_of_text_without_a_scheme_shows_nothing() -> None:
    assert mask("my-topic") == "…"
