from typing import Any

import pytest

from stocker import cli


@pytest.fixture
def uvicorn_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(cli.uvicorn, "run", lambda *args, **kwargs: calls.append((args, kwargs)))
    return calls


def test_serve_runs_one_worker_on_all_interfaces(
    uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]],
) -> None:
    cli.main(["serve"])
    assert uvicorn_calls == [
        (
            ("stocker.main:create_app",),
            {"factory": True, "host": "0.0.0.0", "port": 8080, "workers": 1, "reload": False},
        )
    ]


def test_dev_adds_reload(uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]]) -> None:
    cli.main(["dev"])
    ((_, kwargs),) = uvicorn_calls
    assert kwargs["reload"] is True
    assert kwargs["workers"] == 1


def test_a_command_is_required(uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]]) -> None:
    with pytest.raises(SystemExit):
        cli.main([])
    assert uvicorn_calls == []
