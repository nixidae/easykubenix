"""Kubernetes' CEL environment: every function and macro that a rule may call.

It is `k8s.io/apiserver/pkg/cel/environment`'s base environment for Kubernetes
1.34 to 1.37. `tests/test_celoracle.py` holds these tables to Kubernetes' own.
"""

from __future__ import annotations

import operator
from functools import wraps
from typing import TYPE_CHECKING, Any, Final, cast

from celpy import celtypes
from celpy.evaluation import (
    CELEvalError,
    base_functions,
    convert_int,
    operator_add,
    operator_getitem,
    operator_mod,
    operator_sub,
)
from celpy.ext import lists, strings

from ekn.k8scel import gotime, names, network, ordering, quantity, regex, semver, url
from ekn.k8scel.quantity import Quantity
from ekn.k8scel.semver import Semver
from ekn.k8scel.textformat import format_string, to_string
from ekn.k8scel.typed import List, MergedList, Object
from ekn.k8scel.values import cel_type, equal, failure, is_equal, no_overload, overloads, type_name

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from celpy.evaluation import CELFunction

#: The newest Kubernetes 1 whose environment this is.
NEWEST_MINOR: Final = 37

#: The first minor version of Kubernetes 1 that has a name, for those that 1.34 has not.
INTRODUCED: Final[Mapping[str, int]] = {"includes": 37}


def _errors(*values: Any) -> CELEvalError | None:
    return next((value for value in values if isinstance(value, CELEvalError)), None)


def _equal(left: Any, right: Any) -> object:
    error = _errors(left, right)
    if error is not None:
        return error
    return celtypes.BoolType(equal(left, right))


def _not_equal(left: Any, right: Any) -> object:
    """`!=` is "not (`==` is true)", so an error in the comparison makes it true."""
    error = _errors(left, right)
    if error is not None:
        return error
    try:
        return celtypes.BoolType(not cast("celtypes.BoolType", _equal(left, right)))
    except (TypeError, CELEvalError):
        return celtypes.BoolType(True)


def _ordered(test: Callable[[int, int], bool]) -> CELFunction:
    def function(left: Any, right: Any) -> object:
        error = _errors(left, right)
        if error is not None:
            return error
        try:
            return celtypes.BoolType(test(ordering.compare(left, right), 0))
        except ValueError as exc:
            return failure(str(exc))

    return cast("CELFunction", function)


def _in_typed_list(item: Any, container: List) -> celtypes.BoolType:
    """An error in one comparison counts, but only when no item is equal."""
    failed: Exception | None = None
    for found in container:
        try:
            if equal(found, item):
                return celtypes.BoolType(True)
        except (TypeError, CELEvalError) as exc:
            failed = failed or exc
    if failed is not None:
        raise failed
    return celtypes.BoolType(False)


def _in(item: Any, container: Any) -> object:
    error = _errors(item, container)
    if error is not None:
        return error
    if isinstance(container, Object) and not isinstance(item, str):
        raise no_overload("_in_", item, container)
    if isinstance(container, dict):
        if isinstance(item, bytes):
            raise no_overload("_in_", item, container)
        # Go finds no list, map or optional: such a key is a pointer.
        return celtypes.BoolType(not isinstance(item, list | dict | celtypes.OptionalType) and item in container)
    if not isinstance(container, list):
        raise no_overload("_in_", item, container)
    if not isinstance(container, List) or isinstance(container, MergedList):
        return celtypes.BoolType(any(is_equal(item, found) for found in container))
    return _in_typed_list(item, container)


@overloads((list,))
def _distinct(items: list[Any]) -> celtypes.ListType:
    unique: list[Any] = []
    for item in items:
        if not any(is_equal(item, other) for other in unique):
            unique.append(item)
    return celtypes.ListType(unique)


@overloads((list, list))
def _contains_all(items: list[Any], wanted: list[Any]) -> object:
    for item in wanted:
        found = _in(item, items)
        if found != celtypes.BoolType(True):
            return found
    return celtypes.BoolType(True)


