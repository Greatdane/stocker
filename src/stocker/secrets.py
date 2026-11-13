"""Keeping notifier addresses unreadable at rest, and out of sight once saved.

A sealed value carries a marker saying how it was sealed: ``fernet:`` when a
secret key was configured, ``plain:`` when none was.
"""

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from stocker.config import Settings

_FERNET = "fernet:"
_PLAIN = "plain:"


class SecretError(Exception):
    """A sealed value cannot be read. The message never contains the value."""


def _fernet(secret_key: str) -> Fernet:
    """The cipher for a passphrase of any length: its SHA-256 digest is the key."""
    digest = hashlib.sha256(secret_key.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def seal(plain: str, settings: Settings) -> str:
    """Return ``plain`` in the form it is stored in: encrypted when a secret key is set."""
    if settings.secret_key:
        return _FERNET + _fernet(settings.secret_key).encrypt(plain.encode()).decode()
    return _PLAIN + plain


def unseal(sealed: str, settings: Settings) -> str:
    """Return the text ``seal`` was given. Raises ``SecretError`` if it cannot be read."""
    if sealed.startswith(_PLAIN):
        return sealed.removeprefix(_PLAIN)
    if not sealed.startswith(_FERNET):
        raise SecretError("The stored value was not sealed by Stocker.")
    if not settings.secret_key:
        raise SecretError("The stored value is encrypted and no secret key is set.")
    try:
        return _fernet(settings.secret_key).decrypt(sealed.removeprefix(_FERNET)).decode()
    except InvalidToken:
        raise SecretError("The stored value was encrypted with a different secret key.") from None


def mask(plain: str) -> str:
    """What may be shown of a saved address: its scheme and an ellipsis, nothing more."""
    scheme, separator, _rest = plain.partition("://")
    return f"{scheme}://…" if separator else "…"
