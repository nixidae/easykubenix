"""ekn's CEL against Kubernetes' own.

`tools/celoracle` is a Go program on the API server's own packages. It says
which functions and macros each Kubernetes has, what an expression gives, and
which rules a custom resource breaks. ekn has to say the same through
`CelChecker` and `schemacheck.check`, the code that `ekn schema-check` runs.

A difference is allowed only when a table here names it with a reason, and an
entry that is no difference any more fails too.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Final

import celoracle
import pytest
import yaml
from celoracle import Verdict
from celpy.evaluation import CELEvalError

from ekn.k8scel import NEWEST_MINOR
from ekn.k8scel.library import AUTHORIZER_FUNCTIONS, GLOBAL_FUNCTIONS, INTRODUCED, MACROS, MEMBER_FUNCTIONS, OPERATORS
from ekn.schemacel import CelChecker, Unsupported
from ekn.schemacheck import Catalog, add_rendered_crds, check

#: The versions of Kubernetes 1 whose environments are compared.
MINORS: Final = [34, 35, 36, NEWEST_MINOR]

_CLUSTER = "asks the API server's authorizer, which a render does not have; an expression that calls it is skipped"

#: Overloads of Kubernetes that no expression here can cover.
UNCOVERED: Final = {
    **dict.fromkeys(
        (
            "authorizer_fieldselector",
            "authorizer_group",
            "authorizer_labelselector",
            "authorizer_path",
            "authorizer_serviceaccount",
            "decision_allowed",
            "decision_error",
            "decision_errored",
            "decision_reason",
            "groupcheck_resource",
            "pathcheck_check",
            "resourcecheck_check",
            "resourcecheck_name",
            "resourcecheck_namespace",
            "resourcecheck_subresource",
        ),
        _CLUSTER,
    ),
    "__not_strictly_false__": "an old internal name of @not_strictly_false, which no expression can call",
}

_TYPES = "Kubernetes' type checker refuses the expression, so no CRD or policy has it; ekn has no type checker"
_KEYS = "Python has one key for equal numbers of two types; Go has two"

#: Expressions for which ekn gives another answer than Kubernetes.
DIFFERENT: Final = {
    **dict.fromkeys(
        (
            "1 == 1.0",
            "dyn([dyn(1), 'a']) == [dyn(1), 2]",
            "dyn(1) in [dyn('a'), 1]",
            "dyn([1, dyn('a')])",
            "dyn([1]).contains(1)",
            "'%s'.format([1, 2])",
            "dyn([1, [2, [3]]]).flatten()",
            "[dyn(1), 1.0, 1u, 'a'].distinct()",
            "sets.contains([1, 2], [1.0, 2u])",
            "[dyn('a'), 0].all(x, x > 0)",
            "optional.of(1).or(1)",
        ),
        _TYPES,
    ),
    "format.uri().validate('http://[::g]')": "the same refusal, without the detail of Go's address parser in its text",
    'quantity("1e1000100").compareTo(quantity("1"))': "ekn refuses to compute with more than a million zeros",
    "1.": "Kubernetes' parser refuses a number that ends with a point; celpy's reads it",
    "{dyn(1): 1, dyn(1u): 2}": _KEYS,
    "{dyn(1.0): 1}[1]": _KEYS,
    "{[1]: 1}": "a list, a map and an optional are no key for Python; in Go such a key is never found",
    "{1.5: 1}.transformMap(k, v, v + 1)": "celpy's macro refuses a key that is a double",
    "timestamp('2026-01-01T00:00:00Z').getHours('Local')": "the time zone of the API server's own host",
    "string(timestamp('2026-01-01T02:00:00+24:60'))": "Python has no zone of 24 hours or more, so the text is in UTC",
    "timestamp('9999-12-31T23:59:59+02:00') + duration('1h')": "Python has no year 10000 in the timestamp's own zone",
}


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


type Verdicts = dict[int, list[tuple[str, Verdict]]]


@pytest.fixture(scope="module")
async def verdicts() -> Verdicts:
    """Each expression of the corpus with Kubernetes' answer, per minor version."""
    texts = celoracle.expressions()
    cases = [{"expression": text, "minor": minor} for minor in MINORS for text in texts]
    answers = iter(await celoracle.evaluate(cases))
    return {minor: [(text, next(answers)) for text in texts] for minor in MINORS}


def _agrees(text: str, verdict: Verdict, checker: CelChecker) -> bool:
    """Whether ekn gives the value, or the error, that Kubernetes gives.

    An expression that Kubernetes refuses to compile must not give a value.
    """
    outcome = checker.run(text, {"self": None})
    match verdict.outcome:
        case "value":
            judged = not isinstance(outcome, Unsupported | CELEvalError)
            return judged and celoracle.encode(outcome) == verdict.value
        case "error":
            return isinstance(outcome, CELEvalError)
        case _:
            return isinstance(outcome, Unsupported | CELEvalError)


@pytest.mark.parametrize("minor", MINORS)
async def test_ekn_gives_what_kubernetes_gives(verdicts: Verdicts, minor: int) -> None:
    checker = CelChecker(minor=minor)
    assert {text for text, verdict in verdicts[minor] if not _agrees(text, verdict, checker)} == set(DIFFERENT)


