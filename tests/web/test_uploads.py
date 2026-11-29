"""A file sent to stocker is refused by its size before it is read (decision 15, ruling 130)."""

from collections.abc import AsyncIterator, MutableMapping
from typing import Any

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from stocker.web import uploads
from stocker.web.uploads import MAX_CSV_BYTES, MAX_JSON_BYTES, read_upload

Message = MutableMapping[str, Any]

BOUNDARY = "made-up-boundary"
# Small, so that the tests of what is not about H8's two sizes send little.
SMALL = 1000


def _app() -> FastAPI:
    """An application with nothing but routes that take a file, each with its own limit."""
    app = FastAPI()

    def route(path: str, limit: int) -> None:
        @app.post(path)
        async def take(request: Request) -> dict[str, object]:
            taken, form = await read_upload(request, field="file", limit=limit)
            return {"bytes": len(taken), "first": taken[:4].decode(), "kind": form.get("kind")}

    route("/csv", MAX_CSV_BYTES)
    route("/json", MAX_JSON_BYTES)
    route("/small", SMALL)
    return app


@pytest.fixture
async def sender() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://localhost") as c:
        yield c


def _multipart(content: bytes, *, field: str = "file", more: bytes = b"") -> bytes:
    return (
        (
            f"--{BOUNDARY}\r\n"
            f'Content-Disposition: form-data; name="{field}"; filename="made-up.csv"\r\n'
            "Content-Type: text/csv\r\n\r\n"
        ).encode()
        + content
        + b"\r\n"
        + more
        + f"--{BOUNDARY}--\r\n".encode()
    )


def _scope(path: str, headers: dict[str, str]) -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(name.lower().encode(), value.encode()) for name, value in headers.items()],
        "client": ("127.0.0.1", 50000),
        "server": ("localhost", 80),
    }


async def _status_without_reading(path: str, headers: dict[str, str]) -> int:
    """What a request is answered with by an application that may not read its body."""
    sent: list[Message] = []

    async def receive() -> Message:
        raise AssertionError("the body was read")

    async def send(message: Message) -> None:
        sent.append(message)

    await _app()(_scope(path, headers), receive, send)
    start = next(message for message in sent if message["type"] == "http.response.start")
    status: int = start["status"]
    return status


def test_the_two_limits_are_h8s() -> None:
    assert MAX_CSV_BYTES == 2 * 1024 * 1024 == 2_097_152
    assert MAX_JSON_BYTES == 20 * 1024 * 1024 == 20_971_520


@pytest.mark.parametrize(("path", "limit"), [("/csv", MAX_CSV_BYTES), ("/json", MAX_JSON_BYTES)])
async def test_a_file_of_the_limit_is_read_and_one_byte_more_is_413(
    sender: AsyncClient, path: str, limit: int
) -> None:
    r = await sender.post(path, files={"file": ("made-up.csv", b"a" * limit)})
    assert r.status_code == 200
    assert r.json()["bytes"] == limit
    r = await sender.post(path, files={"file": ("made-up.csv", b"a" * (limit + 1))})
    assert r.status_code == 413


async def test_the_other_fields_of_the_form_come_with_the_file(sender: AsyncClient) -> None:
    r = await sender.post(
        "/small", files={"file": ("made-up.csv", b"date,side")}, data={"kind": "trades"}
    )
    assert r.status_code == 200
    assert r.json() == {"bytes": 9, "first": "date", "kind": "trades"}


async def test_an_upload_with_no_length_is_411(sender: AsyncClient) -> None:
    async def in_pieces() -> AsyncIterator[bytes]:
        yield _multipart(b"date,side")

    r = await sender.post(
        "/small",
        content=in_pieces(),
        headers={"Content-Type": f"multipart/form-data; boundary={BOUNDARY}"},
    )
    assert "content-length" not in r.request.headers
    assert r.status_code == 411


@pytest.mark.parametrize("length", ["", "many", "-1", "1.5", "0x10", "١٢"])
async def test_a_length_that_is_no_number_is_no_length(length: str) -> None:
    assert await _status_without_reading("/small", {"Content-Length": length}) == 411


