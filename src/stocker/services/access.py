"""Who may come in: the one password, the browsers signed in with it, and the access
tokens of the API. The one place any of them is read or written.

Nothing here can be turned back into what it was made from. The password is kept
only as its scrypt hash, one row of ``settings``; a sign-in and a token only as their
SHA-256. A session's value and a token are 256 random bits each, so a fast hash is
enough for them: there is nothing to guess. A password is what a person chose, so
it gets the slow one.

The password itself is deployment: it comes from the environment (``Settings``), is
judged by ``configured_hash`` and is brought into line with what is stored by
``settle_password`` once, when stocker starts. No error here holds a password, a
hash, a session's value or a token.

Each function takes a session and reads or writes on the calling thread; the caller
commits. ``session_good``, ``find_token``, ``stamp_due``, ``tokens`` and ``password_is`` only read.
"""

import base64
import binascii
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from stocker.config import Settings
from stocker.db.models import ApiToken, Setting, SignIn
from stocker.db.session import LOCAL_USER_ID, ensure_local_user
from stocker.i18n import _

# RFC 7914's interactive numbers. 128 x N x r bytes are worked on at once: 16 MiB,
# under the 32 MiB that OpenSSL allows unasked.
SCRYPT_N, SCRYPT_R, SCRYPT_P, SALT_BYTES, KEY_BYTES = 16384, 8, 1, 16, 32
MIN_PASSWORD_LENGTH = 8
SESSION_COOKIE = "stocker_session"
TOKEN_PREFIX = "stk_"
MAX_TOKENS = 20
MAX_TOKEN_NAME = 60
# The row of ``settings`` the hash of the password is kept in.
HASH_KEY = "access_password_hash"

# How a stored hash begins: the name and the three numbers, as this module has them.
# Colons, not dollar signs: a compose file and a shell read ``$16384`` as a variable.
_SEPARATOR = ":"
_PREFIX = ("scrypt", str(SCRYPT_N), str(SCRYPT_R), str(SCRYPT_P))
# How many random bytes a session's value and a token are made from: 256 bits, which
# ``secrets.token_urlsafe`` writes as 43 characters.
_RANDOM_BYTES = 32
_RANDOM_CHARACTERS = 43
_TOKEN_LENGTH = len(TOKEN_PREFIX) + _RANDOM_CHARACTERS
# How many characters of a token are kept to tell it by.
_HINT_CHARACTERS = 4
# A token's last use is written down no more often than this.
_STAMP_EVERY = timedelta(seconds=60)


