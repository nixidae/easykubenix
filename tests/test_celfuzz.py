"""ekn's CEL against Kubernetes' own, on expressions that hypothesis makes.

`test_celoracle.py` compares a list that people wrote. This test looks for what
that list lacks. It reads the conformance tests of the CEL specification and
changes them (`celexpressions.py`), and hypothesis shrinks a difference to the
shortest expression that shows it.

Kubernetes' parser and its type checker refuse an expression for different
reasons. What the parser refuses, ekn must refuse too. ekn has no type checker,
so what only the checker refuses is compared with the evaluator behind it.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any, Final

import anyio
import celexpressions
import celoracle
import pytest
from anyio.streams.buffered import BufferedByteReceiveStream
from celpy.evaluation import CELEvalError
from hypothesis import HealthCheck, example, given, settings

from ekn.k8scel import NEWEST_MINOR
from ekn.schemacel import CelChecker, Unsupported

#: cel-python's copy of the conformance tests. `nix/shell.nix` and `checks.cel-oracle` set it.
CONFORMANCE: Final = "EKN_CEL_CONFORMANCE"

_SEEDS: Final = celexpressions.examples(Path(os.environ[CONFORMANCE]))

_EXAMPLES: Final = int(os.environ.get("EKN_CEL_EXAMPLES", "1500"))
_SETTINGS: Final = settings(
    max_examples=_EXAMPLES,
    derandomize="EKN_CEL_EXAMPLES" not in os.environ,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)

#: What gives another answer for a reason that `test_celoracle.DIFFERENT` has, or that is here.
_KNOWN: Final = re.compile(
    r"""
    Local | [eE][+-]?[0-9]{5}    # the time zone of the host; an exponent that ekn refuses to compute with
    | \b([0-9]+)u?:.*\b\1u?:     # Python has one key for equal numbers of two types
    | ![\s(]*! | -[\s(]*-        # cel-go drops a pair of operators unseen: `--'a'` is 'a'
    | \[dyn\(b                   # cel-go fails on an index that is bytes, also in `x || true`
    | type\(.*matches            # cel-go matches the name of a type
    """,
    re.VERBOSE | re.DOTALL,
)

# The oracle's JSON answer to one JSON case.
type Ask = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
async def ask() -> AsyncIterator[Ask]:
    async with await anyio.open_process([os.environ[celoracle.ORACLE], "lines"], stderr=None) as process:
        stdin, stdout = process.stdin, process.stdout
        assert stdin is not None
        assert stdout is not None
        answers = BufferedByteReceiveStream(stdout)

        async def answer(case: dict[str, Any]) -> dict[str, Any]:
            await stdin.send(json.dumps(case).encode() + b"\n")
            found: dict[str, Any] = json.loads(await answers.receive_until(b"\n", 2**24))
            return found

        yield answer
        await stdin.aclose()


async def _difference(text: str, ask: Ask) -> str | None:
    case = {"expression": text, "minor": NEWEST_MINOR}
    kubernetes = await ask(case)
    checked = kubernetes["outcome"] != "compile"
    if not checked:
        kubernetes = await ask({**case, "unchecked": True})
    ekn = CelChecker(minor=NEWEST_MINOR).run(text, {"self": None})
    match kubernetes["outcome"]:
        case "syntax":
            same = isinstance(ekn, Unsupported)
        case "error":
            same = isinstance(ekn, CELEvalError | Unsupported)
        case "value" if isinstance(ekn, Unsupported):
            same = not checked
        case "value":
            if isinstance(ekn, CELEvalError):
                # A list or a map as a key: no key for Python, and in Go never found.
                same = "unsupported key type" in str(ekn.args[0])
            else:
                same = celoracle.encode(ekn) == kubernetes["value"]
        case _:
            same = True
    return None if same else f"{text!r}\n  Kubernetes: {kubernetes}\n  ekn:        {ekn!r}"


@_SETTINGS
@given(text=celexpressions.literals())
async def test_a_literal(text: str, ask: Ask) -> None:
    assert await _difference(text, ask) is None


@_SETTINGS
@example(text="!-(dyn(0))")
@example(text="!-([])")
@example(text="-!(true)")
@given(text=celexpressions.expressions(_SEEDS))
async def test_an_expression(text: str, ask: Ask) -> None:
    if not _KNOWN.search(text):
        assert await _difference(text, ask) is None
