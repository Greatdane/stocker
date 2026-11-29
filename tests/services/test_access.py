"""The password, kept only as its hash; sign-ins and access tokens, kept only as theirs.

Every password, salt and token here is made up.
"""

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from stocker.config import Settings
from stocker.db.models import ApiToken, Setting, SignIn
from stocker.db.session import LOCAL_USER_ID
from stocker.services import access
from stocker.services.access import (
    HASH_KEY,
    KEY_BYTES,
    MAX_TOKEN_NAME,
    MAX_TOKENS,
    MIN_PASSWORD_LENGTH,
    SALT_BYTES,
    SCRYPT_N,
    SCRYPT_P,
    SCRYPT_R,
    SESSION_COOKIE,
    TOKEN_PREFIX,
    AccessError,
    TokenRow,
    configured_hash,
    create_token,
    delete_token,
    end_all_sessions,
    end_session,
    find_token,
    hash_password,
    is_readable_hash,
    password_is,
    password_matches,
    session_good,
    settle_password,
    stamp_due,
    stamp_token,
    start_session,
    tokens,
)

NOW = datetime(2026, 3, 4, 14, 40, tzinfo=UTC)
PASSWORD = "correct horse"
SALT = b"0123456789abcdef"
# Made up, like every other value here.
PLAIN = "hunter22-plain"
# H2.
STORED = "scrypt:16384:8:1:MDEyMzQ1Njc4OWFiY2RlZg==:0LupyHkzAIgDr9UDsriAAf87vMbCbcaUfDvFOAHk0D0="
# H3.
TOKEN = "stk_" + "A" * 43
H3_DIGEST = "3c332b2544d5ec413a01e0a705eaa4f60bbb85aea16f7912f3bc57a57c1fb1cb"


def settings(**values: Any) -> Settings:
    return Settings(provider="fake", scheduler_enabled=False, **values)


def stored_hash(session: Session) -> Any:
    row = session.get(Setting, (LOCAL_USER_ID, HASH_KEY))
    return None if row is None else row.value


def sign_ins(session: Session) -> list[SignIn]:
    return list(session.scalars(select(SignIn).order_by(SignIn.id)))


