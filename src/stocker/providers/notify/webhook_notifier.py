"""Notifications to a webhook: one JSON document, posted to one web address.

The address is a secret: the token that lets a caller in is often part of its path.
So nothing raised here names it, or repeats what the webhook answered or what httpx
said, and httpx's own log of each request is switched off.
"""

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from stocker.domain.errors import DeliveryError
from stocker.i18n import _
from stocker.providers.http import keep_addresses_out_of_the_log

if TYPE_CHECKING:
    from stocker.providers.base import Notifier


def valid_webhook_address(address: str) -> bool:
    """Whether ``address`` is a web address a webhook can be at. Sends nothing.

    It is one that starts ``http://`` or ``https://``, names a host, and carries no
    user name or password before it.
    """
    if not address.isascii() or not address.isprintable() or " " in address:
        return False
    try:
        parts = urlsplit(address)
        # Reading the port is what refuses one that is not a number.
        _port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme in ("http", "https")
        and bool(parts.hostname)
        and parts.username is None
        and parts.password is None
    )


class WebhookNotifier:
    def __init__(self, name: str, address: str, http: httpx.AsyncClient) -> None:
        self.channel = name
        # Kept so that callers can remove it from error text. Never logged.
        self.address: str | None = address
        self._http = http
        keep_addresses_out_of_the_log()

    async def send(
        self,
        title: str,
        body: str,
        *,
        url: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        """Post ``payload``, or the words as a message when there is none.

        Any answer from 200 to 299 is a delivery. A redirect is not followed: it is a
        failure, as every other answer is.
        """
        # None of the errors raised here may carry the address or anything httpx says.
        if self.address is None or not valid_webhook_address(self.address):
            raise DeliveryError(_("The address is not one a webhook can be sent to."))
        document: Mapping[str, Any]
        if payload is None:
            document = {"event": "message", "title": title, "body": body, "link": url}
        else:
            document = payload
        try:
            response = await self._http.post(self.address, json=document, follow_redirects=False)
        except Exception as exc:
            raise DeliveryError(
                _("The webhook could not be reached ({error}).").format(error=type(exc).__name__)
            ) from None
        if not response.is_success:
            raise DeliveryError(
                _("The webhook answered {status}.").format(status=response.status_code)
            )


if TYPE_CHECKING:
    # Type-checked proof that the notifier fulfils the contract.
    _notifier: Notifier = WebhookNotifier("house", "https://example.test/hook", httpx.AsyncClient())
