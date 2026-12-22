"""Kubernetes' URL library, over Go 1.27's `net/url`.

`urllib.parse` splits with other rules and refuses other strings, so this
follows Go's source. The text is handled as UTF-8 bytes, as Go does.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, replace
from typing import ClassVar, Final, override

from celpy import celtypes

from ekn.k8scel.textformat import go_quote
from ekn.k8scel.values import Opaque, failure, overloads

_UNRESERVED: Final = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~")
_HOST: Final = _UNRESERVED | frozenset(b"!$&'()*+,;=:[]<>\"")
_PATH: Final = _UNRESERVED | frozenset(b"$&+,/:;=@")
_USER: Final = _UNRESERVED | frozenset(b"$&+,;=")
_FRAGMENT: Final = _UNRESERVED | frozenset(b"$&+,/:;=?@!()*")
#: `validEncoded`: what a path or a fragment may hold as it stands.
_ENCODED: Final = frozenset(b"!$&'()*+,;=:@[]%")

_ESCAPE: Final = re.compile(rb"%([0-9A-Fa-f]{2})")
_USERINFO: Final = re.compile(r"[A-Za-z0-9\-._:~!$&'()*+,;=%@]*")
_PORT: Final = re.compile(r"(?::[0-9]*)?")
_SCHEME: Final = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*(?=:)")
_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f]")
_ASCII: Final = 0x80
#: Go's `urlmaxqueryparams`.
_MAX_PARAMETERS: Final = 10_000


def _escape(data: bytes, plain: frozenset[int]) -> str:
    return "".join(chr(byte) if byte in plain else f"%{byte:02X}" for byte in data)


def _unescape(text: str, *, host: bool = False, zone: bool = False) -> bytes:
    data = text.encode()
    position = 0
    while position < len(data):
        byte = data[position]
        if byte == ord("%"):
            match = _ESCAPE.match(data, position)
            sequence = data[position : position + 3]
            if match is None:
                raise ValueError(f"invalid URL escape {go_quote(sequence)}")
            value = int(match[1], 16)
            # A host escapes only what is not ASCII. A zone escapes only what a host may hold, and a space.
            refused = (host and value < _ASCII) or (zone and value != ord(" ") and value not in _HOST)
            if refused and sequence != b"%25":
                raise ValueError(f"invalid URL escape {go_quote(sequence)}")
            position += 3
            continue
        if (host or zone) and byte < _ASCII and byte not in _HOST:
            raise ValueError(f"invalid character {go_quote(bytes([byte]))} in host name")
        position += 1
    return _ESCAPE.sub(lambda match: bytes([int(match[1], 16)]), data)


def _text(data: bytes) -> str:
    return data.decode(errors="replace")


@dataclass(frozen=True, slots=True, eq=False)
class URL(Opaque):
    type_name: ClassVar[str] = "kubernetes.URL"
    kind: ClassVar[str] = "url"

    #: Go has a pointer here, so a map finds only the same object.
    __hash__ = object.__hash__

    scheme: str = ""
    opaque: str = ""
    #: User name, and password when there is one.
    user: tuple[bytes, ...] | None = None
    host: bytes = b""
    path: bytes = b""
    #: The path and the fragment as written.
    raw_path: str = ""
    query: str = ""
    force_query: bool = False
    omit_host: bool = False
    fragment: bytes = b""
    raw_fragment: str = ""

    def escaped_path(self) -> str:
        if self.path == b"*":
            return "*"
        return _written(self.raw_path, self.path, _PATH)

    def split_host(self) -> tuple[str, str]:
        """`splitHostPort`."""
        host = _text(self.host)
        port = ""
        before, colon, after = host.rpartition(":")
        if colon and _PORT.fullmatch(f":{after}"):
            host, port = before, after
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        return host, port

    @override
    def canonical(self) -> str:
        """`URL.String`."""
        text = f"{self.scheme}:" if self.scheme else ""
        if self.opaque:
            text += self.opaque
        else:
            text += self._hierarchy()
        if self.force_query or self.query:
            text += f"?{self.query}"
        if self.fragment:
            text += f"#{_written(self.raw_fragment, self.fragment, _FRAGMENT)}"
        return text

    def _hierarchy(self) -> str:
        text = ""
        no_authority = not self.host and self.user is None
        if (self.scheme or not no_authority) and not (self.omit_host and no_authority):
            if self.path or not no_authority:
                text = "//"
            if self.user is not None:
                text += ":".join(_escape(part, _USER) for part in self.user) + "@"
            text += _escape(self.host, _HOST)
        path = self.escaped_path()
        if self.omit_host and no_authority and path.startswith("//"):
            text, path = "%2F", path[1:]
        if path and not path.startswith("/") and self.host:
            text += "/"
        if not text and not self.scheme and ":" in path.partition("/")[0]:
            text = "./"
        return text + path


def _written(raw: str, data: bytes, plain: frozenset[int]) -> str:
    """The text as written when it is a valid encoding, else the usual one."""
    if raw and all(byte in plain or byte in _ENCODED for byte in raw.encode()):
        return raw
    return _escape(data, plain)


def _parse_host(scheme: str, host: str) -> bytes:
    bracket = host.rfind("[")
    if bracket > 0:
        raise ValueError("invalid IP-literal")
    if bracket == 0:
        close = host.rfind("]")
        if close < 0:
            raise ValueError("missing ']' in host")
        port = host[close + 1 :]
        if not _PORT.fullmatch(port):
            raise ValueError(f"invalid port {go_quote(port.encode())} after host")
        name, percent, zone = host[1:close].partition("%25")
        literal = _unescape(name, host=True) + _unescape(percent + zone, zone=True)
        try:
            address = ipaddress.ip_address(_text(literal))
        except ValueError as exc:
            raise ValueError(f"invalid host: {_address_error(_text(literal))}") from exc
        if address.version == 4:
            raise ValueError("invalid IP-literal")
        return b"[" + literal + b"]" + port.encode()
    if ":" in host:
        # http and https allow one colon. For the rest, databases put a list of hosts here.
        split = host.index(":") if scheme in {"http", "https"} else host.rindex(":")
        if not _PORT.fullmatch(host[split:]):
            raise ValueError(f"invalid port {go_quote(host[split:].encode())} after host")
    return _unescape(host, host=True)


def _address_error(text: str) -> str:
    """The commonest messages of `netip.ParseAddr`."""
    first = re.search(r"[.:%]", text)
    reason = "unable to parse IP" if first is None else "missing IPv6 address" if first[0] == "%" else "invalid address"
    return f"ParseAddr({go_quote(text.encode())}): {reason}"


def _parse_user(text: str) -> tuple[bytes, ...]:
    if not _USERINFO.fullmatch(text):
        raise ValueError("net/url: invalid userinfo")
    return tuple(_unescape(part) for part in text.split(":", 1))


def _raw(text: str, data: bytes, plain: frozenset[int]) -> str:
    return "" if _escape(data, plain) == text else text


def _split_scheme(text: str) -> tuple[str, str]:
    if text.startswith(":"):
        raise ValueError("missing protocol scheme")
    match = _SCHEME.match(text)
    return (match[0].lower(), text[match.end() + 1 :]) if match else ("", text)


def _parse(text: str, *, request: bool) -> URL:
    """Go's `parse`: *request* is `viaRequest`."""
    if _CONTROL.search(text):
        raise ValueError("net/url: invalid control character in URL")
    if not text and request:
        raise ValueError("empty url")
    if text == "*":
        return URL(path=b"*")
    scheme, rest = _split_scheme(text)
    force_query = rest.endswith("?") and rest.count("?") == 1
    rest, _, query = rest.partition("?")
    if not rest.startswith("/"):
        if scheme:
            return URL(scheme=scheme, opaque=rest, query=query, force_query=force_query)
        if request:
            raise ValueError("invalid URI for request")
        if ":" in rest.partition("/")[0]:
            raise ValueError("first path segment in URL cannot contain colon")
    user: tuple[bytes, ...] | None = None
    host = b""
    omit_host = False
    if rest.startswith("//") and (scheme or (not request and not rest.startswith("///"))):
        authority, slash, tail = rest[2:].partition("/")
        rest = slash + tail
        userinfo, at, name = authority.rpartition("@")
        host = _parse_host(scheme, name)
        user = _parse_user(userinfo) if at else None
    elif scheme and rest.startswith("/"):
        omit_host = True
    path = _unescape(rest)
    return URL(
        scheme=scheme,
        user=user,
        host=host,
        path=path,
        raw_path=_raw(rest, path, _PATH),
        query=query,
        force_query=force_query,
        omit_host=omit_host,
    )


