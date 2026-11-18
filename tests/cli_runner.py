"""Runs ``stocker`` commands for the tests of the command line."""

import io
import sys
from collections.abc import Callable, Sequence

import httpx
import pytest
from sqlalchemy.orm import Session, sessionmaker

from stocker import cli
from stocker.clock import Clock
from stocker.config import Settings
from stocker.datalayer import DataLayer, build_data_layer


class CliRunner:
    """Runs ``stocker`` commands against a temporary data directory, with no network.

    The provider is the fake one unless a test sets ``STOCKER_PROVIDER``. Every data
    layer a command builds gets an HTTP client that answers from here, and is handed
    to each of ``on_build`` before the command uses it.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        self._monkeypatch = monkeypatch
        self._capsys = capsys
        # Every request a provider sent, and what each is answered with.
        self.requests: list[httpx.Request] = []
        self.respond: Callable[[httpx.Request], httpx.Response] = lambda _request: httpx.Response(
            200, json=[]
        )
        self.on_build: list[Callable[[DataLayer], None]] = []

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.respond(request)

    def build(
        self, settings: Settings, clock: Clock, session_factory: sessionmaker[Session]
    ) -> DataLayer:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))
        data = build_data_layer(settings, clock, session_factory, http=http)
        for prepare in self.on_build:
            prepare(data)
        return data

    def __call__(self, argv: Sequence[str], stdin: str = "") -> tuple[int, str, str]:
        """Run one command. Returns its exit code and what it wrote to stdout and stderr."""
        self._monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
        try:
            cli.main(argv)
            code = 0
        except SystemExit as exit_:
            assert exit_.code is None or isinstance(exit_.code, int)
            code = exit_.code or 0
        out, err = self._capsys.readouterr()
        return code, out, err
