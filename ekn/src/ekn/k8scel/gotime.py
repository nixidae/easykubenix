"""Go's durations and timestamps, as `time.ParseDuration`, `time.Parse` and
kube-openapi's `strfmt` read them."""

from __future__ import annotations

import base64
import binascii
import datetime
import re
import zoneinfo
from typing import TYPE_CHECKING, Any, Final, cast

from celpy import celtypes
from celpy.evaluation import base_functions

from ekn.k8scel.values import MAX_DURATION, MAX_TIMESTAMP, MIN_DURATION, MIN_TIMESTAMP, overloads

if TYPE_CHECKING:
    from collections.abc import Callable

    from celpy.evaluation import CELFunction

_UNITS: Final = {
    "ns": 1,
    "us": 10**3,
    "\u00b5s": 10**3,  # MICRO SIGN
    "\u03bcs": 10**3,  # GREEK SMALL LETTER MU
    "ms": 10**6,
    "s": 10**9,
    "m": 60 * 10**9,
    "h": 3600 * 10**9,
}
_PART: Final = re.compile(r"(?P<whole>[0-9]*)(?:\.(?P<fraction>[0-9]*))?(?P<unit>[^0-9.]+)")


def _fraction(digits: str, unit: int) -> int:
    """Go's float arithmetic, which can be a nanosecond off. Digits that no longer fit an int64 are dropped."""
    number, scale = 0, 1.0
    for digit in digits:
        longer = number * 10 + int(digit)
        if number > MAX_DURATION // 10 or longer > -MIN_DURATION:
            break
        number, scale = longer, scale * 10
    return int(float(number) * (float(unit) / scale))


def duration_nanoseconds(text: str) -> int:
    """`time.ParseDuration`."""
    invalid = ValueError(f'time: invalid duration "{text}"')
    negative = text.startswith("-")
    rest = text[1:] if text[:1] in {"-", "+"} else text
    if rest == "0":
        return 0
    if not rest:
        raise invalid
    total = 0
    while rest:
        part = _PART.match(rest)
        if part is None or not (part["whole"] or part["fraction"]) or part["unit"] not in _UNITS:
            raise invalid
        unit = _UNITS[part["unit"]]
        total += int(part["whole"] or 0) * unit + _fraction(part["fraction"] or "", unit)
        rest = rest[part.end() :]
    if total > (-MIN_DURATION if negative else MAX_DURATION):
        raise invalid
    return -total if negative else total


def duration(nanoseconds: int) -> celtypes.DurationType:
    if not MIN_DURATION <= nanoseconds <= MAX_DURATION:
        raise ValueError("integer overflow")
    return celtypes.DurationType.from_nanoseconds(nanoseconds)


# Go accepts one digit for the hour, and a comma before the fraction.
_RFC3339: Final = re.compile(
    r"(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})T(?P<hour>[0-9]{1,2}):(?P<minute>[0-9]{2}):(?P<second>[0-9]{2})"
    r"(?:[.,](?P<fraction>[0-9]+))?(?P<zone>Z|[+-][0-9]{2}:[0-9]{2})?"
)
_HOURS: Final = 24
_DAY: Final = 86400
_ZONE_HOURS: Final = 24
_ZONE_MINUTES: Final = 60


def _moment(found: re.Match[str], text: str) -> celtypes.TimestampType:
    invalid = ValueError(f'parsing time "{text}": invalid')
    # `fromisoformat` takes 24:00 for the next midnight.
    if int(found["hour"]) >= _HOURS:
        raise invalid
    zone = found["zone"] or "Z"
    offset = 0
    if zone != "Z":
        hours, minutes = int(zone[1:3]), int(zone[4:])
        if hours > _ZONE_HOURS or minutes > _ZONE_MINUTES:
            raise invalid
        offset = (hours * 60 + minutes) * 60 * (-1 if zone[0] == "-" else 1)
    try:
        local = datetime.datetime.fromisoformat(
            f"{found['date']}T{int(found['hour']):02d}:{found['minute']}:{found['second']}+00:00"
        )
    except ValueError as exc:
        raise invalid from exc
    seconds = int(local.timestamp()) - offset
    nanoseconds = int((found["fraction"] or "")[:9].ljust(9, "0"))
    return timestamp(seconds, nanoseconds, offset)


def timestamp(seconds: int, nanoseconds: int = 0, offset: int = 0) -> celtypes.TimestampType:
    """*offset* is the zone, in seconds. `string()` writes the time in it."""
    if not MIN_TIMESTAMP <= seconds <= MAX_TIMESTAMP:
        raise ValueError("timestamp overflow")
    moment = datetime.datetime.fromtimestamp(0, datetime.UTC) + datetime.timedelta(
        seconds=seconds, microseconds=nanoseconds // 1000
    )
    if abs(offset) < _DAY:  # Python has no zone beyond
        moment = moment.astimezone(datetime.timezone(datetime.timedelta(seconds=offset)))
    value = celtypes.TimestampType(moment)
    value.nanosecond = nanoseconds % 1000
    return value


def parse_rfc3339(text: str) -> celtypes.TimestampType:
    """`time.Parse(time.RFC3339, text)`, and the range of a CEL timestamp."""
    found = _RFC3339.fullmatch(text)
    if found is None or found["zone"] is None:
        raise ValueError(f'parsing time "{text}": not RFC 3339')
    return _moment(found, text)


_NUMBER: Final = re.compile(r"[+-]?[0-9]+")
#: Python's calendar has the years 1 to 9999, and a zone can leave them. The
#: Gregorian calendar repeats after this time, weekdays included.
_CYCLE: Final = datetime.timedelta(days=146097)
_CYCLE_YEARS: Final = 400