@pytest.mark.parametrize("minor", MINORS)
async def test_every_function_and_macro_of_kubernetes_works(verdicts: Verdicts, minor: int) -> None:
    """Kubernetes' type checker says which overloads and macros an expression
    uses. Each one needs an expression with a value that ekn gives too."""
    environment = (await celoracle.dump([minor]))[f"1.{minor}"]
    wanted = {overload["id"] for overloads in environment["functions"].values() for overload in overloads}
    checker = CelChecker(minor=minor)
    worked: set[str] = set()
    macros: set[str] = set()
    for text, verdict in verdicts[minor]:
        if verdict.outcome == "value" and _agrees(text, verdict, checker):
            worked.update(verdict.overloads)
            macros.update(verdict.macros)
    assert wanted - worked == set(UNCOVERED)
    assert set(environment["macros"]) - macros == set()


#: Functions that do not always evaluate their argument. celpy has them as macros.
_LAZY: Final = {"or", "orValue"}


@pytest.mark.parametrize("minor", MINORS)
async def test_ekn_declares_what_kubernetes_declares(minor: int) -> None:
    """A name that ekn knows and Kubernetes does not is a rule that ekn judges and an API server refuses."""
    environment = (await celoracle.dump([minor]))[f"1.{minor}"]
    names: dict[bool, set[str]] = {True: set(), False: set()}
    for name, overloads in environment["functions"].items():
        # An operator is `_+_`, `-_`, `@in` or `_?_:_`. `in` is an old name of `@in`.
        if name.replace(".", "").isalnum() and name != "in":
            for overload in overloads:
                names[overload["member"]].add(name)
    later = {name for name, introduced in INTRODUCED.items() if introduced > minor}
    assert set(GLOBAL_FUNCTIONS) - later == names[False]
    assert (set(MEMBER_FUNCTIONS) | AUTHORIZER_FUNCTIONS) - later == names[True] - _LAZY
    macros = {f"{name}:{count}:{str(member).lower()}" for name, count, member in MACROS if name not in _LAZY}
    assert macros == set(environment["macros"])
    assert not set(OPERATORS) & (names[True] | names[False])


#: The last one is an error in a constant part, which Kubernetes finds before it runs the rule.
_ERROR: Final = re.compile(r"evaluating rule: |did not match a supported operator|program instantiation failed")

type Failures = list[tuple[str, str]]


def _kubernetes(verdict: Verdict) -> Failures:
    """Kubernetes' failures as JSON pointers and messages, with one word for every kind of error."""
    return sorted(
        (
            "".join(f"/{step}" for step in re.findall(r"[^.\[\]]+", "" if path == "<nil>" else path)),
            "error" if _ERROR.search(message) else message,
        )
        for path, message in verdict.failures
    )


def _ekn(schema: dict[str, Any], obj: dict[str, Any]) -> tuple[Failures, dict[str, int]]:
    """The same from `schemacheck.check`, with a CRD of *schema* in the render, and what it skipped."""
    crd = {
        "apiVersion": "apiextensions.k8s.io/v1",
        "kind": "CustomResourceDefinition",
        "spec": {
            "group": "example.com",
            "names": {"kind": "Widget", "plural": "widgets"},
            "versions": [{"name": "v1", "schema": {"openAPIV3Schema": schema}}],
        },
    }
    catalog = Catalog()
    add_rendered_crds(catalog, [crd])
    report = check([obj], catalog)
    failures = [(failure.path, failure.message) for failure in report.cel.failures]
    listed = [f"CEL: {message}" for _, message in failures]
    assert [violation.message for violation in report.violations if violation.message.startswith("CEL: ")] == listed
    return (
        sorted((path, "error" if " failed to evaluate: " in message else message) for path, message in failures),
        dict(report.cel.skipped),
    )


def _resource(**fields: Any) -> dict[str, Any]:
    return {"apiVersion": "example.com/v1", "kind": "Widget", "metadata": {"name": "w"}, **fields}


def _cases() -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    """Schema and object of each case in `objects.yaml`, by what the case is about."""
    found = {}
    for case in yaml.safe_load((Path(__file__).parent / "cel" / "objects.yaml").read_text()):
        rules = [{"rule": rule} if isinstance(rule, str) else rule for rule in case.get("rules", [])]
        spec = {**case.get("spec", {}), "x-kubernetes-validations": rules}
        schema = case.get("root") or {"type": "object", "properties": {"spec": spec}}
        found[case["about"]] = (schema, _resource(**(case.get("object") or {"spec": case["value"]})))
    return found


CASES: Final = _cases()


@pytest.mark.parametrize("about", CASES)
async def test_a_custom_resource_breaks_the_rules_that_kubernetes_says(about: str) -> None:
    schema, obj = CASES[about]
    (verdict,) = await celoracle.evaluate([{"schema": schema, "object": obj, "root": True}])
    expected = _kubernetes(verdict)
    assert verdict.outcome == "checked"
    assert not [message for _, message in expected if "compile error" in message]
    failures, skipped = _ekn(schema, obj)
    assert failures == expected
    assert set(skipped) <= {"oldSelf"}


async def test_every_expression_as_a_rule(verdicts: Verdicts) -> None:
    """The corpus again, each expression as the rule of a CRD. One with no bool passes when it has a value."""
    rules = [
        text if verdict.value and verdict.value["type"] == "bool" else f"[{text}\n].size() == 1"
        for text, verdict in verdicts[NEWEST_MINOR]
        if verdict.outcome in {"value", "error"} and text not in DIFFERENT
    ]
    schemas = [{"type": "object", "x-kubernetes-validations": [{"rule": rule}]} for rule in rules]
    answers = await celoracle.evaluate([{"schema": s, "object": _resource(), "root": True} for s in schemas])
    different = {}
    for rule, schema, verdict in zip(rules, schemas, answers, strict=True):
        got = _ekn(schema, _resource())
        if got != (_kubernetes(verdict), {}):
            different[rule] = (verdict.failures, got)
    assert different == {}
