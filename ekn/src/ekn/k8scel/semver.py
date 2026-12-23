"""Kubernetes' semver library, over github.com/blang/semver/v4."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import ClassVar, Final, cast, override

from celpy import celtypes

from ekn.k8scel.values import Opaque, failure, overloads

UINT64: Final = 2**64 - 1

_NUMBER: Final = re.compile(r"0|[1-9][0-9]*")
_IDENTIFIER: Final = re.compile(r"[0-9A-Za-z-]+")

type _Release = tuple[tuple[int, int | str], ...]


@dataclass(frozen=True, slots=True, eq=False)
class Semver(Opaque):
    type_name: ClassVar[str] = "kubernetes.Semver"
    kind: ClassVar[str] = "semver"

    @override
    def __hash__(self) -> int:
        raise TypeError("hash of unhashable type kubernetes.Semver")

    numbers: tuple[int, int, int]
    #: Each part as an ordered pair: a number comes before a word.
    pre: _Release = ()
    build: tuple[str, ...] = ()

    @override
    def canonical(self) -> str:
        text = ".".join(map(str, self.numbers))
        if self.pre:
            text += "-" + ".".join(str(part) for _, part in self.pre)
        return text + ("+" + ".".join(self.build) if self.build else "")

    def order(self) -> tuple[tuple[int, int, int], bool, _Release]:
        """The build metadata has no order. A version with no pre-release is the greater."""
        return self.numbers, not self.pre, self.pre

    @override
    def equals(self, other: Opaque) -> bool:
        return self.order() == cast("Semver", other).order()

    def compare(self, other: Semver) -> int:
        left, right = self.order(), other.order()
        return (left > right) - (left < right)


def _number(text: str) -> int:
    if not _NUMBER.fullmatch(text) or int(text) > UINT64:
        raise ValueError(f"Invalid number {text!r} in version")
    return int(text)


def _pre(text: str) -> tuple[int, int | str]:
    if text.isascii() and text.isdigit():
        return 0, _number(text)
    if not _IDENTIFIER.fullmatch(text):
        raise ValueError(f"Invalid prerelease {text!r}")
    return 1, text


def parse_semver(text: str) -> Semver:
    """`semver.Parse`."""
    parts = text.split(".", 2)
    if len(parts) != 3:
        raise ValueError("No Major.Minor.Patch elements found")
    rest, plus, build = parts[2].partition("+")
    patch, dash, pre = rest.partition("-")
    builds = tuple(build.split(".")) if plus else ()
    for part in builds:
        if not _IDENTIFIER.fullmatch(part):
            raise ValueError(f"Invalid build metadata {part!r}")
    numbers = (_number(parts[0]), _number(parts[1]), _number(patch))
    return Semver(numbers, tuple(map(_pre, pre.split("."))) if dash else (), builds)


def normalize(text: str) -> str:
    """Kubernetes' `normalizeAndParse`, before the parse: no `v`, no leading zeros, three numbers."""
    parts = text.removeprefix("v").split(".", 2)
    for index, part in enumerate(parts):
        if len(part) > 1:
            stripped = part.lstrip("0")
            parts[index] = stripped if stripped[:1] in set("0123456789") - {""} and stripped else "0" + stripped
    if len(parts) < 3:
        if set(parts[-1]) & set("+-"):
            raise ValueError("short version cannot contain PreRelease/Build meta data")
        parts += ["0"] * (3 - len(parts))
    return ".".join(parts)


@overloads((str,), (str, celtypes.BoolType))
def semver(text: str, tolerant: celtypes.BoolType | bool = False) -> object:
    try:
        return parse_semver(normalize(text) if tolerant else text)
    except ValueError as exc:
        return failure(str(exc))


@overloads((str,), (str, celtypes.BoolType))
def is_semver(text: str, tolerant: celtypes.BoolType | bool = False) -> celtypes.BoolType:
    try:
        parse_semver(normalize(text) if tolerant else text)
    except ValueError:
        return celtypes.BoolType(False)
    return celtypes.BoolType(True)


@overloads((Semver,))
def major(value: Semver) -> celtypes.IntType:
    return _part(value, 0)


@overloads((Semver,))
def minor(value: Semver) -> celtypes.IntType:
    return _part(value, 1)


@overloads((Semver,))
def patch(value: Semver) -> celtypes.IntType:
    return _part(value, 2)


def _part(value: Semver, index: int) -> celtypes.IntType:
    # `types.Int(v.Major)`: the conversion wraps.
    return celtypes.IntType((value.numbers[index] + 2**63) % 2**64 - 2**63)
