"""A number in the path of an address is written in plain digits, on every route.

What `int()` reads besides is no number of anything: `1_0` is not row 10.
"""

import re
from collections.abc import Callable
from datetime import date
from typing import Any, get_type_hints

import fastapi.routing
import pytest
from fastapi import FastAPI
from httpx import AsyncClient

# Each would be read as a number, were the text only handed to `int()`.
NOT_PLAIN = ("1_0", "+1", "%201", "1%20", "-0", "%EF%BC%91%EF%BC%92", "9" * 19)
OTHERS: dict[Any, str] = {date: "2024-06-03", str: "x"}


class Numbered:
    """One route with a number in its path: its method, its path as it is written,
    and what each part of the path is read as."""

    def __init__(self, method: str, path: str, endpoint: Callable[..., Any]) -> None:
        self.method = method
        self.path = path
        hints = get_type_hints(endpoint)
        self.read_as = {name: hints[name] for name in re.findall(r"\{(\w+)\}", path)}
        self.numbers = [name for name, hint in self.read_as.items() if hint is int]

    def address(self, name: str, written: str) -> str:
        """The path with ``written`` for ``name`` and something readable for the rest."""
        path = self.path
        for part, hint in self.read_as.items():
            value = written if part == name else OTHERS.get(hint, "1")
            path = path.replace("{" + part + "}", value)
        return path


def numbered(app: FastAPI) -> list[Numbered]:
    """Each route with a number in its path, however the route was added.

    A router added with ``include_router`` is one entry of ``app.routes`` in the FastAPI
    this runs on: ``iter_route_contexts`` opens it. An older FastAPI lists every route
    in ``app.routes`` itself.
    """
    opened = getattr(fastapi.routing, "iter_route_contexts", None)
    routes = app.routes if opened is None else opened(app.routes)
    found = []
    for route in routes:
        endpoint = getattr(route, "endpoint", None)
        if not route.path or endpoint is None or "{" not in route.path:
            continue
        for method in sorted(set(route.methods or ()) - {"HEAD"}):
            one = Numbered(method, route.path, endpoint)
            if one.numbers:
                found.append(one)
    return found


async def test_no_route_reads_a_number_in_its_path_that_is_not_in_plain_digits(
    app: FastAPI, client: AsyncClient
) -> None:
    routes = numbered(app)
    # The four the review named are among them, and every other there is.
    assert {
        ("DELETE", "/dashboard/pins/{instrument_id}"),
        ("POST", "/dashboard/pins/{instrument_id}/move"),
        ("POST", "/dividends/{entry_id}/ignore"),
        ("POST", "/dividends/{entry_id}/restore"),
    } <= {(route.method, route.path) for route in routes}
    assert len(routes) >= 25
    for route in routes:
        for name in route.numbers:
            for written in NOT_PLAIN:
                answer = await client.request(route.method, route.address(name, written))
                assert answer.status_code == 422, (route.method, route.path, name, written)


@pytest.mark.parametrize("written", ["1", "007", "9" * 18])
async def test_a_number_in_plain_digits_is_read_as_before(
    client: AsyncClient, written: str
) -> None:
    # Read, and then no such pin: not refused as a number.
    answer = await client.delete(f"/dashboard/pins/{written}", headers={"HX-Request": "true"})
    assert answer.status_code == 404
