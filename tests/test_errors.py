"""A library failure (`EknError`) becomes `ekn`'s exit status in one place."""

from __future__ import annotations

import pytest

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
