"""Kubernetes' `resource.Quantity`: k8s.io/apimachinery/pkg/api/resource."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import ClassVar, Final, cast, override

from celpy import celtypes

from ekn.k8scel.values import Opaque, failure, no_overload, overloads

INT64: Final = 2**63 - 1

_DECIMAL: Final = {"n": -9, "u": -6, "m": -3, "": 0, "k": 3, "M": 6, "G": 9, "T": 12, "P": 15, "E": 18}
_BINARY: Final = {"Ki": 10, "Mi": 20, "Gi": 30, "Ti": 40, "Pi": 50, "Ei": 60}
_QUANTITY: Final = re.compile(
    r"(?P<sign>[+-]?)(?P<whole>[0-9]*)(?:\.(?P<fraction>[0-9]*))?(?P<suffix>[eEinumkKMGTP]*[+-]?[0-9]*)"
)
_EXPONENT: Final = re.compile(r"[eE][+-]?[0-9]+")

#: The smallest unit. A value between two of them is rounded away from zero.
_NANO: Final = -9
#: ekn writes out no more zeros than this. A longer number is an error, so `1e2000000000` costs nothing.
_MOST_PLACES: Final = 1_000_000
#: The most digits that Go's int64 path takes.
_FAST_DIGITS: Final = 18


@dataclass(frozen=True, slots=True, eq=False)
class Quantity(Opaque):
    """A quantity. `value * 10**scale`.

    Go keeps an int64 with a scale while the number fits, else a big decimal.
    `asInteger()` and `isInteger()` tell the two apart, so *big* does too.
    """

    type_name: ClassVar[str] = "kubernetes.Quantity"
    kind: ClassVar[str] = "quantity"

    value: int
    scale: int = 0
    big: bool = False
    #: The result of `add` or `sub`. Kubernetes returns a pointer there, and
    #: its `==` refuses a pointer on the right side.
    computed: bool = False

    def number(self) -> Fraction:
        return Fraction(_shift(self.value, self.scale)) if self.scale >= 0 else Fraction(self.value, 10**-self.scale)

    @override
    def canonical(self) -> str:
        """The number in decimal, with no zeros at the end of a fraction."""
        sign, digits = "-" * (self.value < 0), str(abs(self.value))
        if self.scale >= 0:
            return sign + digits + "0" * (self.scale if self.value else 0)
        digits = digits.rjust(1 - self.scale, "0")
        fraction = digits[self.scale :].rstrip("0")
        return f"{sign}{digits[: self.scale]}{f'.{fraction}' if fraction else ''}"

    @override
    def equals(self, other: Opaque) -> bool:
        found = cast("Quantity", other)
        if found.computed:
            raise no_overload("_==_", self, other)
        return self.number() == found.number()

    #: Go has a pointer here, so a map finds only the same object.
    __hash__ = object.__hash__

    def compare(self, other: Quantity) -> int:
        left, right = self.number(), other.number()
        return (left > right) - (left < right)

    def as_int64(self) -> int | None:
        """Go's `AsInt64`: None for a big decimal, and for a negative scale even when the value is whole."""
        if self.big or self.scale < 0:
            return None
        if self.value == 0:
            return 0
        if self.scale > _FAST_DIGITS:
            return None
        found = self.value * 10**self.scale
        return found if abs(found) <= INT64 else None

    def approximate(self) -> float:
        """Go's `AsApproximateFloat64`: two roundings, not the nearest double."""
        base = float(self.value)
        return base * _power_of_ten(self.scale) if self.scale else base

    def plus(self, other: Quantity, sign: int) -> Quantity:
        if not self.big and not other.big and 0 in {self.value, other.value}:
            found = self if other.value == 0 else replace(other, value=sign * other.value)
            return replace(found, computed=True)
        scale = min(self.scale, other.scale)
        left = _shift(self.value, self.scale - scale)
        right = _shift(other.value, other.scale - scale)
        total = left + sign * right
        if not self.big and not other.big and max(abs(left), abs(right), abs(total)) <= INT64:
            return Quantity(total, scale, computed=True)
        return Quantity(total, scale, big=True, computed=True)


def _shift(value: int, places: int) -> int:
    if value and places > _MOST_PLACES:
        raise ValueError("the exponent of the quantity is too large to compute with")
    return value * 10**places if value else 0