@overloads((list, list))
def _intersects(left: list[Any], right: list[Any]) -> celtypes.BoolType:
    def found(item: Any) -> bool:
        try:
            return _in(item, right) == celtypes.BoolType(True)
        except (TypeError, CELEvalError):
            return False

    return celtypes.BoolType(any(map(found, left)))


@overloads((list, list))
def _equivalent(left: list[Any], right: list[Any]) -> object:
    found = _contains_all(left, right)
    return _contains_all(right, left) if found == celtypes.BoolType(True) else found


def _item(container: Any, key: Any) -> object:
    # Also when a map literal has the key.
    if (
        isinstance(container, celtypes.MapType)
        and not isinstance(key, CELEvalError)
        and not celtypes.MapType.valid_key_type(key)
    ):
        return failure(f"invalid qualifier type: {type_name(cel_type(key))}")
    return operator_getitem(container, key)


def _within_range(value: Any) -> Any:
    """Go keeps a duration in an int64 of nanoseconds, and a timestamp between the years 1 and 9999."""
    if isinstance(value, celtypes.DurationType):
        return gotime.duration(value.nanoseconds())
    return value


def _add(left: Any, right: Any) -> object:
    if isinstance(left, List) and isinstance(right, list):
        return left.plus(right)
    if isinstance(left, list) and isinstance(right, List) and not left:
        # cel-go gives the other list itself, with the equality and the sum of its type.
        return right
    return _within_range(operator_add(left, right))


def _sub(left: Any, right: Any) -> object:
    return _within_range(operator_sub(left, right))


def _mod(left: Any, right: Any) -> object:
    if isinstance(left, celtypes.IntType) and left == -(2**63) and right == -1:
        return failure("integer overflow")
    return operator_mod(left, right)


def _negate(value: Any) -> object:
    if isinstance(value, celtypes.IntType | celtypes.DoubleType):
        return operator.neg(value)
    if isinstance(value, celtypes.DurationType):
        return gotime.duration(-value.nanoseconds())
    if isinstance(value, CELEvalError):
        return value
    raise no_overload("-_", value)


def _no_items(member: Any, key: Any) -> object | None:
    """A lookup in a value that has no items finds nothing.

    cel-go calls this an error only with an option that Kubernetes leaves off.
    """
    error = _errors(member, key)
    if error is not None:
        return error
    if isinstance(member, celtypes.OptionalType):
        return _optional_lookup(member.value(), key) if member.has_value() else member
    if not isinstance(member, list | dict):
        return celtypes.OptionalType()
    return None


def _optional_lookup(member: Any, key: Any) -> object:
    found = _no_items(member, key)
    if found is not None:
        return found
    item = celtypes.optional_item(celtypes.ListType(member) if isinstance(member, list) else member, key)
    # A field that does not fit its schema is an error, also for `has()`.
    return (item.has_value() and _errors(item.value())) or item


def _optional_select(member: Any, name: str) -> object:
    if isinstance(member, celtypes.MapType | list | celtypes.OptionalType) or _errors(member) is not None:
        found = _optional_lookup(member, celtypes.StringType(name))
        if isinstance(member, list):
            raise no_overload("_?._", member, name)
        return found
    if isinstance(member, dict):
        return base_functions["_?._"](member, name)
    return celtypes.OptionalType()


@overloads((str,), (celtypes.DurationType,))
def _duration(value: Any) -> object:
    if isinstance(value, celtypes.DurationType):
        return value
    try:
        return gotime.duration(gotime.duration_nanoseconds(value))
    except ValueError as exc:
        return failure(str(exc))


@overloads((str,), (celtypes.IntType,), (celtypes.TimestampType,))
def _timestamp(value: Any) -> object:
    if isinstance(value, celtypes.TimestampType):
        return value
    try:
        return gotime.parse_rfc3339(value) if isinstance(value, str) else gotime.timestamp(int(value))
    except ValueError as exc:
        return failure(str(exc))


def _int(value: Any) -> object:
    if isinstance(value, celtypes.DurationType):
        return celtypes.IntType(value.nanoseconds())
    return convert_int(value)


def _string(value: Any) -> object:
    if isinstance(value, network.IP | network.CIDR):
        return celtypes.StringType(value.canonical())
    return to_string(value)


