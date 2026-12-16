"""`cachepush.push_attr`: what `ekn pushcache` does, as a function."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ekn import cachepush

if TYPE_CHECKING:
    import pytest

BUILT = "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-thing"


async def test_push_attr_pushes_the_realised_path(monkeypatch: pytest.MonkeyPatch) -> None:
    realised: list[tuple[object, object, str]] = []
    pushed: list[tuple[list[str], str, dict[str, object]]] = []

    async def realise(file: object, flake: object, attr: str) -> str:
        realised.append((file, flake, attr))
        return BUILT

    async def push(paths: list[str], to: str, **kwargs: object) -> None:
        pushed.append((paths, to, kwargs))

    monkeypatch.setattr(cachepush, "realise_attr", realise)
    monkeypatch.setattr(cachepush, "push_closure_to_store", push)

    path = await cachepush.push_attr("a.b", "ssh-ng://cache", flake=".#x", check_sigs=True)

    assert path == BUILT
    assert realised == [(None, ".#x", "a.b")]
    assert pushed == [([BUILT], "ssh-ng://cache", {"substitute_on_destination": True, "check_sigs": True})]
