"""Nix's downstream placeholders in an evaluated manifest.

A store path whose derivation is content-addressed, or depends on a dynamic
derivation (`builtins.outputOf`), has no known output path at evaluation
time. Evaluation renders it as a downstream placeholder: `/` and 52 Nix32
characters, such as `/1szfgkx2...wns/bin/serve`. `to_python` leaves it so,
and an object applied with it runs a command that does not exist;
`Value.realise_json` builds it and writes the real path.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

    from huggorm.jsonprimop import JsonValue

_NIX32 = "0123456789abcdfghijklmnpqrsvwxyz"

#: A downstream placeholder: `/` and a SHA-256 in Nix32. A store path's hash
#: is 32 characters, so it never matches.
PLACEHOLDER = re.compile(rf"/[{_NIX32}]{{52}}(?![{_NIX32}])")


def has_placeholders(value: JsonValue) -> bool:
    """Whether any string in `value` holds a downstream placeholder.

    >>> has_placeholders({"command": ["/" + "1" * 52 + "/bin/x"]})
    True
    >>> has_placeholders({"command": ["/nix/store/" + "1" * 32 + "-x/bin/x"]})
    False
    """
    return any(PLACEHOLDER.search(text) for text in _strings(value))


def _strings(value: JsonValue) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)