class AccessError(ValueError):
    """A password, a hash or a token that is refused.

    ``message`` is a sentence for whoever starts stocker, or whoever is making a token.
    It never holds a password, a hash or a token.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class TokenRow:
    """An access token as it can be shown: never the token, only its last four characters."""

    id: int
    name: str
    hint: str
    created_at: datetime
    last_used_at: datetime | None


# --- the hash -------------------------------------------------------------------------------


def hash_password(password: str, *, salt: bytes | None = None) -> str:
    """``password`` in the form it is stored in: ``scrypt:16384:8:1:<salt>:<key>``.

    The salt and the key are in standard base64. The salt is random unless one is
    given, so two hashes of one password differ. Raises ``ValueError`` for a salt
    that is not ``SALT_BYTES`` long.
    """
    if salt is None:
        salt = secrets.token_bytes(SALT_BYTES)
    if len(salt) != SALT_BYTES:
        raise ValueError(f"A salt is {SALT_BYTES} bytes.")
    key = _scrypt(password, salt)
    return _SEPARATOR.join((*_PREFIX, _base64(salt), _base64(key)))


def is_readable_hash(hashed: object) -> bool:
    """Whether ``hashed`` is a hash as ``hash_password`` writes one, to the letter."""
    return _salt_and_key(hashed) is not None


def password_matches(password: str, hashed: str) -> bool:
    """Whether ``hashed`` is a hash of ``password``.

    Never raises. False for a hash that cannot be read, on which no work is done:
    scrypt is only ever run with this module's own numbers, never with numbers read
    from a hash.
    """
    read = _salt_and_key(hashed)
    if read is None or not isinstance(password, str):
        return False
    salt, key = read
    return hmac.compare_digest(_scrypt(password, salt), key)


def _scrypt(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(
        _bytes(password), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=KEY_BYTES
    )


def _bytes(text: str) -> bytes:
    # surrogatepass: a password from an environment that is not UTF-8 arrives with lone
    # surrogates in it, which plain UTF-8 refuses to write. Hashing never raises over one.
    return text.encode("utf-8", "surrogatepass")


def _base64(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _from_base64(text: str) -> bytes | None:
    """The bytes ``text`` is the base64 of, or None unless it is exactly as written here."""
    try:
        value = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None
    # One way of writing each value, and no other: padded, with no stray bits.
    return value if _base64(value) == text else None


def _salt_and_key(hashed: object) -> tuple[bytes, bytes] | None:
    """The salt and the key of a stored hash, or None for anything that is not one.

    The name and the three numbers have to be this module's own, written as it writes
    them: a hash that asks for more work than that is not one this module made, and
    is not worked on.
    """
    if not isinstance(hashed, str):
        return None
    parts = hashed.split(_SEPARATOR)
    if len(parts) != len(_PREFIX) + 2 or tuple(parts[: len(_PREFIX)]) != _PREFIX:
        return None
    salt, key = _from_base64(parts[-2]), _from_base64(parts[-1])
    if salt is None or key is None or len(salt) != SALT_BYTES or len(key) != KEY_BYTES:
        return None
    return salt, key


def _same(stored: str, worked_out: str) -> bool:
    """Whether two hashes are the same, in a time that does not say where they differ."""
    return hmac.compare_digest(_bytes(stored), _bytes(worked_out))


def _sha256(value: str) -> str:
    return hashlib.sha256(_bytes(value)).hexdigest()


# --- what is configured ---------------------------------------------------------------------


def _given(value: str | None) -> str | None:
    """A variable as it was set, or None when it was not, or was set to nothing but spaces."""
    if value is None or not value.strip():
        return None
    return value


def _configured(settings: Settings) -> tuple[str | None, str | None]:
    """The plain password and the given hash, of which one at most is set, both judged.

    Raises ``AccessError`` when both are set, the password is too short, or the hash
    cannot be read.
    """
    password, hashed = _given(settings.password), _given(settings.password_hash)
    if password is not None and hashed is not None:
        raise AccessError(
            _(
                "Both STOCKER_PASSWORD and STOCKER_PASSWORD_HASH are set. "
                "Set one of them and take the other away."
            )
        )
    if password is not None and len(password) < MIN_PASSWORD_LENGTH:
        raise AccessError(
            _(
                "The password in STOCKER_PASSWORD is too short. "
                "It needs at least {least} characters."
            ).format(least=MIN_PASSWORD_LENGTH)
        )
    if hashed is not None and not is_readable_hash(hashed):
        raise AccessError(
            _(
                "STOCKER_PASSWORD_HASH is not a hash stocker can read. Set it to exactly "
                "what `stocker password hash` prints, with nothing before or after it."
            )
        )
    return password, hashed


def configured_hash(settings: Settings) -> str | None:
    """The hash of the password the environment sets, or None when it sets none.

    For ``STOCKER_PASSWORD_HASH`` that is the hash as given; for ``STOCKER_PASSWORD`` a
    hash with a salt of its own, new each time this is called. A variable that is
    empty or only spaces is not set; any other is taken exactly, spaces and all.

    Raises ``AccessError``, whose sentence says which, when both are set, the password
    has fewer than ``MIN_PASSWORD_LENGTH`` characters, or the hash cannot be read.
    """
    password, hashed = _configured(settings)
    if password is not None:
        return hash_password(password)
    return hashed


# --- the stored hash ------------------------------------------------------------------------


def _stored_hash(session: Session) -> Any:
    row = session.get(Setting, (LOCAL_USER_ID, HASH_KEY))
    return None if row is None else row.value


def _store_hash(session: Session, hashed: str) -> None:
    ensure_local_user(session)
    row = session.get(Setting, (LOCAL_USER_ID, HASH_KEY))
    if row is None:
        session.add(Setting(user_id=LOCAL_USER_ID, key=HASH_KEY, value=hashed))
    else:
        row.value = hashed
    session.flush()


def settle_password(session: Session, settings: Settings, now: datetime) -> bool:
    """Bring what is stored into line with the password the environment sets. True when
    there is a password, False when there is none.

    Called once, when stocker starts.

    - No password: the stored hash is deleted, and every sign-in with it.
    - ``STOCKER_PASSWORD`` that the stored hash is a hash of: nothing changes, and
      everyone stays signed in. Otherwise its hash is stored and every sign-in ended.
    - ``STOCKER_PASSWORD_HASH``: stored as given when it differs from what is stored,
      and every sign-in ended then.

    Sign-ins that have run out by ``now`` are deleted too. Access tokens are never
    touched. Raises ``AccessError`` as ``configured_hash`` does, having changed nothing.
    """
    password, hashed = _configured(settings)
    stored = _stored_hash(session)
    if password is None and hashed is None:
        session.execute(
            delete(Setting).where(Setting.user_id == LOCAL_USER_ID, Setting.key == HASH_KEY)
        )
        end_all_sessions(session)
        return False
    if password is not None:
        # Asked of the stored hash first: a hash made anew would never equal it.
        changed = None if password_matches(password, stored) else hash_password(password)
    else:
        changed = None if stored == hashed else hashed
    if changed is not None:
        _store_hash(session, changed)
        end_all_sessions(session)
    _delete_expired(session, now)
    return True


def password_is(session: Session, typed: str) -> bool:
    """Whether ``typed`` is the password, judged against the stored hash. Reads only.

    False when no hash is stored, or what is stored cannot be read.
    """
    return password_matches(typed, _stored_hash(session))


# --- sign-ins -------------------------------------------------------------------------------


def start_session(session: Session, now: datetime, days: int) -> str:
    """Sign a browser in for ``days`` days from ``now``, and return the cookie's value.

    The value is kept nowhere: only its SHA-256 is stored. Sign-ins that have run out
    by ``now`` are deleted on the way.
    """
    ensure_local_user(session)
    _delete_expired(session, now)
    value = secrets.token_urlsafe(_RANDOM_BYTES)
    session.add(
        SignIn(
            user_id=LOCAL_USER_ID,
            token_hash=_sha256(value),
            created_at=now,
            expires_at=now + timedelta(days=days),
        )
    )
    session.flush()
    return value


def session_good(session: Session, value: str, now: datetime) -> bool:
    """Whether ``value`` is the cookie of a sign-in that has not run out. Reads only.

    One that has run out is not good, and is left where it is: ``start_session`` and
    ``settle_password`` delete those.
    """
    row = _sign_in(session, value)
    return row is not None and now < row.expires_at


def end_session(session: Session, value: str) -> None:
    """Sign out the browser whose cookie is ``value``. Nothing for one that is not signed in."""
    row = _sign_in(session, value)
    if row is not None:
        session.delete(row)
        session.flush()


def end_all_sessions(session: Session) -> int:
    """Sign every browser out. Returns how many were signed in, run out or not."""
    return _deleted(session.execute(delete(SignIn)))


def _sign_in(session: Session, value: str) -> SignIn | None:
    if not isinstance(value, str) or len(value) != _RANDOM_CHARACTERS:
        return None
    hashed = _sha256(value)
    row = session.scalars(select(SignIn).where(SignIn.token_hash == hashed)).one_or_none()
    if row is None or not _same(row.token_hash, hashed):
        return None
    return row


def _delete_expired(session: Session, now: datetime) -> None:
    session.execute(delete(SignIn).where(SignIn.expires_at <= now))


def _deleted(result: Any) -> int:
    assert isinstance(result, CursorResult)
    return int(result.rowcount)


# --- access tokens --------------------------------------------------------------------------


def create_token(session: Session, name: str, now: datetime) -> tuple[TokenRow, str]:
    """Make an access token called ``name``. Returns it as it is listed, and the token.

    The token is ``stk_`` and 43 characters, and this is the only time it is ever to
    be had: only its SHA-256 and its last four characters are stored. The space around
    a name is dropped.

    Raises ``AccessError``, having stored nothing, for a name that is empty or longer
    than ``MAX_TOKEN_NAME``, and when there are ``MAX_TOKENS`` already.
    """
    name = name.strip()
    if not name:
        raise AccessError(_("Give the token a name, so you can tell it from the others."))
    if len(name) > MAX_TOKEN_NAME:
        raise AccessError(
            _("A token's name can be {most} characters at most.").format(most=MAX_TOKEN_NAME)
        )
    ensure_local_user(session)
    count = session.scalar(select(func.count()).select_from(ApiToken)) or 0
    if count >= MAX_TOKENS:
        raise AccessError(
            _(
                "There are {most} tokens already, and that is the most there can be. "
                "Delete one you no longer use first."
            ).format(most=MAX_TOKENS)
        )
    token = TOKEN_PREFIX + secrets.token_urlsafe(_RANDOM_BYTES)
    row = ApiToken(
        user_id=LOCAL_USER_ID,
        name=name,
        token_hash=_sha256(token),
        hint=token[-_HINT_CHARACTERS:],
        created_at=now,
        last_used_at=None,
    )
    session.add(row)
    session.flush()
    return _token_row(row), token


def tokens(session: Session) -> list[TokenRow]:
    """Every access token, oldest first. Reads only."""
    found = session.scalars(select(ApiToken).order_by(ApiToken.created_at, ApiToken.id))
    return [_token_row(row) for row in found]


def delete_token(session: Session, token_id: int) -> None:
    """Delete an access token: it is good no longer. Raises ``KeyError`` when it is not there."""
    row = session.get(ApiToken, token_id)
    if row is None:
        raise KeyError(token_id)
    session.delete(row)
    session.flush()


def find_token(session: Session, presented: str, now: datetime) -> TokenRow | None:
    """The access token ``presented`` is, or None when it is none. Reads only.

    Its last use is not written down here: ``stamp_token`` does that, in a transaction
    of the caller's choosing. A token does not run out, so ``now`` decides nothing yet.
    """
    row = _token(session, presented)
    return None if row is None else _token_row(row)


def stamp_due(token: TokenRow, now: datetime) -> bool:
    """Whether ``stamp_token`` would write for a token read as ``token``: its last use
    is not noted, or was noted more than a minute before ``now``."""
    return _stamp_due(token.last_used_at, now)


def stamp_token(session: Session, presented: str, now: datetime) -> None:
    """Note that the token ``presented`` was used at ``now``, unless that was noted
    within the last minute.

    A script that asks every few seconds then writes once a minute, not every time.
    The token is found by what was presented, never by its row's number: a number
    freed by a deleted token and given to a new one stamps nothing. Nothing for a
    token that is no longer there.
    """
    row = _token(session, presented)
    if row is not None and _stamp_due(row.last_used_at, now):
        row.last_used_at = now
        session.flush()


def _stamp_due(last_used_at: datetime | None, now: datetime) -> bool:
    return last_used_at is None or now - last_used_at > _STAMP_EVERY


def _token(session: Session, presented: str) -> ApiToken | None:
    if (
        not isinstance(presented, str)
        or len(presented) != _TOKEN_LENGTH
        or not presented.startswith(TOKEN_PREFIX)
    ):
        return None
    hashed = _sha256(presented)
    row = session.scalars(select(ApiToken).where(ApiToken.token_hash == hashed)).one_or_none()
    if row is None or not _same(row.token_hash, hashed):
        return None
    return row


def _token_row(row: ApiToken) -> TokenRow:
    return TokenRow(
        id=row.id,
        name=row.name,
        hint=row.hint,
        created_at=row.created_at,
        last_used_at=row.last_used_at,
    )
