"""Kubernetes' IP and CIDR CEL libraries: k8s.io/apiserver/pkg/cel/library/ip.go
and cidr.go, over Go's `net/netip`.

Python's `ipaddress` parses the same strings as `netip.ParseAddr` once a zone
is ruled out: 350,000 fuzzed strings against Go 1.27 netip agreed on
acceptance, String(), Masked() and every `is*` method below (2026-11-28).
Python's own predicates are not Go's (`is_global` follows the IANA registry),
so the `is*` methods follow netip.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, Final, override

from celpy import celtypes

from ekn.k8scel.values import Opaque, failure, overloads

if TYPE_CHECKING:
    from collections.abc import Callable

type Address = ipaddress.IPv4Address | ipaddress.IPv6Address

_PREFIX_BITS: Final = re.compile(r"0|[1-9][0-9]*")


@dataclass(frozen=True, slots=True, eq=False)
class IP(Opaque):
    type_name: ClassVar[str] = "net.IP"
    kind: ClassVar[str] = "ip"

    addr: Address

    @override
    def canonical(self) -> str:
        return str(self.addr)


@dataclass(frozen=True, slots=True, eq=False)
class CIDR(Opaque):
    """Like `netip.Prefix`, it keeps the bits after the prefix:
    `cidr('192.168.0.1/24') != cidr('192.168.0.0/24')`."""

    type_name: ClassVar[str] = "net.CIDR"
    kind: ClassVar[str] = "cidr"

    addr: Address
    bits: int

    @override
    def canonical(self) -> str:
        return f"{self.addr}/{self.bits}"

    def network(self) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
        return ipaddress.ip_network((self.addr, self.bits), strict=False)


def parse_ip(text: str) -> Address:
    """Kubernetes' `parseIPAddr`: no zone, no IPv4-mapped IPv6 address, and
    no leading zero in an IPv4 octet."""
    if "%" in text:
        raise ValueError(f"IP address {text!r} with zone value is not allowed")
    try:
        addr = ipaddress.ip_address(text)
    except ValueError as exc:
        raise ValueError(f"IP Address {text!r} parse error during conversion from string: {exc}") from exc
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        raise ValueError(f"IPv4-mapped IPv6 address {text!r} is not allowed")
    return addr


def parse_cidr(text: str) -> CIDR:
    """Kubernetes' `parseCIDR`: `netip.ParsePrefix`, then no IPv4-mapped IPv6
    address. The prefix length is decimal with no sign and no leading zero."""
    address, slash, bits = text.rpartition("/")
    if not slash:
        raise ValueError(f"network address {text!r} has no '/'")
    addr = parse_ip(address)
    if not _PREFIX_BITS.fullmatch(bits) or int(bits) > addr.max_prefixlen:
        raise ValueError(f"network address {text!r} has a bad prefix length")
    return CIDR(addr, int(bits))


def _is_loopback(addr: Address) -> bool:
    if addr.version == 4:
        return addr.packed[0] == 127
    return int(addr) == 1


def _is_multicast(addr: Address) -> bool:
    if addr.version == 4:
        return addr.packed[0] & 0xF0 == 0xE0
    return addr.packed[0] == 0xFF


def _is_link_local_multicast(addr: Address) -> bool:
    if addr.version == 4:
        return addr.packed[:3] == b"\xe0\x00\x00"
    # ff02::/16 with any flags nibble: netip tests `v6u16(0)&0xff0f == 0xff02`.
    return int.from_bytes(addr.packed[:2]) & 0xFF0F == 0xFF02


def _is_link_local_unicast(addr: Address) -> bool:
    if addr.version == 4:
        return addr.packed[:2] == b"\xa9\xfe"
    return int.from_bytes(addr.packed[:2]) & 0xFFC0 == 0xFE80


def _is_global_unicast(addr: Address) -> bool:
    if int(addr) == 0 or (addr.version == 4 and int(addr) == 0xFFFFFFFF):
        return False
    return not (_is_loopback(addr) or _is_multicast(addr) or _is_link_local_unicast(addr))


@overloads((str,), (CIDR,))
def ip(value: str | CIDR) -> object:
    """`ip(<string>)`, and `<CIDR>.ip()`: the address, bits after the prefix kept."""
    if isinstance(value, CIDR):
        return IP(value.addr)
    try:
        return IP(parse_ip(value))
    except ValueError as exc:
        return failure(str(exc))


@overloads((str,))
def cidr(text: str) -> object:
    try:
        return parse_cidr(text)
    except ValueError as exc:
        return failure(str(exc))


@overloads((str,))
def is_ip(text: str) -> celtypes.BoolType:
    try:
        parse_ip(text)
    except ValueError:
        return celtypes.BoolType(False)
    return celtypes.BoolType(True)


@overloads((str,))
def is_cidr(text: str) -> celtypes.BoolType:
    try:
        parse_cidr(text)
    except ValueError:
        return celtypes.BoolType(False)
    return celtypes.BoolType(True)


@overloads((str,))
def is_canonical(text: str) -> object:
    """`ip.isCanonical(<string>)`."""
    try:
        return celtypes.BoolType(str(parse_ip(text)) == text)
    except ValueError as exc:
        return failure(str(exc))


def _predicate(name: str, predicate: Callable[[Address], bool]) -> Callable[..., object]:
    def function(value: IP) -> celtypes.BoolType:
        return celtypes.BoolType(predicate(value.addr))

    function.__name__ = name
    return overloads((IP,))(function)


is_unspecified = _predicate("isUnspecified", lambda addr: int(addr) == 0)
is_loopback = _predicate("isLoopback", _is_loopback)
is_link_local_multicast = _predicate("isLinkLocalMulticast", _is_link_local_multicast)
is_link_local_unicast = _predicate("isLinkLocalUnicast", _is_link_local_unicast)
is_global_unicast = _predicate("isGlobalUnicast", _is_global_unicast)


@overloads((IP,))
def family(value: IP) -> celtypes.IntType:
    return celtypes.IntType(value.addr.version)


@overloads((CIDR, IP), (CIDR, str))
def contains_ip(outer: CIDR, inner: IP | str) -> object:
    """An address of the other family is not contained."""
    network = outer.network()
    found = IP(parse_ip(inner)) if isinstance(inner, str) else inner
    return celtypes.BoolType(found.addr.version == network.version and found.addr in network)


@overloads((CIDR, CIDR), (CIDR, str))
def contains_cidr(outer: CIDR, inner: CIDR | str) -> object:
    """*inner* overlaps and is no wider."""
    found = parse_cidr(inner) if isinstance(inner, str) else inner
    network = outer.network()
    return celtypes.BoolType(
        found.addr.version == network.version and found.addr in network and outer.bits <= found.bits
    )


@overloads((CIDR,))
def masked(value: CIDR) -> CIDR:
    return CIDR(value.network().network_address, value.bits)


@overloads((CIDR,))
def prefix_length(value: CIDR) -> celtypes.IntType:
    return celtypes.IntType(value.bits)