def _atoi(text: str) -> int:
    if not _NUMBER.fullmatch(text):
        raise ValueError(f"strconv.Atoi: parsing {text}: invalid syntax")
    return int(text)


def _in_zone(value: celtypes.TimestampType, zone: str) -> tuple[datetime.datetime, int]:
    """*value* in *zone*, and the years to add to it. cel-go's `inTimeZone`, which has no limit on an offset."""
    moment = datetime.datetime.fromisoformat(value.isoformat()).astimezone(datetime.UTC)
    years = 0
    if moment.year == datetime.MINYEAR:
        moment, years = moment + _CYCLE, -_CYCLE_YEARS
    elif moment.year == datetime.MAXYEAR:
        moment, years = moment - _CYCLE, _CYCLE_YEARS
    if ":" in zone:
        hours, _, minutes = zone.partition(":")
        sign = -1 if zone.startswith("-") else 1
        offset = _atoi(hours) * 60 + sign * _atoi(minutes)
        return moment + datetime.timedelta(minutes=offset), years
    if zone in {"", "UTC"}:
        return moment, years
    try:
        return moment.astimezone(zoneinfo.ZoneInfo(zone)), years
    except (KeyError, ValueError, OSError) as exc:
        raise ValueError(f"unknown time zone {zone}") from exc


def _accessor(name: str, read: Callable[[datetime.datetime], int]) -> Callable[..., object]:
    def function(value: Any, zone: str = "") -> object:
        if isinstance(value, celtypes.DurationType):
            return base_functions[name](value)
        moment, years = _in_zone(value, zone)
        return celtypes.IntType(read(moment) + (years if name == "getFullYear" else 0))

    function.__name__ = name
    signatures = [(celtypes.TimestampType,), (celtypes.TimestampType, str)]
    if name in {"getHours", "getMinutes", "getSeconds", "getMilliseconds"}:
        signatures.append((celtypes.DurationType,))
    return overloads(*signatures)(cast("CELFunction", function))


#: `<timestamp>.getHours()` and the like.
ACCESSORS: Final = {
    name: _accessor(name, read)
    for name, read in {
        "getDate": lambda moment: moment.day,
        "getDayOfMonth": lambda moment: moment.day - 1,
        "getDayOfWeek": lambda moment: moment.isoweekday() % 7,
        "getDayOfYear": lambda moment: moment.timetuple().tm_yday - 1,
        "getFullYear": lambda moment: moment.year,
        "getHours": lambda moment: moment.hour,
        "getMilliseconds": lambda moment: moment.microsecond // 1000,
        "getMinutes": lambda moment: moment.minute,
        "getMonth": lambda moment: moment.month - 1,
        "getSeconds": lambda moment: moment.second,
    }.items()
}


# A schema's `format`. kube-openapi's pkg/validation/strfmt.

_FORMAT_PART: Final = re.compile(r"([0-9]+)[\t\n\f\r ]*([A-Za-z\u00b5]+)")
#: Each unit's names, the last one also as a prefix.
_FORMAT_UNITS: Final = (
    (("ns", "nano"), 1),
    (("us", "\u00b5s", "micro"), 10**3),
    (("ms", "milli"), 10**6),
    (("s", "sec"), 10**9),
    (("m", "min"), 60 * 10**9),
    (("h", "hr", "hour"), 3600 * 10**9),
    (("d", "day"), 24 * 3600 * 10**9),
    (("w", "wk", "week"), 7 * 24 * 3600 * 10**9),
)


def format_duration(text: str) -> celtypes.DurationType:
    """`strfmt.ParseDuration`: Go's syntax, or numbers with units such as `2 days`, wherever they are."""
    try:
        return duration(duration_nanoseconds(text))
    except ValueError:
        pass
    found = [
        int(number) * scale
        for number, unit in _FORMAT_PART.findall(text)
        for names, scale in _FORMAT_UNITS
        for name in names
        if unit.lower() == name or (name == names[-1] and unit.lower().startswith(name))
    ]
    if not found:
        raise ValueError(f"unable to parse {text} as duration")
    # Go's int64 arithmetic wraps.
    return celtypes.DurationType.from_nanoseconds((sum(found) - MIN_DURATION) % 2**64 + MIN_DURATION)


def format_date(text: str) -> celtypes.TimestampType:
    """`time.Parse("2006-01-02", text)`."""
    found = _RFC3339.fullmatch(f"{text}T00:00:00Z")
    if found is None:
        raise ValueError(f"Invalid date formatted string {text}")
    return _moment(found, text)


def format_datetime(text: str) -> celtypes.TimestampType:
    """`strfmt.ParseDateTime`: RFC 3339, or the same with no zone, which is UTC."""
    if not text:
        return timestamp(0)
    found = _RFC3339.fullmatch(text)
    if found is None:
        raise ValueError(f"Invalid date-time formatted string {text}")
    return _moment(found, text)


def format_byte(text: str) -> celtypes.BytesType:
    """`strfmt.Base64`: Go's `base64.URLEncoding`, which skips line breaks."""
    data = text.replace("\r", "").replace("\n", "")
    if "+" in data or "/" in data:
        raise ValueError(f"Invalid byte formatted string {text}")
    try:
        return celtypes.BytesType(base64.b64decode(data, altchars=b"-_", validate=True))
    except binascii.Error as exc:
        raise ValueError(f"Invalid byte formatted string {text}: {exc}") from exc
