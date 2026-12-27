from __future__ import annotations

import copy
import difflib
import os
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import kr8s
import yaml
from kappy.apply import build_object, ssa_apply
from kappy.converge import Disposition, classify, diagnose, recreate_refusal

from ekn import seeds

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from huggorm.jsonprimop import JsonValue
    from kappy.apply import Manifest, Prunable
    from kr8s.asyncio import Api  # kr8s.asyncio.api() returns this, not kr8s.Api

# Fields the API server/controllers own, not us -- present on every live
# object and every dry-run-applied result regardless of whether the spec
# actually changed. Diffing these would just be noise on top of the real
# question ("what would this apply change").
_NOISY_METADATA_KEYS = (
    "managedFields",
    "resourceVersion",
    "generation",
    "uid",
    "creationTimestamp",
    "selfLink",
)


#: What a Secret value is replaced by in diff output.
_REDACTED = "<redacted>"

#: The predicted side of a Secret value an apply would change. Distinct from
#: `_REDACTED` so the diff flags the key, never the value.
_REDACTED_CHANGED = "<redacted: changed>"

#: A Secret's credential-bearing sections. Everything else of a Secret (its
#: `type`, labels, annotations) is not a credential and diffs normally.
_SECRET_SECTIONS = ("data", "stringData")

#: How SOPS starts each value it encrypts.
_SOPS_CIPHERTEXT = "ENC["

_MISSING = object()


def _secret_values(obj: Manifest | None) -> dict[tuple[str, str], Any]:
    """Every `data`/`stringData` value of a Secret, keyed by (section, key)."""
    values: dict[tuple[str, str], Any] = {}
    if obj is None:
        return values
    for section in _SECRET_SECTIONS:
        block = obj.get(section)
        if isinstance(block, dict):
            for key, value in block.items():
                values[(section, key)] = value
    return values


def _redact_secret(
    live: Manifest | None,
    predicted: Manifest,
    *,
    unchanged: frozenset[str],
) -> tuple[Manifest | None, Manifest]:
    """Blank every `data`/`stringData` value of a Secret, on both sides.

    No credential -- base64 or plaintext -- reaches the diff: each value
    becomes a constant. A key present on both sides whose stored value differs
    reads `_REDACTED_CHANGED` on the predicted side, so the diff still names
    the key an apply would change, never its value. A key an apply only adds or
    removes is already a `+`/`-` line, so it stays `_REDACTED`.

    A field in `unchanged` is an unset seeded sibling: an apply reconciles it
    from the live value rather than changing it (nixidae/security#42), and the
    predicted spec still holds its literal reference, so it always reads
    unchanged.

    The live `data` comes back base64-encoded and the predicted side, from a
    server-side-apply dry run, the same way; the equality test is of those
    stored values.
    """
    live_values = _secret_values(live)

    def mark(section: str, key: str, value: Any) -> str:
        if key in unchanged:
            return _REDACTED
        prior = live_values.get((section, key), _MISSING)
        if prior is not _MISSING and prior != value:
            return _REDACTED_CHANGED
        return _REDACTED

    redacted_live = None if live is None else _blank(live, lambda _section, _key, _value: _REDACTED)
    return redacted_live, _blank(predicted, mark)


def _blank(obj: Manifest, mark: Callable[[str, str, Any], str]) -> Manifest:
    result = dict(obj)
    for section in _SECRET_SECTIONS:
        block = result.get(section)
        if isinstance(block, dict):
            result[section] = {key: mark(section, key, value) for key, value in block.items()}
    return result


def _normalize(raw: Any) -> Manifest:
    # `APIObject.raw` is a python-box `Box`, not a plain dict -- PyYAML
    # doesn't know how to render it and falls back to a `!!python/object`
    # tag. `to_dict()` (a no-op for already-plain dicts, e.g. a dry-run
    # apply's response) recursively unwraps it first.
    to_dict = getattr(raw, "to_dict", None)
    obj: Manifest = to_dict() if to_dict is not None else raw
    obj = copy.deepcopy(obj)
    obj.pop("status", None)
    metadata = obj.get("metadata")
    if isinstance(metadata, dict):
        for key in _NOISY_METADATA_KEYS:
            metadata.pop(key, None)
        annotations = metadata.get("annotations")
        if isinstance(annotations, dict):
            annotations.pop("kubectl.kubernetes.io/last-applied-configuration", None)
    return obj


def _emit(obj: Manifest) -> str:
    return yaml.dump(obj, default_flow_style=False, sort_keys=True)


