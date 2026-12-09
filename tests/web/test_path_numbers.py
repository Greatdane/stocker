"""A number in an address is written in plain digits, on every route: in its path, and
after its question mark.

What `int()` reads besides is no number of anything: `1_0` is not row 10.
"""

import re
from collections.abc import Callable
from datetime import date
from types import UnionType
from typing import Annotated, Any, Union, get_args, get_origin, get_type_hints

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


# --- the numbers after the question mark -------------------------------------------

# As NOT_PLAIN, written as a query holds each: there a plus is a space, and %2B a plus.
NOT_PLAIN_ASKED = (*NOT_PLAIN, "%2B1", "1e1", "1.0", "0x1", "")


class Asked:
    """One number a route reads from after the question mark: the route's method, its
    path with something readable for each part, and what else it cannot do without."""

    def __init__(self, method: str, path: str, endpoint: Callable[..., Any], field: Any) -> None:
        self.method = method
        self.path = path
        self.name: str = field.alias
        hints = get_type_hints(endpoint)
        self.address = path
        for part in re.findall(r"\{(\w+)\}", path):
            self.address = self.address.replace("{" + part + "}", OTHERS.get(hints[part], "1"))
        self.needed: dict[str, str] = {}

    def url(self, written: str) -> str:
        rest = "".join(f"&{name}={value}" for name, value in self.needed.items())
        return f"{self.address}?{self.name}={written}{rest}"


def _is_a_number(annotation: object) -> bool:
    """Whether a parameter is read as ``int``, or as ``int | None``, with or without
    more said of it in an ``Annotated``."""
    if get_origin(annotation) is Annotated:
        return _is_a_number(get_args(annotation)[0])
    if annotation is int:
        return True
    parts = [part for part in get_args(annotation) if part is not type(None)]
    return (
        get_origin(annotation) in (Union, UnionType)
        and bool(parts)
        and all(_is_a_number(part) for part in parts)
    )


def asked(app: FastAPI) -> list[Asked]:
    """Each number a route reads from its query, however the route was added."""
    opened = getattr(fastapi.routing, "iter_route_contexts", None)
    routes = app.routes if opened is None else opened(app.routes)
    found = []
    for route in routes:
        dependant = getattr(route, "dependant", None)
        if dependant is None:
            continue
        for method in sorted(set(route.methods or ()) - {"HEAD"}):
            for field in dependant.query_params:
                if not _is_a_number(field.field_info.annotation):
                    continue
                one = Asked(method, route.path, route.endpoint, field)
                # What the route cannot be asked without, so that a 422 is this number's.
                one.needed = {
                    other.alias: "1" if _is_a_number(other.field_info.annotation) else "2024-06-03"
                    for other in dependant.query_params
                    if other is not field and other.field_info.is_required()
                }
                found.append(one)
    return found


async def test_no_route_reads_a_number_in_its_query_that_is_not_in_plain_digits(
    app: FastAPI, client: AsyncClient
) -> None:
    numbers = asked(app)
    # Those there were when this was written, to show that the walk finds them. A later
    # one is found the same way and needs no line here.
    assert {
        ("GET", "/holdings", "portfolio"),
        ("GET", "/holdings/trades.csv", "portfolio"),
        ("GET", "/holdings/{portfolio_id}/{instrument_id}/trades", "shown"),
        ("GET", "/stocks/{instrument_id}", "compare"),
        ("GET", "/stocks/{instrument_id}", "portfolio"),
        ("GET", "/stocks/{instrument_id}/position", "portfolio"),
        ("GET", "/stocks/{instrument_id}/key-figures", "try"),
        ("GET", "/stocks/{instrument_id}/chart.json", "compare"),
        ("GET", "/stocks/{instrument_id}/chart.json", "portfolio"),
        ("GET", "/trades/close", "instrument"),
        ("GET", "/trades/new", "instrument"),
        ("GET", "/trades/new", "portfolio"),
    } <= {(one.method, one.path, one.name) for one in numbers}
    for one in numbers:
        # In plain digits it is read: whatever the answer, the number was not refused.
        for written in ("1", "007"):
            answer = await client.request(one.method, one.url(written))
            assert answer.status_code != 422, (one.method, one.path, one.name, written)
        for written in NOT_PLAIN_ASKED:
            answer = await client.request(one.method, one.url(written))
            assert answer.status_code == 422, (one.method, one.path, one.name, written)
