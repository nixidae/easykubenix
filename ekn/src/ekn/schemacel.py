"""A rendered CRD's CEL rules (`x-kubernetes-validations`), evaluated as the API server does.

The API server evaluates each rule with `self` bound to the value at the
schema node that declares it, after it has filled the schema's defaults. This
walks the CRD's schema and the object together and does the same. `ekn.k8scel`
has the language, the libraries and the types.

A rule that evaluates to `false` is a violation, and so is one that fails at
run time. These rules are skipped and counted, because there is nothing to
judge with:

- A rule that reads `oldSelf` runs only on an update, against the stored
  object. With `optionalOldSelf` it runs, and `oldSelf` is `optional.none()`.
- A rule with a name that Kubernetes does not know, or that is not CEL. The
  API server refuses such a CRD.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, cast

from celpy import celtypes
from celpy.evaluation import CELEvalError

from ekn.k8scel import NEWEST_MINOR, compile_expression
from ekn.k8scel.typed import accessible, admitted, properties, property_schema, subschema, to_cel, with_object_meta

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from celpy.evaluation import Result

    from ekn.k8scel import Program
    from ekn.k8scel.typed import Schema

VALIDATIONS = "x-kubernetes-validations"

_RULE_VARIABLES: Final = frozenset({"self", "oldSelf"})

#: One step of a rule's `fieldPath`: `.name` or `['name']`.
_FIELD: Final = re.compile(r"\.([^.\[\]]+)|\['((?:[^'\\]|\\.)*)'\]")

#: Kubernetes' `MaxEvaluatedMessageExpressionSizeBytes`.
_MAX_MESSAGE: Final = 5 * 1024


@dataclass(frozen=True, slots=True)
class CelFailure:
    #: JSON pointer into the object, `""` for the object itself.
    path: str
    message: str


@dataclass(slots=True)
class CelResult:
    evaluated: int = 0
    #: Rules not evaluated, by reason: "oldSelf" or "unsupported: <what>".
    skipped: Counter[str] = field(default_factory=Counter)
    failures: list[CelFailure] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Unsupported:
    """An expression with nothing to judge it by."""

    #: "unsupported: syntax", or "unsupported: <the unknown name>".
    reason: str


def message_text(outcome: object) -> str | None:
    """The message that a `messageExpression` gives. None for one that Kubernetes drops."""
    if not isinstance(outcome, str):
        return None
    text = outcome.strip()
    return text if text and "\n" not in text and len(text.encode()) <= _MAX_MESSAGE else None


def _field_pointer(path: str) -> str:
    return "".join(f"/{name or re.sub(r'\\(.)', r'\1', quoted)}" for name, quoted in _FIELD.findall(path))


def has_rules(schema: Schema) -> bool:
    """Whether the API server runs the rules of a CRD's *schema*. It does not when `allOf` alone has rules."""
    inner = [*properties(schema).values(), subschema(schema, "items"), subschema(schema, "additionalProperties")]
    return bool(schema.get(VALIDATIONS)) or any(sub is not None and has_rules(sub) for sub in inner)


def _children(rules: Schema, node: Schema, value: Any) -> Iterator[tuple[str, Schema, Schema, Any]]:
    """Each value in *value* that both schemas describe: its key or index, *node*'s and *rules*' schema, and itself."""
    if isinstance(value, dict):
        for name, child in value.items():
            sub, types = property_schema(rules, name), property_schema(node, name)
            # The API server leaves out a field that has no type, with all that is in it.
            if sub is not None and types is not None and (name not in properties(node) or accessible(types)):
                yield name, types, sub, child
    elif isinstance(value, list):
        sub, types = subschema(rules, "items"), subschema(node, "items")
        if sub is not None and types is not None:
            for index, child in enumerate(value):
                yield str(index), types, sub, child


@dataclass(slots=True)
class CelChecker:
    #: The cluster's Kubernetes 1.*minor*. A rule cannot call a function of a later one.
    minor: int = NEWEST_MINOR
    #: Compiled once per expression. One that does not compile maps to the reason.
    _programs: dict[tuple[str, frozenset[str], int], Program | str] = field(default_factory=dict)

    def compile(self, text: str, variables: frozenset[str]) -> Program | Unsupported:
        """*text*, which may read *variables*."""
        key = (text, variables, self.minor)
        found = self._programs.get(key)
        if found is None:
            found = self._programs[key] = compile_expression(text, variables, minor=self.minor)
        return Unsupported(f"unsupported: {found}") if isinstance(found, str) else found

    def run(
        self, text: str, activation: Mapping[str, Any], *, unbound: frozenset[str] = frozenset()
    ) -> Result | Unsupported:
        """*text* over *activation*, whose values are CEL values: the result,
        the error it failed with, or why it cannot be judged.

        *unbound* are the variables that exist in Kubernetes and that have no
        value here. An expression can decide without them: `true || request.x`.
        """
        program = self.compile(text, unbound.union(activation))
        if isinstance(program, Unsupported):
            return program
        outcome = program.run(activation)
        missing = sorted(program.variables.difference(activation))
        if missing and isinstance(outcome, CELEvalError):
            return Unsupported(f"unsupported: {missing[0]}")
        return outcome

    def check(self, schema: Schema, obj: Mapping[str, Any], result: CelResult) -> None:
        """Every rule of a CRD's *schema* against *obj*, a custom resource."""
        root = with_object_meta(schema)
        self._walk(schema, root, admitted(schema, obj), "", result)

    def _walk(self, rules: Schema, node: Schema, value: Any, path: str, result: CelResult) -> None:
        """The rules of *rules* and of what is in it, against *value*.

        *node* is the schema that types *value*. It is *rules* itself, except
        inside an `allOf`, which has rules and no types.
        """
        if value is None:
            return
        listed = cast("list[Mapping[str, Any]]", rules.get(VALIDATIONS) or [])
        if listed:
            typed = to_cel(node, value)
            for rule in listed:
                self._evaluate(rule, typed, path, result)
        for branch in cast("list[Schema]", rules.get("allOf") or []):
            self._walk(branch, node, value, path, result)
        for step, types, inner, child in _children(rules, node, value):
            self._walk(inner, types, child, f"{path}/{step}", result)

    def _evaluate(self, rule: Mapping[str, Any], value: Any, path: str, result: CelResult) -> None:
        text = str(rule.get("rule", ""))
        if not text.strip():
            return
        program = self.compile(text, _RULE_VARIABLES)
        if isinstance(program, Unsupported):
            result.skipped[program.reason] += 1
            return
        activation = {"self": value}
        if rule.get("optionalOldSelf"):
            activation["oldSelf"] = celtypes.OptionalType()
        elif "oldSelf" in program.variables:
            result.skipped["oldSelf"] += 1
            return
        outcome = program.run(activation)
        result.evaluated += 1
        if isinstance(outcome, CELEvalError):
            result.failures.append(CelFailure(path, f"rule {text!r} failed to evaluate: {outcome.args[0]}"))
        elif outcome != celtypes.BoolType(True):
            where = path + _field_pointer(str(rule.get("fieldPath", "")))
            result.failures.append(CelFailure(where, self._message(rule, text, value)))

    def _message(self, rule: Mapping[str, Any], text: str, value: Any) -> str:
        expression = rule.get("messageExpression")
        found = message_text(self.run(str(expression), {"self": value})) if expression else None
        return found or str(rule.get("message") or "").strip() or f"failed rule: {text.strip()}"
