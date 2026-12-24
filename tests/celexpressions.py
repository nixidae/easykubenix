"""CEL expressions for hypothesis, made from the conformance tests of the CEL specification.

An example of the specification is valid and has a meaning. This module changes
its tokens and joins examples, so most of the results are almost valid: that is
where two implementations differ.
"""

from __future__ import annotations

import ast
import re
from typing import TYPE_CHECKING, Final

from hypothesis import strategies as st

if TYPE_CHECKING:
    from pathlib import Path

_TOKEN: Final = re.compile(
    r"""[bBrR]{0,2}(?:'{3}.*?'{3}|"{3}.*?"{3}|'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*")"""
    r"""|`[^`]*`|(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?[uU]?|0x[0-9a-fA-F]+[uU]?"""
    r"""|\w+|&&|\|\||[<>=!]=|\s+|.""",
    re.DOTALL,
)

#: Numbers at the edges of their types, and text that a parser can read in the wrong way.
_EDGES: Final = (
    *("0", "-0", "1", "-1", "2", "9223372036854775807", "-9223372036854775808", "9223372036854775808"),
    *("0u", "1u", "18446744073709551615u", "18446744073709551616u", "0x10", "-0x10", "0xFFu", "007"),
    *("0.0", "-0.0", "1.0", ".5", "1.5", "1e3", "1e-7", "1e400", "9007199254740993", "9007199254740993.0", "9.3e18"),
    *("(0.0/0.0)", "(1.0/0.0)", "(-1.0/0.0)", "(1/0)", "null", "true", "false"),
    *(
        "''",
        "'a'",
        "'é😀'",
        "b''",
        "b'a'",
        r"b'\xff'",
        r"'\x00'",
        r"'\''",
        r"'\\'",
        r"'\d'",
        r"'\400'",
        "r'\\d'",
        "'''a\nb'''",
    ),
    *("[]", "[1]", "[1, 2u, 3.0]", "['a']", "{}", "{'a': 1}", "{1: 'a'}", "{1u: 2}", "{true: 1}", "{'a': null}"),
    *("int", "string", "type(1)", "type(int)", "undeclared", "timestamp('2024-02-29T23:59:59.123456789Z')"),
    *("duration('1.5s')", "duration('-1ns')", "duration('0s')", "timestamp(0)", "timestamp('0001-01-01T00:00:00Z')"),
)
_BINARY: Final = ("+", "-", "*", "/", "%", "==", "!=", "<", "<=", ">", ">=", "in", "&&", "||")
_CALLS: Final = (
    *(
        "size({0})",
        "type({0})",
        "int({0})",
        "uint({0})",
        "double({0})",
        "string({0})",
        "bytes({0})",
        "bool({0})",
        "dyn({0})",
    ),
    *(
        "duration({0})",
        "timestamp({0})",
        "-{0}",
        "!{0}",
        "--{0}",
        "!!{0}",
        "[{0}]",
        "[{0}, {1}]",
        "{{{0}: {1}}}",
        "{{'k': {0}}}.k",
    ),
    *(
        "{0}[{1}]",
        "{0}.a",
        "has({0}.a)",
        "{0} ? {1} : {2}",
        "({0})",
        "({0}).size()",
        "{0}.contains({1})",
        "{0}.startsWith({1})",
    ),
    *(
        "{0}.endsWith({1})",
        "{0}.matches({1})",
        "{0}.map(x, x)",
        "[{0}, {1}].map(x, x)",
        "{0}.map(x, {1}, x)",
        "{0}.filter(x, {1})",
    ),
    *(
        "{0}.all(x, {1})",
        "{0}.exists(x, {1})",
        "{0}.exists_one(x, {1})",
        "[{0}, {1}].all(x, x)",
        "[{0}, {1}].exists(x, x)",
    ),
    *(
        "[{0}, {1}].filter(x, x == {2})",
        "[{0}, {1}].exists_one(x, x == {2})",
        "{0} in [{1}, {2}]",
        "{0}.getSeconds()",
        "{0}.getHours({1})",
    ),
)


