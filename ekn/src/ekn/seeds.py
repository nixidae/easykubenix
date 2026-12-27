# SPDX-License-Identifier: Apache-2.0
"""Bootstrap credentials seeded from the environment at apply time.

A cluster cannot invent its own ArgoCD repository credential, nor the
credential for the external secret store every other secret then lives in.
Those seeds come from outside. `ekn.envSeed "VARNAME"` puts a reference in
the manifest instead of the value, and this module resolves it against the
environment when the objects are applied.

Nothing about a secret ever reaches Nix, which could otherwise write it to
`/nix/store`. Evaluation handles the *name* of a variable; the value is read
here and nowhere else.

Two pieces of data come out of the module system, and they do different jobs.
The `ekn.dev/env-<n>` annotations say *that* an object is seeded and *which*
variables it wants -- a shallow key lookup. The `$ekn:env:VARNAME` reference
in a field says *where* the value goes, and is found by walking one
already-identified object.

One walk covers every Secret: `unwrapped` finds a reference in a Secret that
lacks the annotations, which nothing would resolve. On sg1's 1985 objects
(129 MB) a full walk took 76 ms.
"""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING, Any, NamedTuple

import kr8s
import structlog
from kappy.apply import ObjectKey, build_object
from kappy.converge import object_key

from ekn.errors import EknError

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from huggorm.jsonprimop import JsonValue
    from kappy.apply import Manifest
    from kr8s.asyncio import Api

_log = structlog.get_logger()

#: Prefix of a rendered reference. Must match `envSeedPrefix` in
#: easykubenix/lib/envSeed.nix -- the two halves of one contract.
REFERENCE_PREFIX = "$ekn:env:"

#: Prefix of the annotations `ekn.envSeeded` writes. Must match
#: `envSeedAnnotationPrefix` in the same file.
ANNOTATION_PREFIX = "ekn.dev/env-"

_ANNOTATION_INDEX = re.compile(rf"^{re.escape(ANNOTATION_PREFIX)}(\d+)$")


class SeedReference(NamedTuple):
    """One field of one object, and the variable that fills it."""

    path: tuple[str, ...]
    variable: str

    @property
    def field(self) -> str:
        return ".".join(self.path)


class SeedAction(NamedTuple):
    """What an apply will do about one seeded object."""

    #: "create", "update", "unchanged" or "skip".
    verb: str
    namespace: str
    kind: str
    name: str
    variables: list[str]

    @property
    def identity(self) -> str:
        return f"{self.namespace}/{self.kind}/{self.name}"


class MissingVariablesError(EknError):
    """Seeded objects are absent from the cluster and their variables unset.

    Raised before anything is applied, and listing every missing variable at
    once: bootstrapping a cluster with two seeds must not be two failed
    applies.
    """

    def __init__(self, missing: list[tuple[SeedAction, list[str]]]) -> None:
        self.missing = missing
        lines = [
            "Bootstrap credentials are missing from the environment.",
            "",
        ]
        for action, variables in missing:
            lines.extend(f"  {variable} is not set" for variable in variables)
            lines.append(f"    needed by {action.identity}")
            lines.append("")
        lines.append("Export them and run the apply again. They are read once,")
        lines.append("stored in the cluster, and not needed afterwards.")
        super().__init__("\n".join(lines))


class UnresolvableSeedError(EknError):
    """A seed update cannot preserve a sibling credential.

    Raised when a variable is set and changed, so the object must be applied,
    but another seeded field on it is unset and its live value cannot be read
    back -- a binary value, or a key removed from the live object. Applying
    would write the literal reference over that credential, or drop the field,
    so refuse and name it, as the absent-and-unset case does.
    """

    def __init__(self, unresolvable: list[tuple[SeedAction, list[str]]]) -> None:
        self.unresolvable = unresolvable
        lines = ["A seed update cannot preserve a sibling credential.", ""]
        for action, variables in unresolvable:
            lines.extend(f"  {variable} is unset and its live value cannot be read back" for variable in variables)
            lines.append(f"    on {action.identity}")
            lines.append("")
        lines.append("Export the variable so its field is written, or remove the")
        lines.append("seed if the field is gone from the cluster.")
        super().__init__("\n".join(lines))


def is_supplied(variable: str) -> bool:
    """Whether the environment actually supplies a value for `variable`.

    An exported-but-empty variable does not count. A shell exports one from
    a substitution that produced nothing -- a token read that failed, a
    lookup that returned no rows -- and an empty credential is never what
    anybody meant. Treating it as set is worse than treating it as missing:
    the apply succeeds, the Secret exists, and only the consumer's
    authentication failure hours later says otherwise. Found that way, in
    use.
    """
    return bool(os.environ.get(variable))


