"""Kubernetes' format library: named string checks that give a list of errors.

The rules and the messages are k8s.io/apimachinery's `pkg/util/validation`
and kube-openapi's `pkg/validation/strfmt`.
"""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Final, cast, override

from celpy import celtypes

from ekn.k8scel.url import request_uri
from ekn.k8scel.values import Opaque, overloads

if TYPE_CHECKING:
    from collections.abc import Callable

_LABEL: Final = "[a-z0-9]([-a-z0-9]*[a-z0-9])?"
_SUBDOMAIN: Final = rf"{_LABEL}(\.{_LABEL})*"
_LABEL_1035: Final = "[a-z]([-a-z0-9]*[a-z0-9])?"
_QUALIFIED: Final = "([A-Za-z0-9][-A-Za-z0-9_.]*)?[A-Za-z0-9]"
_LABEL_VALUE: Final = f"({_QUALIFIED})?"

_LABEL_MESSAGE: Final = (
    "a lowercase RFC 1123 label must consist of lower case alphanumeric characters or '-', "
    "and must start and end with an alphanumeric character"
)
_SUBDOMAIN_MESSAGE: Final = (
    "a lowercase RFC 1123 subdomain must consist of lower case alphanumeric characters, '-' or '.', "
    "and must start and end with an alphanumeric character"
)
_LABEL_1035_MESSAGE: Final = (
    "a DNS-1035 label must consist of lower case alphanumeric characters or '-', "
    "start with an alphabetic character, and end with an alphanumeric character"
)
_QUALIFIED_MESSAGE: Final = (
    "must consist of alphanumeric characters, '-', '_' or '.', and must start and end with an alphanumeric character"
)
_LABEL_VALUE_MESSAGE: Final = (
    "a valid label must be an empty string or consist of alphanumeric characters, '-', '_' or '.', "
    "and must start and end with an alphanumeric character"
)

_MAX_LABEL: Final = 63
_MAX_SUBDOMAIN: Final = 253