def _dyn(value: Any) -> object:
    return value


def _type(value: Any) -> object:
    return _errors(value) or cel_type(value)


def _at_end(index: int) -> Callable[[list[Any]], object]:
    """`<list>.first()` and `<list>.last()`: optionals."""

    def function(items: list[Any]) -> object:
        return celtypes.OptionalType(items[index]) if items else celtypes.OptionalType()

    return overloads((list,))(function)


@overloads((Quantity, Quantity), (Semver, Semver))
def _greater(left: Any, right: Any) -> celtypes.BoolType:
    return celtypes.BoolType(left.compare(right) > 0)


@overloads((Quantity, Quantity), (Semver, Semver))
def _less(left: Any, right: Any) -> celtypes.BoolType:
    return celtypes.BoolType(left.compare(right) < 0)


@overloads((Quantity, Quantity), (Semver, Semver))
def _compare(left: Any, right: Any) -> celtypes.IntType:
    return celtypes.IntType(left.compare(right))


OPERATORS: Final[dict[str, Any]] = {
    "_==_": _equal,
    "_!=_": _not_equal,
    "_<_": _ordered(operator.lt),
    "_<=_": _ordered(operator.le),
    "_>_": _ordered(operator.gt),
    "_>=_": _ordered(operator.ge),
    "_in_": _in,
    "_+_": _add,
    "_-_": _sub,
    "_%_": _mod,
    "-_": _negate,
    "_[_]": _item,
    "_?._": _optional_select,
    "_[?_]": _optional_lookup,
}

#: Called as `name(...)`. A name with a dot is one name.
GLOBAL_FUNCTIONS: Final[dict[str, Any]] = {
    "bool": celtypes.BoolType,
    "bytes": celtypes.BytesType,
    "cidr": network.cidr,
    "double": celtypes.DoubleType,
    "duration": _duration,
    "dyn": _dyn,
    "int": _int,
    "ip": network.ip,
    "ip.isCanonical": network.is_canonical,
    "isCIDR": network.is_cidr,
    "isIP": network.is_ip,
    "isQuantity": quantity.is_quantity,
    "isSemver": semver.is_semver,
    "isURL": url.is_url,
    "lists.range": lists.functions["lists.range"],
    "matches": regex.matches,
    "optional.none": base_functions["optional.none"],
    "optional.of": base_functions["optional.of"],
    "optional.ofNonZeroValue": base_functions["optional.ofNonZeroValue"],
    "optional.unwrap": base_functions["optional.unwrap"],
    "quantity": quantity.quantity,
    "semver": semver.semver,
    "sign": quantity.sign,
    "size": base_functions["size"],
    "string": _string,
    "strings.quote": strings.functions["strings.quote"],
    "timestamp": _timestamp,
    "type": _type,
    "uint": celtypes.UintType,
    "url": url.url,
    "format.named": names.named,
    "sets.contains": _contains_all,
    "sets.equivalent": _equivalent,
    "sets.intersects": _intersects,
    **{f"format.{name}": names.constant(name) for name in names.FORMATS},
}