def request_uri(text: str) -> URL:
    """`url.ParseRequestURI`, with its message."""
    try:
        return _parse(text, request=True)
    except ValueError as exc:
        raise ValueError(f"parse {go_quote(text.encode())}: {exc}") from exc


def parse_url(text: str) -> URL:
    """Kubernetes' `url()`: `ParseRequestURI` accepts it, then `Parse` reads the fragment too."""
    request_uri(text)
    body, _, fragment = text.partition("#")
    try:
        found = _parse(body, request=False)
        data = _unescape(fragment)
    except ValueError as exc:
        raise ValueError(f"parse {go_quote(text.encode())}: {exc}") from exc
    if not data:
        return found
    return replace(found, fragment=data, raw_fragment=_raw(fragment, data, _FRAGMENT))


@overloads((str,))
def url(text: str) -> object:
    try:
        return parse_url(text)
    except ValueError as exc:
        return failure(f"URL parse error during conversion from string: {exc}")


@overloads((str,))
def is_url(text: str) -> celtypes.BoolType:
    try:
        request_uri(text)
    except ValueError:
        return celtypes.BoolType(False)
    return celtypes.BoolType(True)


@overloads((URL,))
def get_scheme(value: URL) -> celtypes.StringType:
    return celtypes.StringType(value.scheme)


@overloads((URL,))
def get_host(value: URL) -> celtypes.StringType:
    return celtypes.StringType(_text(value.host))


@overloads((URL,))
def get_hostname(value: URL) -> celtypes.StringType:
    return celtypes.StringType(value.split_host()[0])


@overloads((URL,))
def get_port(value: URL) -> celtypes.StringType:
    return celtypes.StringType(value.split_host()[1])


@overloads((URL,))
def get_escaped_path(value: URL) -> celtypes.StringType:
    return celtypes.StringType(value.escaped_path())


@overloads((URL,))
def get_query(value: URL) -> celtypes.MapType:
    """`URL.Query`: a parameter that does not decode, or has a `;`, is dropped."""
    found: dict[str, list[str]] = {}
    parameters = value.query.split("&")
    if len(parameters) > _MAX_PARAMETERS:
        parameters = []
    for parameter in parameters:
        if not parameter or ";" in parameter:
            continue
        name, _, text = parameter.partition("=")
        try:
            pair = [_text(_unescape(part.replace("+", " "))) for part in (name, text)]
        except ValueError:
            continue
        found.setdefault(pair[0], []).append(pair[1])
    return celtypes.MapType(
        {celtypes.StringType(name): celtypes.ListType(map(celtypes.StringType, texts)) for name, texts in found.items()}
    )