def _object_label(spec: Manifest) -> str:
    metadata_value: JsonValue = spec.get("metadata") or {}
    metadata: Manifest = metadata_value if isinstance(metadata_value, dict) else {}
    namespace = metadata.get("namespace", "none")
    kind = spec.get("kind", "?")
    name = metadata.get("name", "?")
    return f"{namespace}/{kind}/{name}"


def _is_missing_namespace_error(exc: kr8s.ServerError) -> bool:
    """True for the specific 404 a dry-run apply gets when the object's own
    *namespace* doesn't exist yet -- e.g. a fresh bootstrap target where the
    Namespace object is itself one of the objects being diffed/applied.
    Distinct from the object itself being 404 (kr8s.NotFoundError, from
    async_refresh) -- this one comes from the raw dry-run PATCH, which
    doesn't get that translation.
    """
    response = exc.response
    if response is None or response.status_code != HTTPStatus.NOT_FOUND:
        return False
    try:
        body: JsonValue = response.json()
    except ValueError:
        return False
    if not isinstance(body, dict):
        return False
    details = body.get("details")
    return isinstance(details, dict) and details.get("kind") == "namespaces"


def _resolve_seeds(spec: Manifest, label: str) -> tuple[Manifest, frozenset[str], str | None]:
    """Resolve a seeded object for diffing, keyed on the variable like the apply.

    Returns the object to compare, the fields that must read unchanged, and a
    note that replaces the whole diff (every variable unset, so an apply would
    neither update nor remove the seed and there is nothing to report).

    A mix of set and unset leaves the unset references literal after
    substitution; an apply reconciles those fields from the live value
    (nixidae/security#42), so they must not read as changed.
    """
    variables = seeds.annotated_variables(spec)
    if not variables:
        return spec, frozenset(), None
    if not any(seeds.is_supplied(variable) for variable in variables):
        return spec, frozenset(), f"# {label}: seeded, not compared ({', '.join(variables)} not set)\n"
    # The substituted object is exactly what an apply would send.
    spec = seeds.substitute(spec, {v: os.environ[v] for v in variables if seeds.is_supplied(v)})
    # After substitution only the unset references remain literal.
    unchanged = frozenset(reference.path[-1] for reference in seeds.references(spec) if reference.path)
    return spec, unchanged, None


def _encrypted_note(label: str, kind: Any, live: Manifest | None, predicted: Manifest) -> str:
    """A one-line note for a flagged object, or "" when an apply would not
    change it.

    A SOPS-decrypted object holds a credential in some field, and which field
    is not knowable here -- the `sops:` marker is gone and list indices move
    under server-side merge. So fail closed: hide every value and say only
    whether an apply would change the object. nixidae/security#68.
    """
    kind_text = kind if isinstance(kind, str) else "object"
    if live is None:
        return f"# {label}: SOPS-encrypted {kind_text}, would be created (values hidden)\n"
    if live != predicted:
        return f"# {label}: SOPS-encrypted {kind_text}, would change (values hidden)\n"
    return ""


def _has_ciphertext(value: JsonValue) -> bool:
    if isinstance(value, str):
        return value.startswith(_SOPS_CIPHERTEXT)
    if isinstance(value, dict):
        return any(_has_ciphertext(child) for child in value.values())
    if isinstance(value, list):
        return any(_has_ciphertext(child) for child in value)
    return False


def hidden_whole(source: Manifest) -> bool:
    """Whether the diff must hide every value of *source*, an object as it was before decryption.

    True for each SOPS-encrypted object, except a Secret whose encrypted
    values are all in `data` and `stringData`: the diff blanks those two field
    by field. An encrypted annotation of a Secret is outside them.
    nixidae/security#68, nixidae/security#83.
    """
    if not isinstance(source.get("sops"), dict):
        return False
    if source.get("kind") != "Secret":
        return True
    # `sops` itself holds ciphertext always: the MAC of the document.
    return any(_has_ciphertext(value) for key, value in source.items() if key not in (*_SECRET_SECTIONS, "sops"))


def _immutable_note(label: str, spec: Manifest, exc: kr8s.ServerError) -> str:
    """What an apply does with an object whose change the server refuses because a field is immutable.

    It names the fields only: the server's message holds their values, and one may be a credential.
    """
    fields = ", ".join(dict.fromkeys(cause.field_path for cause in diagnose(exc).causes if cause.field_path))
    changed = f"changes {fields}" if fields else "changes an immutable field"
    refusal = recreate_refusal(spec)
    if refusal is None:
        return f"# {label}: would be deleted and created again, {changed}\n"
    return f"# {label}: the apply would fail, {changed} ({refusal})\n"