#: Called as `value.name(...)`.
MEMBER_FUNCTIONS: Final[dict[str, Any]] = {
    **{name: function for name, function in strings.functions.items() if "." not in name},
    **{name: function for name, function in lists.functions.items() if "." not in name},
    **{
        name: base_functions[name]
        for name in (
            "hasValue",
            "size",
            "unwrapOpt",
            "value",
        )
    },
    # celpy's also take bytes and lists.
    **{name: overloads((str, str))(base_functions[name]) for name in ("contains", "endsWith", "startsWith")},
    **gotime.ACCESSORS,
    "add": quantity.add,
    "asApproximateFloat": quantity.as_approximate_float,
    "asInteger": quantity.as_integer,
    "distinct": _distinct,
    "matches": regex.matches,
    "compareTo": _compare,
    "containsCIDR": network.contains_cidr,
    "containsIP": network.contains_ip,
    "family": network.family,
    "find": regex.find,
    "first": _at_end(0),
    "findAll": regex.find_all,
    "format": format_string,
    "getEscapedPath": url.get_escaped_path,
    "getHost": url.get_host,
    "getHostname": url.get_hostname,
    "getPort": url.get_port,
    "getQuery": url.get_query,
    "getScheme": url.get_scheme,
    "includes": ordering.includes,
    "indexOf": ordering.index_of,
    "ip": network.ip,
    "isGlobalUnicast": network.is_global_unicast,
    "isGreaterThan": _greater,
    "isInteger": quantity.is_integer,
    "isLessThan": _less,
    "isLinkLocalMulticast": network.is_link_local_multicast,
    "isLinkLocalUnicast": network.is_link_local_unicast,
    "isLoopback": network.is_loopback,
    "isSorted": ordering.is_sorted,
    "isUnspecified": network.is_unspecified,
    "last": _at_end(-1),
    "lastIndexOf": ordering.last_index_of,
    "major": semver.major,
    "masked": network.masked,
    "max": ordering.maximum,
    "min": ordering.minimum,
    "minor": semver.minor,
    "patch": semver.patch,
    "prefixLength": network.prefix_length,
    # celpy's also reverses a string, which Kubernetes' version of the strings library does not have.
    "reverse": overloads((list,))(lists.functions["reverse"]),
    "sub": quantity.sub,
    "sum": ordering.total,
    "validate": names.validate,
}


def _guarded(function: Any) -> Any:
    """*function* with an error as its result. celpy calls some functions where it expects no exception."""
    if isinstance(function, type):
        return function

    @wraps(function)
    def guarded(*arguments: Any) -> object:
        try:
            return function(*arguments)
        except CELEvalError as exc:
            return exc
        except (ValueError, OverflowError) as exc:
            return failure(str(exc))

    return guarded


def _by_name() -> dict[str, Any]:
    """One table for celpy, which looks a function up by its name alone.

    `ip` and `matches` are the same function as a global and as a member.
    """
    return {name: _guarded(function) for name, function in (OPERATORS | GLOBAL_FUNCTIONS | MEMBER_FUNCTIONS).items()}


FUNCTIONS: Final[dict[str, Any]] = _by_name()

#: Members of `authorizer`. They ask the API server's own authorizer, so a rule that calls one is skipped.
AUTHORIZER_FUNCTIONS: Final = frozenset(
    {
        "allowed",
        "check",
        "error",
        "errored",
        "fieldSelector",
        "group",
        "labelSelector",
        "name",
        "namespace",
        "path",
        "reason",
        "resource",
        "serviceAccount",
        "subresource",
    }
)

#: A macro is its name, its number of arguments, and whether it is a member.
MACROS: Final = frozenset(
    {
        ("has", 1, False),
        *((name, 2, True) for name in ("all", "exists", "exists_one", "filter", "map")),
        *((name, 3, True) for name in ("all", "exists", "exists_one", "existsOne", "map")),
        *((name, count, True) for name in ("transformList", "transformMap", "transformMapEntry") for count in (3, 4)),
        *((name, 1, True) for name in ("or", "orValue")),
        *((name, 2, True) for name in ("optMap", "optFlatMap", "sortBy")),
    }
)

#: The types that a rule can name.
TYPES: Final[dict[str, type]] = {
    "bool": celtypes.BoolType,
    "bytes": celtypes.BytesType,
    "double": celtypes.DoubleType,
    "int": celtypes.IntType,
    "list": celtypes.ListType,
    "map": celtypes.MapType,
    "null_type": type(None),
    "optional_type": celtypes.OptionalType,
    "string": celtypes.StringType,
    "type": type,
    "uint": celtypes.UintType,
    "google.protobuf.Duration": celtypes.DurationType,
    "google.protobuf.Timestamp": celtypes.TimestampType,
    # The names of the other types, such as `kubernetes.Quantity`, are not declared.
    **{found.type_name: found for found in (network.IP, network.CIDR)},
}


def declared(name: str, *, member: bool, minor: int) -> bool:
    """Whether Kubernetes 1.*minor* has the function."""
    table = MEMBER_FUNCTIONS if member else GLOBAL_FUNCTIONS
    if name not in table and not (member and name in AUTHORIZER_FUNCTIONS):
        return False
    return minor >= INTRODUCED.get(name, 0)