class Writes:
    """Counts what a session sends to the database that is not a read."""

    def __init__(self, session: Session) -> None:
        self.statements: list[str] = []
        event.listen(session.get_bind(), "before_cursor_execute", self._seen)

    def _seen(self, _conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        if not statement.lstrip().upper().startswith(("SELECT", "PRAGMA")):
            self.statements.append(statement)


# --- the hash -------------------------------------------------------------------------------


def test_the_numbers_are_the_ones_the_plan_chose() -> None:
    assert (SCRYPT_N, SCRYPT_R, SCRYPT_P, SALT_BYTES, KEY_BYTES) == (16384, 8, 1, 16, 32)
    assert MIN_PASSWORD_LENGTH == 8
    assert SESSION_COOKIE == "stocker_session"
    assert (TOKEN_PREFIX, MAX_TOKENS, MAX_TOKEN_NAME) == ("stk_", 20, 60)
    assert HASH_KEY == "access_password_hash"


def test_scrypt_is_set_up_as_the_rfc_has_it() -> None:
    """H1: RFC 7914's third vector, through hashlib with the module's own numbers."""
    key = hashlib.scrypt(
        b"pleaseletmein", salt=b"SodiumChloride", n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=64
    )
    assert key.hex().startswith("7023bdcb3afd7348")
    assert key.hex().endswith("dfcf017b45575887")


def test_the_stored_form_of_a_password() -> None:
    """H2."""
    assert hash_password(PASSWORD, salt=SALT) == STORED
    # No character a compose file or a shell reads as a variable (ruling 149).
    assert "$" not in STORED
    assert is_readable_hash(STORED)


def test_the_right_password_matches_and_no_other() -> None:
    assert password_matches(PASSWORD, STORED)
    for wrong in ("correct horse ", "Correct horse", " correct horse", "correct  horse", "", "x"):
        assert not password_matches(wrong, STORED), repr(wrong)
    # Letters outside ASCII are kept as typed.
    hashed = hash_password("pässwörd-長い", salt=SALT)
    assert password_matches("pässwörd-長い", hashed)
    assert not password_matches("password-長い", hashed)


@pytest.mark.parametrize(
    "hashed",
    [
        "",
        "scrypt:",
        "scrypt:16384:8:1:!!:!!",
        "bcrypt:16384:8:1:MDEyMzQ1Njc4OWFiY2RlZg==:0LupyHkzAIgDr9UDsriAAf87vMbCbcaUfDvFOAHk0D0=",
        # Numbers that are not this module's: never worked on, however they read.
        "scrypt:1048576:8:1:MDEyMzQ1Njc4OWFiY2RlZg==:0LupyHkzAIgDr9UDsriAAf87vMbCbcaUfDvFOAHk0D0=",
        "scrypt:2:8:1:MDEyMzQ1Njc4OWFiY2RlZg==:0LupyHkzAIgDr9UDsriAAf87vMbCbcaUfDvFOAHk0D0=",
        "scrypt:16384:1024:1:MDEyMzQ1Njc4OWFiY2RlZg==:0LupyHkzAIgDr9UDsriAAf87vMbCbcaUfDvFOAHk0D0=",
        "scrypt:16384:8:64:MDEyMzQ1Njc4OWFiY2RlZg==:0LupyHkzAIgDr9UDsriAAf87vMbCbcaUfDvFOAHk0D0=",
        "scrypt:016384:8:1:MDEyMzQ1Njc4OWFiY2RlZg==:0LupyHkzAIgDr9UDsriAAf87vMbCbcaUfDvFOAHk0D0=",
        # The form before ruling 149.
        "scrypt$16384$8$1$MDEyMzQ1Njc4OWFiY2RlZg==$0LupyHkzAIgDr9UDsriAAf87vMbCbcaUfDvFOAHk0D0=",
        # A part too many, a part too few, a salt or a key of the wrong length.
        STORED + ":",
        STORED + ":AAAA",
        "scrypt:16384:8:1:MDEyMzQ1Njc4OWFiY2RlZg==",
        "scrypt:16384:8:1:MDEyMw==:0LupyHkzAIgDr9UDsriAAf87vMbCbcaUfDvFOAHk0D0=",
        "scrypt:16384:8:1:MDEyMzQ1Njc4OWFiY2RlZg==:0LupyHkzAIg=",
        "scrypt:16384:8:1::",
        # Space around it, or inside it.
        STORED + " ",
        " " + STORED,
        STORED + "\n",
        # Not base64 as it is written here: the unpadded and the URL-safe forms.
        "scrypt:16384:8:1:MDEyMzQ1Njc4OWFiY2RlZg:0LupyHkzAIgDr9UDsriAAf87vMbCbcaUfDvFOAHk0D0",
        "scrypt:16384:8:1:MDEyMzQ1Njc4OWFiY2RlZg==:0LupyHkzAIgDr9UDsriAAf87vMbCbcaUfDvFOAHk0D0\x00",
        "scrypt:16384:8:1:MDEyMzQ1Njc4OWFiY2RlZg==:0LupyHkzAIgDr9UDsriAAf87vMbCbcaUfDvFOAHk0Dé=",
    ],
)
def test_a_hash_that_cannot_be_read_matches_nothing(
    hashed: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def worked(*_args: Any, **_kwargs: Any) -> bytes:
        raise AssertionError("scrypt was run on a hash that cannot be read")

    # Not run at all: so never for seconds, and never with numbers it was handed.
    monkeypatch.setattr(access.hashlib, "scrypt", worked)
    assert not is_readable_hash(hashed)
    assert password_matches(PASSWORD, hashed) is False
    assert password_matches("", hashed) is False


@pytest.mark.parametrize("hashed", [None, 7, b"scrypt", ["scrypt"], {"a": 1}, True])
def test_a_stored_value_that_is_no_text_matches_nothing(hashed: Any) -> None:
    assert not is_readable_hash(hashed)
    assert password_matches(PASSWORD, hashed) is False


def test_two_hashes_of_one_password_differ() -> None:
    first, second = hash_password(PASSWORD), hash_password(PASSWORD)
    assert first != second
    assert first.split(":")[4] != second.split(":")[4]
    for hashed in (first, second):
        assert is_readable_hash(hashed)
        assert password_matches(PASSWORD, hashed)
        assert PASSWORD not in hashed


def test_a_salt_of_the_wrong_length_is_refused() -> None:
    with pytest.raises(ValueError):
        hash_password(PASSWORD, salt=b"short")


# --- what is configured ---------------------------------------------------------------------


def test_no_variable_set_is_no_password() -> None:
    assert configured_hash(settings()) is None


def test_both_variables_set_is_refused() -> None:
    with pytest.raises(AccessError) as refused:
        configured_hash(settings(password=PLAIN, password_hash=STORED))
    message = refused.value.message
    assert "STOCKER_PASSWORD" in message and "STOCKER_PASSWORD_HASH" in message
    for text in (message, str(refused.value), repr(refused.value)):
        assert PLAIN not in text
        assert STORED not in text and "MDEyMzQ1" not in text


def test_a_password_of_seven_characters_is_refused_and_eight_is_taken() -> None:
    with pytest.raises(AccessError) as refused:
        configured_hash(settings(password="seven77"))
    assert "8" in refused.value.message
    assert "seven77" not in refused.value.message + repr(refused.value)

    hashed = configured_hash(settings(password="eight888"))
    assert hashed is not None and is_readable_hash(hashed)
    assert password_matches("eight888", hashed)
    assert "eight888" not in hashed
    # Counted in characters, not bytes: eight of any letters.
    hashed = configured_hash(settings(password="ääääääää"))
    assert hashed is not None and password_matches("ääääääää", hashed)
    with pytest.raises(AccessError):
        configured_hash(settings(password="äääääää"))


@pytest.mark.parametrize("blank", ["", " ", "   ", "\t", " \n "])
def test_a_blank_password_is_no_password(blank: str) -> None:
    assert configured_hash(settings(password=blank)) is None
    assert configured_hash(settings(password_hash=blank)) is None
    assert configured_hash(settings(password=blank, password_hash=blank)) is None
    # And a blank one beside a set one is not "both".
    assert configured_hash(settings(password=blank, password_hash=STORED)) == STORED
    hashed = configured_hash(settings(password=PASSWORD, password_hash=blank))
    assert hashed is not None and password_matches(PASSWORD, hashed)


def test_a_password_is_taken_exactly_spaces_and_all() -> None:
    hashed = configured_hash(settings(password=" correct horse "))
    assert hashed is not None
    assert password_matches(" correct horse ", hashed)
    assert not password_matches("correct horse", hashed)


def test_a_given_hash_is_the_hash() -> None:
    assert configured_hash(settings(password_hash=STORED)) == STORED


@pytest.mark.parametrize(
    "unreadable",
    [
        "correct horse",
        "scrypt$16384$8$1$MDEyMzQ1Njc4OWFiY2RlZg==$0LupyHkzAIgDr9UDsriAAf87vMbCbcaUfDvFOAHk0D0=",
        "scrypt:1048576:8:1:MDEyMzQ1Njc4OWFiY2RlZg==:0LupyHkzAIgDr9UDsriAAf87vMbCbcaUfDvFOAHk0D0=",
        STORED + " ",
    ],
)
def test_a_given_hash_that_cannot_be_read_is_refused(unreadable: str) -> None:
    with pytest.raises(AccessError) as refused:
        configured_hash(settings(password_hash=unreadable))
    message = refused.value.message
    assert "STOCKER_PASSWORD_HASH" in message and "stocker password hash" in message
    assert unreadable.strip() not in message + repr(refused.value)
    assert "MDEyMzQ1" not in message and "correct horse" not in message


# --- the stored hash ------------------------------------------------------------------------


def test_a_password_set_for_the_first_time_is_stored_only_as_its_hash(session: Session) -> None:
    assert settle_password(session, settings(password=PASSWORD), NOW) is True
    session.commit()
    session.expire_all()

    hashed = stored_hash(session)
    assert is_readable_hash(hashed) and password_matches(PASSWORD, hashed)
    assert PASSWORD not in hashed
    assert password_is(session, PASSWORD)
    assert not password_is(session, "correct horse ")
    assert not password_is(session, "")


def test_with_no_stored_hash_no_password_is_right(session: Session) -> None:
    assert settle_password(session, settings(), NOW) is False
    assert stored_hash(session) is None
    assert not password_is(session, "")
    assert not password_is(session, PASSWORD)
    # Nor against something stored that is no hash.
    for value in ("", "correct horse", 7, ["x"]):
        access._store_hash(session, value)  # type: ignore[arg-type]
        assert not password_is(session, PASSWORD)
        assert not password_is(session, "")


def test_the_same_password_after_a_restart_keeps_everyone_signed_in(session: Session) -> None:
    settle_password(session, settings(password=PASSWORD), NOW)
    value = start_session(session, NOW, 30)
    session.commit()
    first = stored_hash(session)

    later = NOW + timedelta(days=3)
    assert settle_password(session, settings(password=PASSWORD), later) is True
    session.commit()

    # The very same hash: not one newly salted.
    assert stored_hash(session) == first
    assert session_good(session, value, later)


def test_the_same_hash_after_a_restart_keeps_everyone_signed_in(session: Session) -> None:
    assert settle_password(session, settings(password_hash=STORED), NOW) is True
    value = start_session(session, NOW, 30)
    session.commit()
    assert stored_hash(session) == STORED

    assert settle_password(session, settings(password_hash=STORED), NOW) is True
    session.commit()
    assert stored_hash(session) == STORED
    assert session_good(session, value, NOW)
    assert password_is(session, PASSWORD)

    # The plain password in place of its own hash is the same password still.
    assert settle_password(session, settings(password=PASSWORD), NOW) is True
    session.commit()
    assert stored_hash(session) == STORED
    assert session_good(session, value, NOW)


def test_a_changed_password_signs_everyone_out(session: Session) -> None:
    settle_password(session, settings(password=PASSWORD), NOW)
    first, second = start_session(session, NOW, 30), start_session(session, NOW, 30)
    token, shown = create_token(session, "A script", NOW)
    session.commit()
    before = stored_hash(session)

    assert settle_password(session, settings(password="another horse"), NOW) is True
    session.commit()

    assert stored_hash(session) != before
    assert password_is(session, "another horse") and not password_is(session, PASSWORD)
    assert sign_ins(session) == []
    assert not session_good(session, first, NOW) and not session_good(session, second, NOW)
    # A token is not a sign-in: it is as good as it was.
    assert find_token(session, shown, NOW) == token


def test_a_changed_hash_signs_everyone_out(session: Session) -> None:
    settle_password(session, settings(password_hash=STORED), NOW)
    value = start_session(session, NOW, 30)
    session.commit()

    other = hash_password("another horse", salt=SALT)
    assert settle_password(session, settings(password_hash=other), NOW) is True
    session.commit()

    assert stored_hash(session) == other
    assert not session_good(session, value, NOW)
    assert password_is(session, "another horse") and not password_is(session, PASSWORD)

    # The same password under another salt is another hash: stored as given.
    again = hash_password("another horse", salt=b"fedcba9876543210")
    value = start_session(session, NOW, 30)
    settle_password(session, settings(password_hash=again), NOW)
    assert stored_hash(session) == again
    assert not session_good(session, value, NOW)


def test_taking_the_password_away_forgets_the_hash_and_the_sign_ins_and_keeps_the_tokens(
    session: Session,
) -> None:
    settle_password(session, settings(password=PASSWORD), NOW)
    value = start_session(session, NOW, 30)
    token, shown = create_token(session, "A script", NOW)
    session.commit()

    assert settle_password(session, settings(), NOW) is False
    session.commit()
    session.expire_all()

    assert stored_hash(session) is None
    assert session.get(Setting, (LOCAL_USER_ID, HASH_KEY)) is None
    assert sign_ins(session) == []
    assert not session_good(session, value, NOW)
    assert not password_is(session, PASSWORD)
    assert tokens(session) == [token]
    assert find_token(session, shown, NOW) == token

    # A blank variable takes it away as an unset one does.
    settle_password(session, settings(password=PASSWORD), NOW)
    assert settle_password(session, settings(password="  "), NOW) is False
    assert stored_hash(session) is None


def test_a_password_that_is_refused_changes_nothing_stored(session: Session) -> None:
    settle_password(session, settings(password=PASSWORD), NOW)
    value = start_session(session, NOW, 30)
    session.commit()
    before = stored_hash(session)

    for wrong in (
        settings(password="short"),
        settings(password=PASSWORD, password_hash=STORED),
        settings(password_hash="scrypt:nothing"),
    ):
        with pytest.raises(AccessError):
            settle_password(session, wrong, NOW)
    assert stored_hash(session) == before
    assert session_good(session, value, NOW)


def test_settling_the_password_deletes_the_sign_ins_that_ran_out(session: Session) -> None:
    settle_password(session, settings(password=PASSWORD), NOW)
    old = start_session(session, NOW - timedelta(days=30), 30)  # ran out this very second
    older = start_session(session, NOW - timedelta(days=45), 30)
    good = start_session(session, NOW - timedelta(days=29), 30)
    session.commit()
    assert len(sign_ins(session)) == 3

    settle_password(session, settings(password=PASSWORD), NOW)
    session.commit()

    assert [row.token_hash for row in sign_ins(session)] == [
        hashlib.sha256(good.encode()).hexdigest()
    ]
    assert session_good(session, good, NOW)
    assert not session_good(session, old, NOW) and not session_good(session, older, NOW)


# --- sign-ins -------------------------------------------------------------------------------


def test_a_session_lasts_thirty_days_to_the_second(session: Session) -> None:
    """H4."""
    value = start_session(session, NOW, 30)
    session.commit()

    (row,) = sign_ins(session)
    assert row.user_id == LOCAL_USER_ID
    assert row.created_at == NOW
    assert row.expires_at == datetime(2026, 4, 3, 14, 40, tzinfo=UTC)
    assert (row.expires_at - row.created_at).total_seconds() == 2_592_000
    assert session_good(session, value, NOW)
    assert session_good(session, value, datetime(2026, 4, 3, 14, 39, 59, tzinfo=UTC))
    assert session_good(session, value, datetime(2026, 4, 3, 14, 39, 59, 999_999, tzinfo=UTC))
    assert not session_good(session, value, datetime(2026, 4, 3, 14, 40, tzinfo=UTC))
    assert not session_good(session, value, datetime(2026, 4, 3, 14, 40, 1, tzinfo=UTC))

    one_day = start_session(session, NOW, 1)
    assert session_good(session, one_day, NOW + timedelta(seconds=86_399))
    assert not session_good(session, one_day, NOW + timedelta(seconds=86_400))


def test_only_the_sha256_of_a_session_is_stored(session: Session) -> None:
    value = start_session(session, NOW, 30)
    session.commit()

    # 256 random bits, in letters a cookie takes.
    assert len(value) == 43
    assert set(value) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
    (row,) = sign_ins(session)
    assert row.token_hash == hashlib.sha256(value.encode()).hexdigest()
    assert len(row.token_hash) == 64
    connection = session.connection()
    for table in ("sessions", "settings"):
        for stored in connection.exec_driver_sql(f"SELECT * FROM {table}"):
            assert value not in repr(tuple(stored))
    assert value not in repr(row)

    # No two alike.
    assert start_session(session, NOW, 30) != value


def test_nothing_that_is_no_session_is_good(session: Session) -> None:
    value = start_session(session, NOW, 30)
    session.commit()
    (row,) = sign_ins(session)

    for wrong in ("", " ", value + " ", value[:-1], value.upper(), row.token_hash, "x" * 10_000):
        assert not session_good(session, wrong, NOW), wrong[:50]
    assert session_good(session, value, NOW)


def test_signing_out_ends_one_session_and_signing_everyone_out_ends_all(
    session: Session,
) -> None:
    first, second, third = (start_session(session, NOW, 30) for _ in range(3))
    session.commit()

    end_session(session, first)
    session.commit()
    assert not session_good(session, first, NOW)
    assert session_good(session, second, NOW) and session_good(session, third, NOW)
    # One that is not there, or is nothing at all, is ended without complaint.
    end_session(session, first)
    end_session(session, "")
    end_session(session, "no such session")
    assert len(sign_ins(session)) == 2

    assert end_all_sessions(session) == 2
    session.commit()
    assert sign_ins(session) == []
    assert not session_good(session, second, NOW) and not session_good(session, third, NOW)
    assert end_all_sessions(session) == 0


def test_a_new_sign_in_deletes_the_expired_ones(session: Session) -> None:
    old = start_session(session, NOW - timedelta(days=30), 30)  # ran out this very second
    older = start_session(session, NOW - timedelta(days=45), 30)
    good = start_session(session, NOW - timedelta(days=29), 30)
    session.commit()
    assert len(sign_ins(session)) == 3

    new = start_session(session, NOW, 30)
    session.commit()

    assert sorted(row.token_hash for row in sign_ins(session)) == sorted(
        hashlib.sha256(value.encode()).hexdigest() for value in (good, new)
    )
    assert not session_good(session, old, NOW) and not session_good(session, older, NOW)


# --- access tokens --------------------------------------------------------------------------


def test_a_token_is_47_characters_and_stored_as_its_sha256(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H3."""
    asked: list[int] = []

    def made_up(nbytes: int) -> str:
        asked.append(nbytes)
        return "A" * 43

    monkeypatch.setattr(access.secrets, "token_urlsafe", made_up)
    row, shown = create_token(session, "  The kitchen display ", NOW)
    session.commit()

    assert asked == [32]  # 256 random bits
    assert shown == TOKEN and len(shown) == 47
    assert row == TokenRow(
        id=row.id, name="The kitchen display", hint="AAAA", created_at=NOW, last_used_at=None
    )
    (stored,) = session.scalars(select(ApiToken))
    assert stored.token_hash == H3_DIGEST
    assert (stored.user_id, stored.name, stored.hint) == (
        LOCAL_USER_ID,
        "The kitchen display",
        "AAAA",
    )
    assert (stored.created_at, stored.last_used_at) == (NOW, None)
    for kept in session.connection().exec_driver_sql("SELECT * FROM api_tokens"):
        assert TOKEN not in repr(tuple(kept)) and "A" * 5 not in repr(tuple(kept))
    assert TOKEN not in repr(row) and TOKEN not in repr(stored)

    assert find_token(session, TOKEN, NOW) == row
    assert tokens(session) == [row]


def test_a_token_as_it_is_really_made(session: Session) -> None:
    _row, first = create_token(session, "One", NOW)
    row, second = create_token(session, "Two", NOW)
    assert first != second
    for shown in (first, second):
        assert shown.startswith("stk_") and len(shown) == 47
        assert set(shown[4:]) <= set(
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        )
    assert row.hint == second[-4:]
    assert find_token(session, second, NOW) == row


def test_tokens_are_listed_oldest_first(session: Session) -> None:
    later, _ = create_token(session, "Later", NOW + timedelta(hours=1))
    first, _ = create_token(session, "First", NOW)
    same_moment, _ = create_token(session, "Same moment", NOW)
    session.commit()

    assert tokens(session) == [first, same_moment, later]
    assert [token.name for token in tokens(session)] == ["First", "Same moment", "Later"]


def test_a_deleted_token_is_good_no_longer(session: Session) -> None:
    kept, kept_shown = create_token(session, "Kept", NOW)
    gone, gone_shown = create_token(session, "Gone", NOW)
    session.commit()

    delete_token(session, gone.id)
    session.commit()

    assert find_token(session, gone_shown, NOW) is None
    assert find_token(session, kept_shown, NOW) == kept
    assert tokens(session) == [kept]
    with pytest.raises(KeyError):
        delete_token(session, gone.id)
    with pytest.raises(KeyError):
        delete_token(session, 999)
    assert tokens(session) == [kept]


def test_a_token_in_use_is_stamped_at_most_once_a_minute(session: Session) -> None:
    _, shown = create_token(session, "A script that polls", NOW)
    other, _ = create_token(session, "Never used", NOW)
    session.commit()

    def last_used() -> datetime | None:
        session.expire_all()
        found = find_token(session, shown, NOW)
        assert found is not None
        return found.last_used_at

    assert last_used() is None
    stamp_token(session, shown, NOW)
    session.commit()
    assert last_used() == NOW

    writes = Writes(session)
    for seconds in (1, 30, 59, 60):
        stamp_token(session, shown, NOW + timedelta(seconds=seconds))
        session.commit()
        assert last_used() == NOW, seconds
    # And earlier than the stamp, as a clock set back would have it: nothing.
    stamp_token(session, shown, NOW - timedelta(hours=1))
    session.commit()
    assert last_used() == NOW
    assert writes.statements == []

    after = NOW + timedelta(seconds=60, microseconds=1)
    stamp_token(session, shown, after)
    session.commit()
    assert last_used() == after
    assert len(writes.statements) == 1

    # A token deleted between the look and the stamp is nothing to stamp.
    stamp_token(session, TOKEN, NOW)
    session.commit()
    assert tokens(session)[1] == other and other.last_used_at is None


def test_a_token_is_stamped_by_what_was_presented_never_by_its_number(session: Session) -> None:
    """Review m2 of Task 1: a number freed by a deleted token goes to the next one made."""
    gone, gone_shown = create_token(session, "Deleted between the look and the stamp", NOW)
    session.commit()
    delete_token(session, gone.id)
    session.commit()
    heir, heir_shown = create_token(session, "Made since", NOW)
    session.commit()
    assert heir.id == gone.id

    stamp_token(session, gone_shown, NOW)
    session.commit()
    session.expire_all()
    found = find_token(session, heir_shown, NOW)
    assert found is not None and found.last_used_at is None


def test_a_stamp_is_due_when_it_would_be_written(session: Session) -> None:
    row, shown = create_token(session, "A script that polls", NOW)
    session.commit()
    assert stamp_due(row, NOW)
    stamp_token(session, shown, NOW)
    session.commit()
    session.expire_all()
    stamped = find_token(session, shown, NOW)
    assert stamped is not None
    assert not stamp_due(stamped, NOW + timedelta(seconds=60))
    assert not stamp_due(stamped, NOW - timedelta(hours=1))
    assert stamp_due(stamped, NOW + timedelta(seconds=60, microseconds=1))


def test_looking_up_a_session_or_a_token_writes_nothing(session: Session) -> None:
    """Ruling 133: an expired sign-in is not good, and is still there."""
    good = start_session(session, NOW, 30)
    # Begun after, by a clock that was behind: a new sign-in would have deleted it.
    expired = start_session(session, NOW - timedelta(days=31), 30)
    row, shown = create_token(session, "A script", NOW)
    session.commit()
    kept = [(r.id, r.token_hash, r.expires_at) for r in sign_ins(session)]

    writes = Writes(session)
    later = NOW + timedelta(hours=2)
    assert not session_good(session, expired, later)
    assert session_good(session, good, later)
    assert not session_good(session, "no such session", later)
    assert find_token(session, shown, later) == row
    assert find_token(session, TOKEN, later) is None
    assert tokens(session) == [row]
    assert not password_is(session, PASSWORD)
    session.commit()

    assert writes.statements == []
    assert not session.dirty and not session.new and not session.deleted
    session.expire_all()
    assert [(r.id, r.token_hash, r.expires_at) for r in sign_ins(session)] == kept
    assert len(kept) == 2
    # Looked up, and not stamped by the look.
    assert find_token(session, shown, later) == row and row.last_used_at is None


def test_the_twenty_first_token_is_refused(session: Session) -> None:
    made = [create_token(session, f"Token {n}", NOW)[0] for n in range(1, 21)]
    session.commit()
    assert len(tokens(session)) == 20

    with pytest.raises(AccessError) as refused:
        create_token(session, "Token 21", NOW)
    assert "20" in refused.value.message
    assert tokens(session) == made

    # One deleted makes room for one.
    delete_token(session, made[0].id)
    create_token(session, "Token 21", NOW)
    assert len(tokens(session)) == 20
    with pytest.raises(AccessError):
        create_token(session, "Token 22", NOW)


@pytest.mark.parametrize("name", ["", " ", "\t\n", "x" * 61, " " + "x" * 61 + " "])
def test_a_token_needs_a_name_of_sixty_characters_at_most(session: Session, name: str) -> None:
    with pytest.raises(AccessError) as refused:
        create_token(session, name, NOW)
    assert refused.value.message
    assert tokens(session) == []
    assert session.scalars(select(ApiToken)).all() == []


def test_a_name_of_sixty_characters_is_taken_and_two_tokens_may_share_one(
    session: Session,
) -> None:
    row, _ = create_token(session, "ä" * 60, NOW)
    assert row.name == "ä" * 60
    # The space around a name is not counted, and not kept.
    padded, _ = create_token(session, "  " + "x" * 60 + "  ", NOW)
    assert padded.name == "x" * 60
    same, _ = create_token(session, "ä" * 60, NOW)
    assert same.id != row.id and same.name == row.name


def test_nothing_that_is_no_token_is_good(session: Session) -> None:
    row, shown = create_token(session, "A script", NOW)
    value = start_session(session, NOW, 30)
    session.commit()
    stored = session.scalars(select(ApiToken)).one()

    for wrong in (
        "",
        "stk_",
        value,
        "stk_" + value,
        "x" * 10_000,
        "stk_" + "x" * 10_000,
        shown[4:],
        shown + " ",
        " " + shown,
        shown[:-1],
        shown.upper(),
        "STK_" + shown[4:],
        "Bearer " + shown,
        stored.token_hash,
        "stk_" + stored.token_hash[:43],
        "stk_" + "é" * 43,
    ):
        assert find_token(session, wrong, NOW) is None, wrong[:60]
    # Nor is a token a session.
    assert not session_good(session, shown, NOW)
    assert find_token(session, shown, NOW) == row
