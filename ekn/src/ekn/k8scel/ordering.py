"""CEL's order of two values, and Kubernetes' list functions that use it."""

from __future__ import annotations

import math
from itertools import pairwise
from typing import TYPE_CHECKING, Any, Final

from celpy import celtypes
from celpy.evaluation import CELEvalError
from celpy.ext.strings import index_of as string_index_of, last_index_of as string_last_index_of

from ekn.k8scel.gotime import duration
from ekn.k8scel.values import cel_type, failure, is_equal, no_overload, overloads

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

_NUMBERS: Final = frozenset({celtypes.IntType, celtypes.UintType, celtypes.DoubleType})
_ORDERED: Final = _NUMBERS | {
    celtypes.BoolType,
    celtypes.BytesType,
    celtypes.DurationType,
    celtypes.StringType,
    celtypes.TimestampType,
}


def compare(left: Any, right: Any) -> int:
    """-1, 0 or 1. A `TypeError` for two types with no common order, a `ValueError` for NaN."""
    types = {cel_type(left), cel_type(right)}
    if not types <= _ORDERED or (len(types) > 1 and not types <= _NUMBERS):
        raise no_overload("compare", left, right)
    if any(isinstance(value, float) and math.isnan(value) for value in (left, right)):
        raise ValueError("NaN values cannot be ordered")
    return 1 if left > right else -1 if left < right else 0


def _comparable(items: list[Any]) -> CELEvalError | None:
    """The first item that is an error, or that has no order."""
    for item in items:
        if isinstance(item, CELEvalError):
            return item
        if cel_type(item) not in _ORDERED:
            raise no_overload("compare", item)
    return None


def _order(left: Any, right: Any) -> int | None:
    try:
        return compare(left, right)
    except (TypeError, ValueError):
        return None


@overloads((list,))
def is_sorted(items: list[Any]) -> object:
    error = _comparable(items)
    if error is not None:
        return error
    return celtypes.BoolType(all(_order(a, b) != 1 for a, b in pairwise(items)))


def _choose(items: list[Any], name: str, replace: int) -> object:
    error = _comparable(items)
    if error is not None:
        return error
    if not items:
        return failure(f"{name} called on empty list")
    chosen = items[0]
    for item in items[1:]:
        if _order(chosen, item) == replace:
            chosen = item
    return chosen


@overloads((list,))
def minimum(items: list[Any]) -> object:
    return _choose(items, "min", 1)


@overloads((list,))
def maximum(items: list[Any]) -> object:
    return _choose(items, "max", -1)


@overloads((list,))
def total(items: list[Any]) -> object:
    """`<list>.sum()`.

    The type checker picks the zero of the list's type. An empty list has no
    type here, so its sum is the int 0.
    """
    for item in items:
        if isinstance(item, CELEvalError):
            return item
    if not items:
        return celtypes.IntType(0)
    kinds = {cel_type(item) for item in items}
    if len(kinds) > 1 or not kinds <= _NUMBERS | {celtypes.DurationType}:
        raise no_overload("sum", *items[:2])
    if kinds == {celtypes.DurationType}:
        return duration(sum(item.nanoseconds() for item in items))
    result = items[0]
    for item in items[1:]:
        result += item
    return kinds.pop()(result)


def _index(items: Sequence[Any], indices: Sequence[int], item: Any) -> celtypes.IntType:
    return celtypes.IntType(next((index for index in indices if is_equal(items[index], item)), -1))


def _string_search(function: Callable[..., object], *arguments: Any) -> object:
    """An offset at or after the end finds nothing, in the version of cel-go that Kubernetes has."""
    text, fragment, *offset = arguments
    if offset and isinstance(offset[0], celtypes.IntType) and offset[0] >= len(text) and isinstance(fragment, str):
        return celtypes.IntType(-1 if fragment else len(text))
    return function(*arguments)


def index_of(target: Any, *arguments: Any) -> object:
    if isinstance(target, str) and arguments:
        return _string_search(string_index_of, target, *arguments)
    return _list_index_of(target, *arguments)


def last_index_of(target: Any, *arguments: Any) -> object:
    if isinstance(target, str) and arguments:
        return _string_search(string_last_index_of, target, *arguments)
    return _list_last_index_of(target, *arguments)


@overloads((list, object))
def _list_index_of(items: list[Any], item: Any) -> celtypes.IntType:
    return _index(items, range(len(items)), item)


@overloads((list, object))
def _list_last_index_of(items: list[Any], item: Any) -> celtypes.IntType:
    return _index(items, range(len(items) - 1, -1, -1), item)


@overloads((object, object))
def includes(target: Any, item: Any) -> celtypes.BoolType:
    """Whether a list holds the item. A target that is no list is compared itself."""
    if isinstance(target, list):
        return celtypes.BoolType(any(is_equal(found, item) for found in target))
    return celtypes.BoolType(is_equal(target, item))