async def cluster_diff(
    objects: list[Manifest],
    *,
    api: Api,
    field_manager: str,
    skip_crds: bool = False,
    encrypted: frozenset[str] = frozenset(),
) -> str:
    """Diff `objects` against the live cluster: for each, compute what a
    real `ssa_apply` would produce (via a server-side-apply dry run) and
    unified-diff it against the object's current live state (empty if it
    doesn't exist yet). Doesn't apply, prune, or wait on anything -- purely
    a preview of what `ekn kubeapply`/`ekn validate` would actually change.
    With `skip_crds`, CRDs are excluded before discovery, live reads, and dry runs.

    `field_manager` is the one the apply uses: the server removes a field only
    when its owner stops sending it, so under another name a volume that changes
    its type is refused for having two.

    `encrypted` holds the labels of the objects that `hidden_whole` picks: each
    has every value hidden behind a one-line note. Any other Secret is blanked
    field by field.

    Raises:
        seeds.MisplacedReferenceError: a seeded object holds a reference
            outside the `stringData` of a Secret, so its value would print.
    """
    objects = list(objects)
    seeds.refuse_misplaced(objects)
    chunks: list[str] = []
    for spec in sorted(objects, key=_object_label):
        if skip_crds and spec.get("kind") == "CustomResourceDefinition":
            continue
        label = _object_label(spec)

        spec, unchanged_fields, skip_note = _resolve_seeds(spec, label)
        if skip_note is not None:
            chunks.append(skip_note)
            continue

        chunks.append(
            await _diff_one(
                spec,
                api=api,
                field_manager=field_manager,
                unchanged_fields=unchanged_fields,
                encrypted=encrypted,
            )
        )

    return "".join(chunks)


async def _diff_one(
    spec: Manifest,
    *,
    api: Api,
    field_manager: str,
    unchanged_fields: frozenset[str],
    encrypted: frozenset[str],
) -> str:
    """The diff chunk for one object: a unified diff, a one-line note, or ""."""
    label = _object_label(spec)
    # A kind whose CRD hasn't landed on this cluster yet (e.g. a fresh
    # bootstrap target that hasn't been applied yet) can't be resolved to a
    # plural/namespaced REST endpoint at all -- kr8s's own discovery raises
    # ValueError for it, distinct from the object itself just not existing
    # (kr8s.NotFoundError, handled below). Surface this per-object instead of
    # aborting the whole diff.
    try:
        live_obj = await build_object(spec, api)
    except ValueError as exc:
        return f"# {label}: cannot diff -- {exc} (kind not yet registered on this cluster; its CRD would need to apply first)\n"

    try:
        await live_obj.async_refresh()
        live_norm: Manifest | None = _normalize(live_obj.raw)
    except kr8s.NotFoundError:
        live_norm = None

    desired_obj = await build_object(spec, api)
    try:
        predicted = await ssa_apply(desired_obj, field_manager=field_manager, dry_run=True)
    except kr8s.ServerError as exc:
        if classify(exc) is Disposition.RECREATE:
            return _immutable_note(label, spec, exc)
        if not _is_missing_namespace_error(exc):
            raise
        # The server can't compute a merged/defaulted result against a
        # namespace that doesn't exist yet -- fall back to the desired spec
        # itself so this still reads as "would be newly created" (matching the
        # plain new-object case) instead of aborting.
        predicted = spec
    predicted_norm = _normalize(predicted)

    if label in encrypted:
        # Hide every value, note only whether an apply would change the object.
        # nixidae/security#68.
        return _encrypted_note(label, spec.get("kind"), live_norm, predicted_norm)
    # A Secret must never print its credentials, seeded or not: in CI stdout is
    # the job log. nixidae/security#61.
    if spec.get("kind") == "Secret":
        live_norm, predicted_norm = _redact_secret(live_norm, predicted_norm, unchanged=unchanged_fields)

    live_yaml = "" if live_norm is None else _emit(live_norm)
    predicted_yaml = _emit(predicted_norm)
    if live_yaml == predicted_yaml:
        return ""

    diff = difflib.unified_diff(
        live_yaml.splitlines(keepends=True),
        predicted_yaml.splitlines(keepends=True),
        fromfile=f"live/{label}",
        tofile=f"predicted/{label}",
    )
    return "".join(diff)


def prune_text(prunes: Iterable[Prunable]) -> str:
    """One line for each object that a prune would delete."""
    return "".join(
        f"# {'/'.join(item.key)}: would be deleted, not in the configuration"
        + (f" (unit {item.unit})\n" if item.unit else "\n")
        for item in prunes
    )


__all__ = ["cluster_diff", "hidden_whole", "prune_text"]
