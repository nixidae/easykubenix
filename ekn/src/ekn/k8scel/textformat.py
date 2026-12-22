"""`<string>.format(<list>)` as Kubernetes has it.

Kubernetes stays on version 2 of cel-go's strings library, whose `format`
prints with golang.org/x/text and the `en_US` locale. The conformance suite,
and celpy with it, has the later format.
"""

from __future__ import annotations

import math
import unicodedata
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final

from celpy import celtypes
from celpy.evaluation import convert_string
from celpy.ext.strings import binary_clause, expand_template, hex_clause, octal_clause

from ekn.k8scel.values import cel_type, nanoseconds, overloads, type_name

if TYPE_CHECKING:
    from collections.abc import Callable

_SHORT: Final = {
    "\a": r"\a",
    "\b": r"\b",
    "\f": r"\f",
    "\n": r"\n",
    "\r": r"\r",
    "\t": r"\t",
    "\v": r"\v",
    '"': r"\"",
    "\\": r"\\",
}
_SUPERSCRIPT: Final = str.maketrans("0123456789-", "⁰¹²³⁴⁵⁶⁷⁸⁹⁻")
_ASCII: Final = 0x80
_BMP: Final = 0x10000


def _quote_character(character: str) -> str:
    if character in _SHORT:
        return _SHORT[character]
    # `strconv.IsPrint`: letters, marks, numbers, punctuation, symbols, and the ASCII space.
    if character == " " or unicodedata.category(character)[0] in "LMNPS":
        return character
    code = ord(character)
    if code < _ASCII:
        return f"\\x{code:02x}"
    return f"\\u{code:04x}" if code < _BMP else f"\\U{code:08x}"


def go_quote(data: bytes) -> str:
    """`strconv.Quote`. A byte that is not UTF-8 is `\\xff`."""
    text = data.decode(errors="surrogateescape")
    return (
        '"'
        + "".join(f"\\x{ord(c) - 0xDC00:02x}" if "\udc80" <= c <= "\udcff" else _quote_character(c) for c in text)
        + '"'
    )


def to_string(value: Any) -> Any:
    """`string(value)`. Go writes a duration through a float, so the nanoseconds of a long one can be off."""
    if not isinstance(value, celtypes.DurationType):
        return convert_string(value)
    size = nanoseconds(value)
    seconds, rest = divmod(abs(size), 10**9)
    text = f"{Decimal(repr(seconds + rest / 1e9)):f}".removesuffix(".0")
    return celtypes.StringType(f"{'-' * (size < 0)}{text}s")


def _refuse(clause: str, value: object) -> ValueError:
    return ValueError(f"error during formatting: {clause}, was given {type_name(cel_type(value))}")


def _decimal(value: Any) -> str:
    if isinstance(value, celtypes.IntType | celtypes.UintType):
        return str(int(value))
    raise _refuse("decimal clause can only be used on integers", value)


def _number(value: Any) -> str:
    return (
        f"{float(value):.6f}" if math.isfinite(value) else {"inf": "+Inf", "-inf": "-Inf"}.get(str(float(value)), "NaN")
    )


def _nested(value: Any) -> str:
    """A value inside a list or a map: a CEL literal."""
    if isinstance(value, bytes):
        return "b" + go_quote(_string(value).encode())
    if isinstance(value, str):
        return go_quote(value.encode())
    if isinstance(value, float):
        text = _number(value)
        return text if math.isfinite(value) else f'"{text}"'
    if isinstance(value, celtypes.TimestampType):
        return f'timestamp("{value}")'
    if isinstance(value, celtypes.DurationType):
        return f'duration("{to_string(value)}")'
    return _string(value)


def _key(value: Any) -> str:
    if isinstance(value, float | bytes) or not isinstance(value, str | int):
        raise ValueError(  # noqa: TRY004 -- a TypeError is a missing overload
            f"error during formatting: no formatting function for map key of type {type_name(cel_type(value))}"
        )
    return _nested(value)


def _string(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, type):
        return type_name(value)
    if isinstance(value, list):
        return f"[{', '.join(map(_nested, value))}]"
    if isinstance(value, dict):
        items = sorted(((_key(key), _nested(value[key])) for key in value), key=lambda item: item[0])
        return f"{{{', '.join(f'{key}:{item}' for key, item in items)}}}"
    if isinstance(value, str | bytes | int | float | celtypes.DurationType | celtypes.TimestampType):
        return str(to_string(value))
    raise _refuse(
        "string clause can only be used on strings, bools, bytes, ints, doubles, maps, lists, types, durations, "
        "and timestamps",
        value,
    )


def _double(value: Any, clause: str) -> float:
    if isinstance(value, float):
        # x/text writes no sign for a negative zero.
        return float(value) or 0.0
    if isinstance(value, str) and value in {"NaN", "Infinity", "-Infinity"}:
        return float(value)
    raise _refuse(f"{clause} clause can only be used on doubles", value)


def _not_finite(value: float) -> str:
    return "NaN" if math.isnan(value) else "∞" if value > 0 else "-∞"


def _fixed(precision: int | None, value: Any) -> str:
    number = _double(value, "fixed-point")
    if not math.isfinite(number):
        return _not_finite(number)
    digits = 6 if precision is None else precision
    text = f"{Decimal(number):,.{digits}f}"
    # x/text keeps the least number of digits in a byte.
    least = digits % 256
    whole, point, fraction = text.partition(".")
    fraction = fraction[:least] + fraction[least:].rstrip("0")
    return f"{whole}{point}{fraction}" if fraction else whole


def _scientific(precision: int | None, value: Any) -> str:
    """The precision is the width: cel-go writes `%6e` where it means `%.6e`."""
    number = _double(value, "scientific")
    if math.isfinite(number):
        mantissa, _, exponent = f"{number:.6e}".partition("e")
        power = f"{'-' if exponent[0] == '-' else ''}{exponent[1:]}".translate(_SUPERSCRIPT)
        text = f"{mantissa}\N{MULTIPLICATION SIGN}10{power}"
    else:
        text = _not_finite(number)
    return text.rjust(6 if precision is None else precision)


CLAUSES: Final[dict[str, Callable[[int | None, Any], str]]] = {
    "s": lambda _, value: _string(value),
    "d": lambda _, value: _decimal(value),
    "f": _fixed,
    "e": _scientific,
    "b": lambda _, value: binary_clause(value),
    "x": lambda _, value: hex_clause(value),
    "X": lambda _, value: hex_clause(value).upper(),
    "o": lambda _, value: octal_clause(value),
}


@overloads((str, list))
def format_string(template: str, arguments: list[Any]) -> object:
    return expand_template(template, arguments, CLAUSES, max_precision=None)
