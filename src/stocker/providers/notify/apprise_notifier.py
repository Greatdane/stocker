"""Notifications through Apprise, which reaches ntfy, email, Telegram and many more.

Apprise is imported only when an address is used: it is slow to load, and
nothing that merely imports this module should pay for it.
"""

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from stocker.domain.errors import DeliveryError
from stocker.i18n import _

if TYPE_CHECKING:
    import apprise

    from stocker.providers.base import Notifier


def _discard(_record: logging.LogRecord) -> bool:
    return False


def _new_apprise() -> "apprise.Apprise":
    """An empty Apprise object, with Apprise's own logging silenced.

    Apprise writes the addresses it is given to its log, errors included, so
    none of its messages may reach Stocker's log.
    """
    apprise_log = logging.getLogger("apprise")
    apprise_log.setLevel(logging.WARNING)
    apprise_log.propagate = False
    # The filter also covers a handler attached to Apprise's logger directly.
    apprise_log.addFilter(_discard)

    import apprise

    return apprise.Apprise()


# Apprise schemes that act on the machine Stocker runs on (desktop pop-ups, the system
# log) instead of sending a message over the network. Stocker delivers to none of them.
LOCAL_SCHEMES = frozenset(
    {"macosx", "windows", "dbus", "gnome", "kde", "qt", "glib", "gio", "syslog"}
)


def _is_local(address: str) -> bool:
    scheme, _separator, _rest = address.partition(":")
    return scheme.strip().lower() in LOCAL_SCHEMES


def valid_apprise_address(address: str) -> bool:
    """Whether ``address`` is a URL Stocker will deliver to through Apprise. Sends nothing."""
    return not _is_local(address) and bool(_new_apprise().add(address))


class AppriseNotifier:
    def __init__(self, name: str, address: str) -> None:
        self.channel = name
        # Kept so that callers can remove it from error text. Never logged.
        self.address: str | None = address

    async def send(
        self,
        title: str,
        body: str,
        *,
        url: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        # Apprise sends words: ``payload`` is for a webhook.
        # None of the errors raised here may carry the address or Apprise's own text.
        target = _new_apprise()
        if self.address is None or _is_local(self.address) or not target.add(self.address):
            raise DeliveryError(_("The address is not one Apprise can deliver to."))
        text = body if url is None else f"{body}\n{url}"
        try:
            delivered = await target.async_notify(title=title, body=text)
        except Exception as exc:
            raise DeliveryError(
                _("Apprise failed with {error}.").format(error=type(exc).__name__)
            ) from None
        if not delivered:
            raise DeliveryError(_("Apprise could not deliver the message."))


if TYPE_CHECKING:
    # Type-checked proof that the notifier fulfils the contract.
    _notifier: Notifier = AppriseNotifier("phone", "ntfy://ntfy.example/topic")
