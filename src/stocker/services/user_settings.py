"""The user's own settings: the currency figures are shown in, and whether dividends count in gains.

Each is one row of ``settings`` for the one user there is. A setting that was never
set reads as its default, and reading stores nothing.

Each function takes a session and reads or writes on the calling thread; the caller
commits.
"""

from sqlalchemy.orm import Session

from stocker.db.models import Setting
from stocker.db.session import LOCAL_USER_ID, ensure_local_user
from stocker.domain.minor_units import major_currency_or_none

DISPLAY_CURRENCY_KEY = "display_currency"
COUNT_DIVIDENDS_KEY = "count_dividends_in_gains"
DEFAULT_DISPLAY_CURRENCY = "USD"


def display_currency(session: Session) -> str:
    """The currency holdings and gains are shown in: US dollars until one is set.

    A stored value that is not a currency reads as the default too.
    """
    row = session.get(Setting, (LOCAL_USER_ID, DISPLAY_CURRENCY_KEY))
    if row is None or not isinstance(row.value, str):
        return DEFAULT_DISPLAY_CURRENCY
    return major_currency_or_none(row.value) or DEFAULT_DISPLAY_CURRENCY


def set_display_currency(session: Session, currency: str) -> None:
    """Show holdings and gains in ``currency`` from now on.

    Raises ``ValueError``, having stored nothing, unless it is a currency in its major
    unit, written exactly: GBP, never GBp or gbp.
    """
    if major_currency_or_none(currency) is None:
        raise ValueError(f"{currency!r} is not a currency figures can be shown in")
    _store(session, DISPLAY_CURRENCY_KEY, currency)


def count_dividends_in_gains(session: Session) -> bool:
    """Whether the dividends received are counted in the gains shown. False until it is set."""
    row = session.get(Setting, (LOCAL_USER_ID, COUNT_DIVIDENDS_KEY))
    return row is not None and row.value is True


def set_count_dividends_in_gains(session: Session, on: bool) -> None:
    """Count the dividends received in the gains shown, or stop counting them."""
    _store(session, COUNT_DIVIDENDS_KEY, bool(on))


def _store(session: Session, key: str, value: str | bool) -> None:
    ensure_local_user(session)
    row = session.get(Setting, (LOCAL_USER_ID, key))
    if row is None:
        session.add(Setting(user_id=LOCAL_USER_ID, key=key, value=value))
    else:
        row.value = value
    session.flush()
