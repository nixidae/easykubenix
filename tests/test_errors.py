"""A library failure (`EknError`) becomes `ekn`'s exit status in one place."""

from __future__ import annotations

import importlib
import inspect
import pkgutil

import pytest

import ekn
from ekn import cli, worktree
from ekn.errors import EknError


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (EknError("the message for the operator"), "the message for the operator"),
        (EknError("already in the log", logged=True), 1),
    ],
)
async def test_the_cli_turns_it_into_an_exit(
    monkeypatch: pytest.MonkeyPatch, error: EknError, expected: str | int
) -> None:
    async def run(_self: object) -> None:
        raise error

    async def prepare(*_args: object, **_kwargs: object) -> None:
        pass

    monkeypatch.setattr(cli.KubeApply, "run", run)
    # "." is this repository: no snapshot of its working copy from a test.
    monkeypatch.setattr(worktree, "prepare", prepare)

    with pytest.raises(SystemExit) as caught:
        await cli._run_profiled(cli.KubeApply(file="."))

    assert caught.value.code == expected
    assert caught.value.__cause__ is error


def test_every_public_error_of_the_library_is_an_ekn_error() -> None:
    """A program that imports ekn catches one type. A private class is control flow, not a failure."""
    stray = []
    for info in pkgutil.iter_modules(ekn.__path__):
        module = importlib.import_module(f"ekn.{info.name}")
        for name, value in vars(module).items():
            if (
                inspect.isclass(value)
                and issubclass(value, BaseException)
                and value.__module__ == module.__name__
                and not name.startswith("_")
                and not issubclass(value, EknError)
            ):
                stray.append(f"{module.__name__}.{name}")
    assert stray == []
