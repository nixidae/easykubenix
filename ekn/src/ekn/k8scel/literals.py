"""The literals that Kubernetes' parser reads.

The rules are cel-go's `parser/gen/CEL.g4` and `parser/unescape.go`. celpy reads
more: it keeps the backslash of an escape that it does not know.
"""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    import lark

_ESCAPE: Final = r"""\\(?:[abfnrtv"'\\?`]|[0-3][0-7]{2}|[xX][0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8})"""
_COOKED: Final = re.compile(rf"""(?P<quote>'''|\"{{3}}|['"])(?:{_ESCAPE}|(?!(?P=quote))[^\\])*(?P=quote)""")
_RAW: Final = re.compile(r"""[rR](?P<quote>'''|\"{3}|['"])(?:(?!(?P=quote))[\s\S])*(?P=quote)""")
_CODE_POINT: Final = re.compile(rf"\\(?:u([0-9a-fA-F]{{4}})|U([0-9a-fA-F]{{8}}))|{_ESCAPE}")
_FLOAT: Final = re.compile(r"-?(?:[0-9]*\.[0-9]+(?:[eE][+-]?[0-9]+)?|[0-9]+[eE][+-]?[0-9]+)")

_LAST_CODE_POINT: Final = 0x10FFFF


def _is_code_point(code: int) -> bool:
    return code <= _LAST_CODE_POINT and not 0xD800 <= code <= 0xDFFF


def _is_text(text: str, *, is_bytes: bool) -> bool:
    is_raw = text[0] in "rR"
    found = (_RAW if is_raw else _COOKED).fullmatch(text)
    if found is None or (len(found["quote"]) == 1 and re.search(r"[\n\r]", text)):
        return False
    if is_raw:
        return True
    codes = [int(match[1] or match[2], 16) for match in _CODE_POINT.finditer(text) if match[1] or match[2]]
    return not codes if is_bytes else all(map(_is_code_point, codes))


def kubernetes_literal(token: lark.Token) -> lark.Token | None:
    """*token* as Kubernetes reads it, or None for a literal that its parser refuses."""
    text = str(token)
    match token.type:
        case "STRING_LIT" | "MLSTRING_LIT" | "BYTES_LIT":
            is_bytes = token.type == "BYTES_LIT"
            if not _is_text(text[is_bytes:], is_bytes=is_bytes):
                return None
            return token.update(value=text.replace("\r\n", "\n").replace("\r", "\n"))
        case "INT_LIT":
            valid = -(2**63) <= int(text, 16 if "0x" in text else 10) < 2**63
        case "UINT_LIT":
            valid = abs(int(text[:-1], 16 if "0x" in text else 10)) < 2**64
        case "FLOAT_LIT":
            valid = _FLOAT.fullmatch(text) is not None and math.isfinite(float(text))
        case _:
            valid = True
    return token if valid else None