def _power_of_ten(exponent: int) -> float:
    """Go's `math.Pow10`, a product of two table entries and not always the nearest double."""
    size = abs(exponent)
    if size > (308 if exponent > 0 else 323):
        return math.inf if exponent > 0 else 0.0
    if exponent < 0:
        return float(f"1e-{size // 32 * 32}") / float(f"1e{size % 32}")
    return float(f"1e{size // 32 * 32}") * float(f"1e{size % 32}")


def _round_up(value: int, scale: int) -> tuple[int, int]:
    """*value* in nanos, rounded away from zero. Go keeps zero as it is."""
    if value == 0:
        return value, scale
    if scale >= _NANO:
        return _shift(value, scale - _NANO), _NANO
    if _NANO - scale > value.bit_length():
        return 1, _NANO
    whole, rest = divmod(value, 10 ** (_NANO - scale))
    return whole + bool(rest), _NANO


def _read_suffix(suffix: str, digits: int, *, fraction: bool) -> tuple[int, int, int]:
    """The power of two, the power of ten, and the digits left on Go's int64 path. Negative is too many."""
    if suffix in _DECIMAL:
        return 0, _DECIMAL[suffix], _FAST_DIGITS - digits
    if suffix in _BINARY:
        binary = _BINARY[suffix]
        return binary, 0, -1 if fraction else 15 - digits - binary * 3 // 10 - 1
    if _EXPONENT.fullmatch(suffix):
        exponent = int(suffix[1:])
        if -(2**63) <= exponent < 2**63:
            # Go's conversion to int32 wraps.
            return 0, (exponent + 2**31) % 2**32 - 2**31, _FAST_DIGITS - digits
    raise ValueError("unable to parse quantity's suffix")


def parse_quantity(text: str) -> Quantity:
    """`resource.ParseQuantity`."""
    if not text:
        raise ValueError("quantities must match the regular expression")
    found = _QUANTITY.fullmatch(text)
    if found is None:
        raise ValueError("quantities must match the regular expression")
    suffix = found["suffix"]
    digits = found["whole"].lstrip("0")
    fraction = found["fraction"] or ""
    # Go returns early, with no suffix read, when only zeros follow the sign.
    whole_is_all = not digits and found["fraction"] is None and not suffix
    whole = digits or "0"
    sign = -1 if found["sign"] == "-" else 1
    if whole_is_all:
        return Quantity(0)

    binary, exponent, room = _read_suffix(suffix, len(whole) + len(fraction), fraction=bool(fraction))
    scale = exponent - len(fraction)
    number = int(whole + fraction)
    if room >= 0 and scale >= _NANO and number <= INT64 and (number << binary) <= INT64:
        return Quantity(sign * (number << binary), scale)

    if not found["whole"] and not fraction:
        raise ValueError("unable to parse numeric part of quantity")
    number, scale = _round_up(number << binary, scale)
    if binary and number > INT64 * 10 ** max(-scale, 0):
        number, scale = INT64, 0
    return Quantity(sign * number, scale, big=True)


@overloads((str,))
def quantity(text: str) -> object:
    try:
        return parse_quantity(text)
    except ValueError as exc:
        return failure(str(exc))


@overloads((str,))
def is_quantity(text: str) -> celtypes.BoolType:
    try:
        parse_quantity(text)
    except ValueError:
        return celtypes.BoolType(False)
    return celtypes.BoolType(True)


@overloads((Quantity,))
def as_integer(value: Quantity) -> object:
    found = value.as_int64()
    return failure("cannot convert value to integer") if found is None else celtypes.IntType(found)


@overloads((Quantity, Quantity), (Quantity, celtypes.IntType))
def add(value: Quantity, other: Quantity | celtypes.IntType) -> Quantity:
    return value.plus(other if isinstance(other, Quantity) else Quantity(int(other)), 1)


@overloads((Quantity, Quantity), (Quantity, celtypes.IntType))
def sub(value: Quantity, other: Quantity | celtypes.IntType) -> Quantity:
    return value.plus(other if isinstance(other, Quantity) else Quantity(int(other)), -1)


@overloads((Quantity,))
def sign(value: Quantity) -> celtypes.IntType:
    return celtypes.IntType((value.value > 0) - (value.value < 0))


@overloads((Quantity,))
def as_approximate_float(value: Quantity) -> celtypes.DoubleType:
    return celtypes.DoubleType(value.approximate())


@overloads((Quantity,))
def is_integer(value: Quantity) -> celtypes.BoolType:
    return celtypes.BoolType(value.as_int64() is not None)