_UUID: Final = re.compile("[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}", re.IGNORECASE | re.ASCII)
_BASE64: Final = re.compile("(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=|[A-Za-z0-9+/]{4})")
_DATE: Final = re.compile("[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TIME: Final = re.compile("([0-9]{2}):([0-9]{2}):([0-9]{2})(.[0-9]+)?(z|([+-][0-9]{2}:[0-9]{2}))")


def _too_long(text: str, limit: int, unit: str = "characters") -> list[str]:
    """Go counts bytes everywhere. Only the messages of label keys and values say so."""
    return [f"must be no more than {limit} {unit}"] if len(text.encode()) > limit else []


def _regex_error(message: str, pattern: str, *examples: str) -> str:
    listed = " or ".join(f"'{example}', " for example in examples)
    return f"{message} (e.g. {listed}regex used for validation is '{pattern}')"


def _dns_label(text: str) -> list[str]:
    errors = _too_long(text, _MAX_LABEL)
    if not re.fullmatch(_LABEL, text):
        errors.append(
            "must not contain dots"
            if re.fullmatch(_SUBDOMAIN, text)
            else _regex_error(_LABEL_MESSAGE, _LABEL, "my-name", "123-abc")
        )
    return errors


def _dns_subdomain(text: str, unit: str = "characters") -> list[str]:
    errors = _too_long(text, _MAX_SUBDOMAIN, unit)
    if not re.fullmatch(_SUBDOMAIN, text):
        errors.append(_regex_error(_SUBDOMAIN_MESSAGE, _SUBDOMAIN, "example.com"))
    return errors


def _dns1035_label(text: str) -> list[str]:
    errors = _too_long(text, _MAX_LABEL)
    if not re.fullmatch(_LABEL_1035, text):
        errors.append(_regex_error(_LABEL_1035_MESSAGE, _LABEL_1035, "my-name", "abc-123"))
    return errors


def _qualified_name(text: str) -> list[str]:
    parts = text.split("/")
    message = _regex_error(_QUALIFIED_MESSAGE, _QUALIFIED, "MyName", "my.name", "123-abc")
    errors: list[str] = []
    if len(parts) > 2:
        return [
            f"a valid label key {message} with an optional DNS subdomain prefix and '/' (e.g. 'example.com/MyName')"
        ]
    if len(parts) == 2:
        found = _dns_subdomain(parts[0], "bytes") if parts[0] else ["must be non-empty"]
        errors += [f"prefix part {error}" for error in found]
    name = parts[-1]
    if not name:
        errors.append("name part must be non-empty")
    errors += [f"name part {error}" for error in _too_long(name, _MAX_LABEL, "bytes")]
    if not re.fullmatch(_QUALIFIED, name):
        errors.append(f"name part {message}")
    return errors


def _label_value(text: str) -> list[str]:
    errors = _too_long(text, _MAX_LABEL, "bytes")
    if not re.fullmatch(_LABEL_VALUE, text):
        errors.append(_regex_error(_LABEL_VALUE_MESSAGE, _LABEL_VALUE, "MyValue", "my_value", "12345"))
    return errors


def _prefix(check: Callable[[str], list[str]]) -> Callable[[str], list[str]]:
    """A `generateName`: a dash at the end is allowed. Go drops the character before it too."""
    return lambda text: check(text[:-2] + "a" if len(text) > 1 and text.endswith("-") else text)


def _uri(text: str) -> list[str]:
    try:
        request_uri(text)
    except ValueError as exc:
        return [str(exc)]
    return []


def _is_date(text: str) -> bool:
    if not _DATE.fullmatch(text) or text.startswith("0000"):
        # Go has a year 0, which Python has not. It is a leap year, as 2000 is.
        return bool(_DATE.fullmatch(text)) and _is_date(f"2000{text[4:]}")
    try:
        datetime.date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _is_datetime(text: str) -> bool:
    """`strfmt.IsDateTime`, which compares the clock's parts as strings and never reads the zone."""
    parts = text.lower().split("t")
    if len(parts) < 2 or not _is_date(parts[0]):
        return False
    found = _TIME.fullmatch(parts[1])
    return found is not None and found[1] <= "23" and found[2] <= "59" and found[3] <= "59"


def _check(test: Callable[[str], object], message: str) -> Callable[[str], list[str]]:
    return lambda text: [] if test(text) else [message]


@dataclass(frozen=True, slots=True, eq=False)
class Format(Opaque):
    type_name: ClassVar[str] = "kubernetes.NamedFormat"
    kind: ClassVar[str] = "format"

    @override
    def __hash__(self) -> int:
        raise TypeError("hash of unhashable type kubernetes.NamedFormat")

    name: str
    check: Callable[[str], list[str]]

    @override
    def canonical(self) -> str:
        return self.name


#: By the name that `format.named()` takes, and that `format.<name>()` has.
FORMATS: Final = {
    "dns1123Label": Format("DNS1123Label", _dns_label),
    "dns1123Subdomain": Format("DNS1123Subdomain", _dns_subdomain),
    "dns1035Label": Format("DNS1035Label", _dns1035_label),
    "qualifiedName": Format("QualifiedName", _qualified_name),
    "dns1123LabelPrefix": Format("DNS1123LabelPrefix", _prefix(_dns_label)),
    "dns1123SubdomainPrefix": Format("DNS1123SubdomainPrefix", _prefix(_dns_subdomain)),
    "dns1035LabelPrefix": Format("DNS1035LabelPrefix", _prefix(_dns1035_label)),
    "labelValue": Format("LabelValue", _label_value),
    "uri": Format("URI", _uri),
    "uuid": Format("uuid", _check(_UUID.fullmatch, "does not match the UUID format")),
    "byte": Format("byte", _check(_BASE64.fullmatch, "invalid base64")),
    "date": Format("date", _check(_is_date, "invalid date")),
    "datetime": Format("datetime", _check(_is_datetime, "invalid datetime")),
}


@overloads((str,))
def named(name: str) -> celtypes.OptionalType:
    found = FORMATS.get(name)
    return celtypes.OptionalType() if found is None else celtypes.OptionalType(cast("Any", found))


def constant(name: str) -> Callable[..., Format]:
    """`format.<name>()`."""
    return overloads(())(lambda: FORMATS[name])


@overloads((Format, str))
def validate(value: Format, text: str) -> celtypes.OptionalType:
    errors = value.check(text)
    if not errors:
        return celtypes.OptionalType()
    return celtypes.OptionalType(celtypes.ListType(map(celtypes.StringType, errors)))