def annotated_variables(obj: Manifest) -> list[str]:
    """The variables an object declares, read from its annotations.

    Shallow by design. This is what every caller uses to decide whether an
    object is seeded at all, so that deciding never costs a walk.
    """
    metadata = obj.get("metadata")
    if not isinstance(metadata, dict):
        return []
    annotations = metadata.get("annotations")
    if not isinstance(annotations, dict):
        return []
    indexed: list[tuple[int, str]] = []
    for key, value in annotations.items():
        match = _ANNOTATION_INDEX.match(key)
        if match is not None and isinstance(value, str):
            indexed.append((int(match.group(1)), value))
    return [variable for _, variable in sorted(indexed)]


def is_seeded(obj: Manifest) -> bool:
    """Whether an object declares seeded fields."""
    return bool(annotated_variables(obj))


def _walk(value: JsonValue, path: tuple[str, ...]) -> Iterator[SeedReference]:
    if isinstance(value, str):
        if value.startswith(REFERENCE_PREFIX):
            yield SeedReference(path, value[len(REFERENCE_PREFIX) :])
    elif isinstance(value, dict):
        for key, child in value.items():
            yield from _walk(child, (*path, str(key)))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _walk(child, (*path, str(index)))


def references(obj: Manifest) -> list[SeedReference]:
    """Every reference in one object, with the path it sits at."""
    return list(_walk(obj, ()))


class UnwrappedReferenceError(EknError):
    """Secrets hold an `ekn.envSeed` reference outside `ekn.envSeeded`.

    ekn finds a seeded object by its annotations, so it would apply such a
    Secret with the literal reference as the credential. nixidae/nixidae#1153.
    """

    def __init__(self, found: list[tuple[str, list[SeedReference]]]) -> None:
        self.found = found
        lines = ["These Secrets hold an `ekn.envSeed` reference but are not wrapped in `ekn.envSeeded`:", ""]
        for identity, refs in found:
            lines.append(f"  {identity}")
            lines.extend(f"    {ref.field} = {REFERENCE_PREFIX}{ref.variable}" for ref in refs)
        lines.append("")
        lines.append("Nothing resolves such a reference: the Secret would carry it as its literal value.")
        lines.append("Wrap the object in `ekn.envSeeded`.")
        super().__init__("\n".join(lines))


def unwrapped(objects: Iterable[Manifest]) -> list[tuple[str, list[SeedReference]]]:
    """Each Secret with a reference and no `ekn.dev/env-<n>` annotation, and its references.

    Secrets only: a seed is resolved against a live Secret's `data`, and a
    lookalike string in any other kind is somebody's literal.
    """
    found: list[tuple[str, list[SeedReference]]] = []
    for obj in objects:
        if obj.get("kind") != "Secret" or is_seeded(obj):
            continue
        if refs := references(obj):
            namespace, kind, name = object_key(obj)
            found.append((f"{namespace}/{kind}/{name}", refs))
    return found


def refuse_unwrapped(objects: Iterable[Manifest]) -> None:
    """Raise `UnwrappedReferenceError` if `unwrapped` finds any Secret."""
    if found := unwrapped(objects):
        raise UnwrappedReferenceError(found)


class MisplacedReferenceError(EknError):
    """Seeded objects hold a reference outside the `stringData` of a Secret.

    Only a Secret's values stay out of a diff, and an apply that leaves a
    variable unset reads the live value back from a Secret's base64 `data`.
    In any other field the first prints the value, and the second writes a
    wrong one. nixidae/security#83.
    """

    def __init__(self, found: list[tuple[str, list[SeedReference]]]) -> None:
        self.found = found
        lines = ["These objects hold an `ekn.envSeed` reference outside the `stringData` of a Secret:", ""]
        for identity, refs in found:
            lines.append(f"  {identity}")
            lines.extend(f"    {ref.field} = {REFERENCE_PREFIX}{ref.variable}" for ref in refs)
        lines.append("")
        lines.append("Put the value in the `stringData` of a Secret, and let the object read it from there.")
        super().__init__("\n".join(lines))


