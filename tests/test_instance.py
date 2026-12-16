"""`Instance.of`: the instance `--file`, `--flake` and `--attr` name."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from ekn.eval import Instance

if TYPE_CHECKING:
    import pathlib


def test_a_file_with_an_attr() -> None:
    assert Instance.of(file="x.nix", attr="a.b") == Instance("x.nix", None, None, "a.b")


def test_a_flake_with_a_customer() -> None:
    assert Instance.of(flake="github:o/r#web") == Instance(None, "github:o/r", "web", None)


def test_a_flake_without_a_customer() -> None:
    assert Instance.of(flake="github:o/r", attr="x") == Instance(None, "github:o/r", None, "x")


@pytest.mark.parametrize("flake", [".", ".#", "", "#web"])
def test_dot_or_empty_is_the_current_directory(
    flake: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    instance = Instance.of(flake=flake)
    assert instance.flake_uri == str(tmp_path)
    assert instance.customer == ("web" if flake == "#web" else None)