async def test_a_declared_length_over_the_limit_is_refused_before_the_body_is_read() -> None:
    kind = f"multipart/form-data; boundary={BOUNDARY}"
    # The form around a file may take 65,536 bytes more than the file, and no more.
    over = str(SMALL + uploads.FORM_ROOM + 1)
    assert (
        await _status_without_reading("/small", {"Content-Length": over, "Content-Type": kind})
        == 413
    )
    huge = str(2 * 1024 * 1024 * 1024)
    assert (
        await _status_without_reading("/json", {"Content-Length": huge, "Content-Type": kind})
        == 413
    )
    # With no length it is refused unread too.
    assert await _status_without_reading("/json", {"Content-Type": kind}) == 411


async def test_a_body_sent_in_pieces_beside_a_length_is_refused_unread() -> None:
    # A server takes the pieces and not the length when a request has both, so the
    # length would say nothing of how much is coming.
    headers = {
        "Content-Length": "10",
        "Transfer-Encoding": "chunked",
        "Content-Type": f"multipart/form-data; boundary={BOUNDARY}",
    }
    assert await _status_without_reading("/small", headers) == 411


async def test_a_body_longer_than_its_declared_length_is_cut_off() -> None:
    """A length that lies: the body is counted as it comes, and no more than the most a
    request may hold is ever taken in."""
    body = _multipart(b"a" * (SMALL + uploads.FORM_ROOM + 5000))
    pieces = [body[at : at + 4096] for at in range(0, len(body), 4096)]
    taken = 0
    sent: list[Message] = []

    async def receive() -> Message:
        nonlocal taken
        piece = pieces.pop(0)
        taken += len(piece)
        return {"type": "http.request", "body": piece, "more_body": bool(pieces)}

    async def send(message: Message) -> None:
        sent.append(message)

    headers = {
        "Content-Length": str(SMALL),
        "Content-Type": f"multipart/form-data; boundary={BOUNDARY}",
    }
    await _app()(_scope("/small", headers), receive, send)
    start = next(message for message in sent if message["type"] == "http.response.start")
    assert start["status"] == 413
    # It stopped at the piece that went over, with most of the body still unsent.
    assert taken <= SMALL + uploads.FORM_ROOM + 4096
    assert pieces


async def test_a_file_over_the_limit_inside_a_request_within_it_is_413(
    sender: AsyncClient,
) -> None:
    # The request may be up to 65,536 bytes longer than the file may be: the file is
    # still measured by itself.
    r = await sender.post("/small", files={"file": ("made-up.csv", b"a" * (SMALL + 1))})
    assert r.status_code == 413
    r = await sender.post("/small", files={"file": ("made-up.csv", b"a" * SMALL)})
    assert r.status_code == 200


async def test_no_file_is_no_bytes(sender: AsyncClient) -> None:
    """Nothing chosen, the field typed as text, or sent as a plain form: the route gets
    no bytes and says its own sentence."""
    r = await sender.post("/small", files={"other": ("made-up.csv", b"date,side")})
    assert (r.status_code, r.json()["bytes"]) == (200, 0)
    r = await sender.post("/small", data={"file": "typed, not chosen", "kind": "trades"})
    assert (r.status_code, r.json()["bytes"], r.json()["kind"]) == (200, 0, "trades")
    r = await sender.post("/small", files={"file": ("", b"")})
    assert (r.status_code, r.json()["bytes"]) == (200, 0)


async def test_two_files_or_a_crowd_of_fields_are_refused(sender: AsyncClient) -> None:
    second = (
        f"--{BOUNDARY}\r\n"
        'Content-Disposition: form-data; name="again"; filename="second.csv"\r\n\r\n'
        "date,side\r\n"
    ).encode()
    kind = {"Content-Type": f"multipart/form-data; boundary={BOUNDARY}"}
    r = await sender.post("/small", content=_multipart(b"date,side", more=second), headers=kind)
    assert r.status_code == 400
    r = await sender.post(
        "/small",
        files={"file": ("made-up.csv", b"date,side")},
        data={f"field{number}": "x" for number in range(uploads.MAX_FIELDS + 1)},
    )
    assert r.status_code == 400


async def test_a_refusal_sends_nothing_of_the_file_back(sender: AsyncClient) -> None:
    r = await sender.post("/small", files={"file": ("made-up.csv", b"MADEUPCONTENT" * 100)})
    assert r.status_code == 413
    assert "MADEUPCONTENT" not in r.text
    assert "made-up.csv" not in r.text