def misplaced(objects: Iterable[Manifest]) -> list[tuple[str, list[SeedReference]]]:
    """Each seeded object with a reference outside a Secret's `stringData`, and those references."""
    found: list[tuple[str, list[SeedReference]]] = []
    for obj in objects:
        if not is_seeded(obj):
            continue
        is_secret = obj.get("kind") == "Secret"
        if refs := [ref for ref in references(obj) if not is_secret or ref.path[0] != "stringData"]:
            namespace, kind, name = object_key(obj)
            found.append((f"{namespace}/{kind}/{name}", refs))
    return found


def refuse_misplaced(objects: Iterable[Manifest]) -> None:
    """Raise `MisplacedReferenceError` if `misplaced` finds any object."""
    if found := misplaced(objects):
        raise MisplacedReferenceError(found)


def _set_at(obj: Manifest, path: tuple[str, ...], value: str) -> Manifest:
    """Return a copy of `obj` with `path` set to `value`.

    Structural rather than textual. Substituting into rendered JSON text
    would break on a value holding a quote, a backslash or a newline; setting
    a parsed field has no such failure.
    """
    if not path:
        raise ValueError("cannot replace the whole object")
    head, *rest = path
    updated: dict[str, Any] = dict(obj)
    if rest:
        child = updated.get(head)
        if not isinstance(child, dict):
            raise TypeError(f"cannot descend into {head!r}: not an object")
        updated[head] = _set_at(child, tuple(rest), value)
    else:
        updated[head] = value
    return updated


def substitute(obj: Manifest, values: dict[str, str]) -> Manifest:
    """Replace every reference in `obj` with the value of its variable."""
    result = obj
    for reference in references(obj):
        if reference.variable in values:
            result = _set_at(result, reference.path, values[reference.variable])
    return result


def _resolve(obj: Manifest, values: dict[str, str], live: dict[str, str]) -> tuple[Manifest | None, list[str]]:
    """`obj` with every reference resolved, and the unset ones it could not.

    A set variable takes its new value; an unset one takes the value the
    cluster already holds, so the field reconciles without churning the
    credential and no field is ever applied holding the literal reference.

    The second element lists unset variables whose live value cannot be read
    back -- a binary value, or a key somebody removed from the live object.
    When it is non-empty the first element is None: applying would write the
    literal reference over the credential, or drop the field, so there is
    nothing safe to produce.
    """
    result = obj
    unreadable: list[str] = []
    for reference in references(obj):
        if reference.variable in values:
            result = _set_at(result, reference.path, values[reference.variable])
            continue
        key = reference.path[-1]
        if key not in live:
            unreadable.append(reference.variable)
            continue
        result = _set_at(result, reference.path, live[key])
    return (None if unreadable else result, unreadable)


async def _live_values(obj: Manifest, api: Api) -> dict[str, str] | None:
    """The live object's `stringData`-equivalent values, or None if absent.

    A Secret comes back with base64 `data` rather than the `stringData` that
    was applied, so decode it. Used only to decide whether a set variable
    would actually change anything.
    """
    import base64

    live = await build_object(obj, api)
    try:
        await live.async_refresh()
    except kr8s.NotFoundError:
        return None
    raw = dict(live.raw)
    data = raw.get("data")
    values: dict[str, str] = {}
    if isinstance(data, dict):
        for key, encoded in data.items():
            if isinstance(encoded, str):
                try:
                    values[str(key)] = base64.b64decode(encoded).decode()
                except (ValueError, UnicodeDecodeError):
                    # A binary value is simply not comparable; leave it out
                    # and let the "would this change anything" test say yes.
                    continue
    return values


def _would_change(obj: Manifest, live: dict[str, str], values: dict[str, str]) -> bool:
    """Whether substituting `values` would change the live object."""
    for reference in references(obj):
        if reference.variable not in values:
            continue
        # `stringData.password` is applied, `data.password` is stored.
        key = reference.path[-1]
        if live.get(key) != values[reference.variable]:
            return True
    return False


def _verb_for(obj: Manifest, live: dict[str, str] | None, values: dict[str, str]) -> str:
    """Which of the four cases a seeded object is in. See `resolve`'s table."""
    if live is None:
        return "create"
    if not values:
        # The steady state, and where a seed spends its whole life after the
        # bootstrap.
        return "skip"
    if _would_change(obj, live, values):
        return "update"
    return "unchanged"


