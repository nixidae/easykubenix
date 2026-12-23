"""Kubernetes' regex library: Go's `FindString` and `FindAllString`, over the same RE2."""

from __future__ import annotations

from typing import Final

import re2
from celpy import celtypes

from ekn.k8scel.values import failure, overloads

_OPTIONS: Final = re2.Options()
# The error is the rule's result. RE2 would also write it to stderr.
_OPTIONS.log_errors = False


def _find(text: str, pattern: str, limit: int) -> list[str]:
    """Go's `Regexp.allMatches`. An empty match that touches the match before it is dropped."""
    compiled = re2.compile(pattern, _OPTIONS)
    found: list[str] = []
    position, previous = 0, -1
    while len(found) != limit and position <= len(text):
        match = compiled.search(text, position)
        if match is None:
            break
        start, end = match.span()
        if end != position or start != previous:
            found.append(match.group())
        position = end if end != position else position + 1
        previous = end
    return found


@overloads((str, str))
def matches(text: str, pattern: str) -> object:
    try:
        return celtypes.BoolType(re2.compile(pattern, _OPTIONS).search(text) is not None)
    except re2.error as exc:
        return failure(f"error parsing regexp: {exc}")


@overloads((str, str))
def find(text: str, pattern: str) -> object:
    try:
        return celtypes.StringType("".join(_find(text, pattern, 1)))
    except re2.error as exc:
        return failure(f"Illegal regex: {exc}")


@overloads((str, str), (str, str, celtypes.IntType))
def find_all(text: str, pattern: str, limit: int = -1) -> object:
    try:
        return celtypes.ListType([celtypes.StringType(item) for item in _find(text, pattern, int(limit))])
    except re2.error as exc:
        return failure(f"Illegal regex: {exc}")
