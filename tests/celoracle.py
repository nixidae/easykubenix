"""Kubernetes' own CEL as a reference: `tools/celoracle`, and values in its encoding."""

from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import anyio
from celpy import celtypes
from celpy.evaluation import double_text

from ekn import k8scel

CORPUS = Path(__file__).parent / "cel"

#: Where the oracle is. `nix/shell.nix` and `checks.cel-oracle` set it.
ORACLE = "EKN_CELORACLE"


@dataclass(frozen=True, slots=True)
class Verdict:
    """What Kubernetes answers for one case."""

    #: ``value``, ``error``, ``compile`` or ``panic``; ``checked`` for an object.
    outcome: str
    # JSON of the oracle's own shape, only ever compared whole.
    value: Any = None
    message: str = ""
    overloads: tuple[str, ...] = ()
    macros: tuple[str, ...] = ()
    #: JSON paths and messages of an object's failed rules.
    failures: tuple[tuple[str, str], ...] = field(default=())


# The oracle's input and output are JSON of several shapes.
async def _run(arguments: list[str], stdin: bytes) -> Any:
    done = await anyio.run_process([os.environ[ORACLE], *arguments], input=stdin)
    return json.loads(done.stdout)


async def dump(minors: list[int]) -> Any:
    """Every overload and macro per version, as ``{"1.37": {"functions": ..., "macros": ...}}``."""
    return await _run(["dump", *map(str, minors)], b"")


# A case is JSON for the oracle: an expression, or a schema and an object.
async def evaluate(cases: list[dict[str, Any]]) -> list[Verdict]:
    return [
        Verdict(
            outcome=result["outcome"],
            value=result.get("value"),
            message=result.get("message", ""),
            overloads=tuple(result.get("overloads", ())),
            macros=tuple(result.get("macros", ())),
            failures=tuple((item["path"], item["message"]) for item in result.get("failures", ())),
        )
        for result in await _run(["eval"], json.dumps(cases).encode())
    ]


def expressions() -> list[str]:
    """The corpus. A line that starts with ``# `` or ``## `` is a comment on it."""
    lines = (CORPUS / "expressions.txt").read_text().split("\n")
    return [line for line in lines if line and not line.startswith(("# ", "## "))]


def _sort_key(pair: list[Any]) -> str:
    kind, value = pair[0]["type"], pair[0]["value"]
    return f"{kind}{str(value).lower() if isinstance(value, bool) else value}"


def encode(value: object) -> dict[str, Any]:  # noqa: C901 -- one arm per CEL type
    """*value* the way the oracle writes it."""
    match value:
        case None:
            return {"type": "null", "value": None}
        case celtypes.BoolType() | bool():
            return {"type": "bool", "value": bool(value)}
        case celtypes.UintType():
            return {"type": "uint", "value": str(int(value))}
        case celtypes.IntType():
            return {"type": "int", "value": str(int(value))}
        case celtypes.DoubleType():
            return {"type": "double", "value": double_text(value)}
        case celtypes.StringType():
            return {"type": "string", "value": str(value)}
        case celtypes.BytesType():
            return {"type": "bytes", "value": base64.b64encode(value).decode()}
        case celtypes.DurationType():
            return {"type": "duration", "value": str(k8scel.nanoseconds(value))}
        case celtypes.TimestampType():
            return {"type": "timestamp", "value": k8scel.utc_nanoseconds(value)}
        case celtypes.OptionalType():
            return {"type": "optional", "value": encode(value.value()) if value.has_value() else None}
        case k8scel.Opaque():
            return {"type": value.kind, "value": value.canonical()}
        case celtypes.ListType():
            return {"type": "list", "value": [encode(item) for item in value]}
        case celtypes.MapType():
            pairs = [[encode(key), encode(value[key])] for key in value]
            return {"type": "map", "value": sorted(pairs, key=_sort_key)}
        case type():
            return {"type": "type", "value": k8scel.type_name(cast("type[Any]", value))}
        case _:
            # A plain Python value here is a library function that skipped its CEL type.
            raise TypeError(f"not a CEL value: {type(value).__name__} {value!r}")