class SeedPlan(NamedTuple):
    """The apply set, rewritten, plus what happened to each seed."""

    objects: list[Manifest]
    actions: list[SeedAction]

    @property
    def protected(self) -> set[ObjectKey]:
        """Identities pruning must not delete, because this run could not produce them.

        Every seeded object whose variables are not all set. Absence from the
        apply set normally means "removed from the configuration"; for these it
        means "there was nothing safe to write", and a delete is the wrong
        answer to that.

        Deliberately wider than the objects `resolve` actually dropped. A
        credential is exported once, at bootstrap, and gone from the
        environment ever after -- so the steady state is precisely the state in
        which nobody can recreate what a prune removes. The cost of protecting
        one object too many is that a genuinely deleted seed lingers until
        someone exports its variable again; the cost of protecting one too few
        is an unrecoverable credential.
        """
        return {
            ObjectKey(action.namespace, action.kind, action.name)
            for action in self.actions
            if not all(os.environ.get(variable) for variable in action.variables)
        }


async def resolve(objects: Iterable[Manifest], *, api: Api) -> SeedPlan:
    """Decide what to do with every seeded object, before anything applies.

    Four cases, and exactly one of them is an error:

    ==================  ==========================  =========================
    .                   variable set                variable unset
    ==================  ==========================  =========================
    not in cluster      substitute and create       abort, listing them all
    in cluster          equal is a no-op, different  skip, leave it alone
                        substitutes and updates
    ==================  ==========================  =========================

    The cells are per variable, and one object can hold several references.
    "update" with one variable set and a sibling unset takes both cells at
    once: the set field is substituted, and the unset field keeps the live
    credential, exactly as a pure skip does.

    "In cluster, variable unset" is the steady state, not an edge case: a
    seed is exported once, applied once, and dropped, so every apply after
    the bootstrap takes that cell.

    A seeded object the cluster already holds is applied with the credential
    the cluster already holds for every field left alone, NOT with the
    rendered reference and NOT by being dropped. `ssa_apply` is a real
    server-side apply under field manager `ekn`, and server-side apply deletes
    fields that manager previously owned and then omits -- so applying the
    rendered object (whose field still holds the reference) would overwrite
    the live credential with the literal `$ekn:env:VARNAME`, and omitting the
    field would delete it. Writing the live value back does neither, and lets
    every other field of the object reconcile. `_resolve` below does both
    halves.

    When a field left alone cannot be read back -- a binary value, or a key
    somebody removed -- there is nothing to write. "skip" and "unchanged" then
    drop the object, because the only field at stake is one this apply would
    leave alone anyway. "update" instead raises: the operator supplied a value
    to rotate, so refusing is better than silently not applying it.

    Raises:
        UnwrappedReferenceError: a Secret holds a reference without the
            annotations `ekn.envSeeded` writes.
        MisplacedReferenceError: a seeded object holds a reference outside
            the `stringData` of a Secret.
        MissingVariablesError: a seeded object is absent and its variables
            unset, so it cannot be created.
        UnresolvableSeedError: an update cannot preserve an unset sibling
            whose live value cannot be read back.
    """
    objects = list(objects)
    refuse_unwrapped(objects)
    refuse_misplaced(objects)
    planned: list[Manifest] = []
    actions: list[SeedAction] = []
    missing: list[tuple[SeedAction, list[str]]] = []
    unresolvable: list[tuple[SeedAction, list[str]]] = []

    for obj in objects:
        variables = annotated_variables(obj)
        if not variables:
            planned.append(obj)
            continue

        namespace, kind, name = object_key(obj)
        values = {variable: value for variable in variables if (value := os.environ.get(variable))}
        unset = [variable for variable in variables if variable not in values]
        live = await _live_values(obj, api)
        verb = _verb_for(obj, live, values)

        action = SeedAction(verb=verb, namespace=namespace, kind=kind, name=name, variables=variables)
        if live is None and unset:
            missing.append((action, unset))
            continue
        if verb == "create":
            # No unset variable here: `live is None` with one aborts above, so
            # every reference has a value to take.
            planned.append(substitute(obj, values))
            actions.append(action)
            continue

        # "update", "unchanged" and "skip": the object is in the cluster, so
        # `live` is not None. Set variables take their new value and unset ones
        # keep the live credential, so the apply is a no-op for every seeded
        # field left alone and ordinary for the rest -- a Secret's `url` or
        # `username` is exactly what somebody edits next and expects to
        # reconcile. No field is ever applied holding the literal reference,
        # which server-side apply under manager `ekn` would write over the
        # live credential (nixidae/security#42).
        resolved, unreadable = _resolve(obj, values, live) if live is not None else (None, [])
        if resolved is not None:
            planned.append(resolved)
            actions.append(action)
            continue
        if verb == "update":
            # A set variable changed, so the object must be applied, but an
            # unset sibling's live value cannot be read back. Applying would
            # clobber that credential with the literal reference or drop the
            # field, so refuse and name it rather than do either silently.
            unresolvable.append((action, unreadable))
            continue
        # "skip" and "unchanged" leave every credential alone, so an unreadable
        # field means there is nothing to write: leave the object out entirely.
        actions.append(action)

    if missing:
        raise MissingVariablesError(missing)
    if unresolvable:
        raise UnresolvableSeedError(unresolvable)

    return SeedPlan(objects=planned, actions=actions)