def examples(features: Path) -> list[str]:
    """The expressions of the conformance tests, from cel-python's Gherkin copy of them."""
    found: dict[str, None] = {}
    for feature in sorted(features.glob("*.feature")):
        for line in feature.read_text().splitlines():
            if match := re.match(r"\s*When CEL expression (.*) is evaluated$", line):
                text = ast.literal_eval(match[1])
                # No protocol buffers here: neither side knows the test messages.
                if (
                    not re.search(r"TestAllTypes|google\.protobuf|cel\.expr|cel\.block|cel\.@", text)
                    and len(text) < 160
                ):
                    found[text] = None
    return list(found)


@st.composite
def literals(draw: st.DrawFn) -> str:
    """A string or bytes literal. Its escapes follow the `ESCAPE` rule of the specification, or almost do."""
    hexadecimal = "0123456789abcdefABCDEF"
    escape = st.one_of(
        st.sampled_from("abfnrtv\\?\"'`"),
        st.characters(max_codepoint=0x17F),
        st.text("0123456789", min_size=1, max_size=4),
        st.builds("{}{}".format, st.sampled_from("xX"), st.text(hexadecimal, max_size=3)),
        st.builds("u{}".format, st.text(hexadecimal, min_size=3, max_size=5)),
        st.builds("u{:04x}".format, st.sampled_from((0x41, 0xE9, 0xD7FF, 0xD800, 0xDFFF, 0xE000, 0xFFFF))),
        st.builds("U{:08x}".format, st.sampled_from((0x41, 0xE9, 0xD800, 0x1F62C, 0x10FFFF, 0x110000, 0xFFFFFFFF))),
    ).map("\\{}".format)
    body = draw(st.lists(escape | st.sampled_from(("a", "é", "😀", " ", "'", '"', "\n", "\r", "\r\n")), max_size=4))
    quote = draw(st.sampled_from(("'", '"', "'''", '"""')))
    return f"{draw(st.sampled_from(('', '', 'r', 'R', 'b', 'B', 'br', 'bR')))}{quote}{''.join(body)}{quote}"


def expressions(seeds: list[str]) -> st.SearchStrategy[str]:
    """Edges and *seeds*, joined by operators and calls, with a few tokens changed."""
    tokens = sorted({token for seed in seeds for token in _TOKEN.findall(seed) if len(token) < 30})
    leaf = (
        st.sampled_from(_EDGES)
        | st.sampled_from(_EDGES).map(lambda text: f"dyn({text})")
        | st.sampled_from(seeds)
        | literals()
    )

    def join(inner: st.SearchStrategy[str]) -> st.SearchStrategy[str]:
        operand = inner.map(lambda text: text if re.fullmatch(r"\w+|'[^']*'", text) else f"({text})")
        return st.builds("{} {} {}".format, operand, st.sampled_from(_BINARY), operand) | st.builds(
            lambda call, *arguments: call.format(*arguments), st.sampled_from(_CALLS), operand, operand, operand
        )

    @st.composite
    def changed(draw: st.DrawFn) -> str:
        parts = _TOKEN.findall(draw(st.sampled_from(seeds) | st.recursive(leaf, join, max_leaves=4)))
        for _ in range(draw(st.integers(1, 2))):
            at = draw(st.integers(0, max(len(parts) - 1, 0)))
            new = draw(st.sampled_from(tokens) | st.sampled_from(_EDGES))
            match draw(st.sampled_from(("replace", "replace", "delete", "insert", "swap"))):
                case "replace":
                    parts[at : at + 1] = [new]
                case "delete":
                    del parts[at : at + 1]
                case "insert":
                    parts.insert(at, new)
                case _:
                    parts[at : at + 2] = reversed(parts[at : at + 2])  # type: ignore[arg-type]  # zuban-bug: reversed() assigned to a slice
        return "".join(parts)

    return st.recursive(leaf, join, max_leaves=4) | changed()
