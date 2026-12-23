"""The CEL values that Kubernetes adds, and what every module here shares."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING, Any, ClassVar, Final, cast, override

from celpy import celtypes, ext
from celpy.evaluation import CELEvalError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


class OwnEquality:
    """A value whose `__eq__` decides, also when it raises. See :func:`equal`."""

    __slots__ = ()


class Opaque(OwnEquality):
    """A value of a Kubernetes library type.

    Kubernetes has no equality between such a value and one of another type:
    the comparison is an error, not false.
    """

    __slots__ = ()

    #: The type's name in CEL.
    type_name: ClassVar[str]
    #: The oracle's name for it, see `tools/celoracle`.
    kind: ClassVar[str]

    def canonical(self) -> str:
        """The text that the oracle writes for the value."""
        return str(self)

    def equals(self, other: Opaque) -> bool:
        """Equality with a value of the same type."""
        return self.canonical() == other.canonical()

    @override
    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Opaque) or type(self) is not type(other):
            raise no_overload("_==_", self, other)
        return self.equals(other)

    @override
    def __ne__(self, other: object) -> bool:
        return not self == other

    @override
    def __hash__(self) -> int:
        return hash(self.canonical())


def equal(left: Any, right: Any) -> bool:
    """cel-go's `Equal`: the left value decides. An error is raised.

    Not Python's `==`, which asks the right value too.
    """
    if isinstance(left, CELEvalError):
        raise left
    if left is None or right is None:
        return left is right
    if isinstance(left, OwnEquality):
        if isinstance(right, CELEvalError):
            raise right
        return bool(type(left).__eq__(left, right))
    if isinstance(left, celtypes.OptionalType):
        if not isinstance(right, celtypes.OptionalType) or left.has_value() != right.has_value():
            return False
        return not left.has_value() or equal(left.value(), right.value())
    if isinstance(left, list):
        return isinstance(right, list) and len(left) == len(right) and not any(map(_differ, left, right))
    if isinstance(left, dict):
        return (
            isinstance(right, dict)
            and len(left) == len(right)
            and all(key in right and not _differ(left[key], right[key]) for key in left)
        )
    if isinstance(right, OwnEquality | CELEvalError | celtypes.OptionalType | list | dict):
        return False
    return bool(left == right)


def is_equal(left: Any, right: Any) -> bool:
    """Whether `left == right` is true. An error is not."""
    try:
        return equal(left, right)
    except (TypeError, CELEvalError):
        return False


def _differ(left: Any, right: Any) -> bool:
    """Whether `left == right` is false. An error is not, so cel-go calls two literals with such items equal."""
    try:
        return not equal(left, right)
    except (TypeError, CELEvalError):
        return False


_TYPE_NAMES: Final = {
    celtypes.BoolType: "bool",
    celtypes.BytesType: "bytes",
    celtypes.DoubleType: "double",
    celtypes.DurationType: "google.protobuf.Duration",
    celtypes.IntType: "int",
    celtypes.ListType: "list",
    celtypes.MapType: "map",
    celtypes.OptionalType: "optional_type",
    celtypes.StringType: "string",
    celtypes.TimestampType: "google.protobuf.Timestamp",
    celtypes.UintType: "uint",
    type(None): "null_type",
    type: "type",
}


def cel_type(value: object) -> type:
    """`type(value)`: the Python type that stands for the CEL type of *value*."""
    if isinstance(value, type):
        return type
    if isinstance(value, bool):
        return celtypes.BoolType
    if isinstance(value, Opaque):
        return type(value)
    # A typed list or map is a list or a dict, see `ekn.k8scel.typed`.
    for found, native in (
        (celtypes.StringType, str),
        (celtypes.ListType, list),
        (celtypes.MapType, dict),
        (celtypes.DoubleType, float),
        (celtypes.BytesType, bytes),
    ):
        if isinstance(value, native):
            return found
    return next((found for found in _TYPE_NAMES if isinstance(value, found)), type(value))


def type_name(found: type) -> str:
    """The CEL name of a type that `cel_type` returned."""
    if issubclass(found, Opaque):
        return found.type_name
    return _TYPE_NAMES.get(found, found.__name__)


def no_overload(name: str, *arguments: object) -> TypeError:
    types = ", ".join(type_name(cel_type(argument)) for argument in arguments)
    return TypeError(f"no such overload: {name}({types})")


def overloads[F: Callable[..., object]](*signatures: Sequence[type]) -> Callable[[F], F]:
    """`celpy.ext.overloads`, for a function that takes or gives a value celpy has no type for."""
    return cast("Callable[[F], F]", ext.overloads(*signatures))


def failure(message: str) -> CELEvalError:
    return CELEvalError(message, ValueError, (message,))


def nanoseconds(value: celtypes.DurationType) -> int:
    return value.nanoseconds()


#: The range of a CEL duration: an int64 of nanoseconds.
MAX_DURATION: Final = 2**63 - 1
MIN_DURATION: Final = -(2**63)

#: The range of a CEL timestamp, 0001-01-01T00:00:00Z to 9999-12-31T23:59:59Z, in Unix seconds.
MIN_TIMESTAMP: Final = -62135596800
MAX_TIMESTAMP: Final = 253402300799


def utc_nanoseconds(value: celtypes.TimestampType) -> str:
    """The moment in UTC, with nine digits after the point."""
    moment = datetime.datetime.fromisoformat(value.isoformat()).astimezone(datetime.UTC)
    # Not `%Y`, which does not pad a year before 1000.
    return f"{moment.year:04}{moment:-%m-%dT%H:%M:%S}.{moment.microsecond * 1000 + value.nanosecond:09}Z"