class SeedRow(NamedTuple):
    """One variable a configuration expects, and what is known about it."""

    variable: str
    namespace: str
    kind: str
    name: str
    field: str
    is_set: bool
    #: True, False, or None when no cluster was reachable.
    in_cluster: bool | None

    @property
    def identity(self) -> str:
        return f"{self.namespace}/{self.kind}/{self.name}"


def describe(objects: Iterable[Manifest]) -> list[SeedRow]:
    """Every variable the given objects expect, without touching a cluster.

    The field comes from the reference itself, so it cannot drift from where
    the value will actually land. A variable an object declares but never
    references reports an empty field rather than being dropped: that
    mismatch is worth seeing.
    """
    rows: list[SeedRow] = []
    for obj in objects:
        variables = annotated_variables(obj)
        if not variables:
            continue
        namespace, kind, name = object_key(obj)
        fields = {reference.variable: reference.field for reference in references(obj)}
        rows.extend(
            SeedRow(
                variable=variable,
                namespace=namespace,
                kind=kind,
                name=name,
                field=fields.get(variable, ""),
                is_set=is_supplied(variable),
                in_cluster=None,
            )
            for variable in variables
        )
    return rows


async def inspect(rows: Iterable[SeedRow], *, api: Api | None) -> list[SeedRow]:
    """Fill in `in_cluster` for each row, when a cluster is reachable.

    One lookup per object rather than per variable, and `None` throughout
    when there is no cluster -- "unknown" and "absent" are different answers,
    and an operator bringing up a new cluster needs to tell them apart.
    """
    rows = list(rows)
    if api is None:
        return rows
    present: dict[ObjectKey, bool] = {}
    result: list[SeedRow] = []
    for row in rows:
        key = ObjectKey(row.namespace, row.kind, row.name)
        if key not in present:
            probe: Manifest = {
                "apiVersion": "v1",
                "kind": row.kind,
                "metadata": {"name": row.name, "namespace": row.namespace},
            }
            present[key] = await _live_values(probe, api) is not None
        result.append(row._replace(in_cluster=present[key]))
    return result


def table(rows: Iterable[SeedRow]) -> str:
    """Render seed rows as a plain table.

    `ekn secrets` exists to be read, and its columns are wide -- a variable
    name beside a namespace/kind/name. One structured log line per seed is
    legible for one seed and stops being so at five.

    `in_cluster` is "?" when no cluster was reachable, because unknown and
    absent are different answers.
    """
    rows = list(rows)
    header = ("VARIABLE", "OBJECT", "FIELD", "SET", "IN CLUSTER")
    body = [
        (
            row.variable,
            row.identity,
            row.field,
            "yes" if row.is_set else "no",
            "?" if row.in_cluster is None else ("yes" if row.in_cluster else "no"),
        )
        for row in rows
    ]
    widths = [max(len(cell) for cell in column) for column in zip(header, *body, strict=False)]
    lines = [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in (header, *body)
    ]
    return "\n".join(lines)


def report(actions: Iterable[SeedAction]) -> None:
    """Say what happened to each seed, by name and never by value.

    A seed is meant to be exported once and then dropped, and that only works
    if the operator can confirm the value reached the cluster.
    """
    for action in actions:
        _log.info(
            "seed",
            verb=action.verb,
            object=action.identity,
            variables=",".join(action.variables),
        )


__all__ = [
    "ANNOTATION_PREFIX",
    "REFERENCE_PREFIX",
    "MisplacedReferenceError",
    "MissingVariablesError",
    "SeedAction",
    "SeedPlan",
    "SeedReference",
    "SeedRow",
    "UnresolvableSeedError",
    "UnwrappedReferenceError",
    "annotated_variables",
    "describe",
    "inspect",
    "is_seeded",
    "is_supplied",
    "misplaced",
    "references",
    "refuse_misplaced",
    "refuse_unwrapped",
    "report",
    "resolve",
    "substitute",
    "table",
    "unwrapped",
]
