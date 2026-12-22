from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

import structlog
import yaml

from ekn import seeds
from ekn.errors import EknError
from ekn.manifestyaml import dump_manifest

if TYPE_CHECKING:
    from collections.abc import Sequence

    from huggorm.jsonprimop import JsonValue

    # Type-only for a reason that outlives the annotation: ekn.eval imports
    # `load_raw_manifest` from this module at the top level, so a real import
    # of `ekn.eval` here would be a circular one.
    from kappy.apply import Manifest

    from ekn.eval import GitOpsManifestsResult, GitOpsTargetEntry


_log = structlog.get_logger()


class GitOpsTargetError(EknError, ValueError):
    """Raised when Nix-produced GitOps routing data is invalid."""


@dataclass(frozen=True)
class GitOpsTarget:
    path: str


def load_raw_manifest(path: str) -> Manifest:
    """Read a `kubernetes.rawFiles` entry from disk and parse it -- in
    Python, not Nix. `yaml.safe_load` parses JSON too (JSON is a YAML
    subset) and, unlike `builtins.toJSON`, never reorders keys: Python
    dicts are insertion-ordered, and the loader inserts each key in the
    order it appears in the source document. That's the entire point of
    `rawFiles` -- see its description in easykubenix's kubernetes.nix.
    """
    data: JsonValue = yaml.load(Path(path).read_text(), Loader=yaml.CSafeLoader)
    if not isinstance(data, dict):
        raise GitOpsTargetError(f"raw manifest {path!r} must be a JSON/YAML object")
    return data


def resolved_targets(gitops_targets: dict[str, GitOpsTargetEntry]) -> dict[GitOpsTarget, list[Manifest]]:
    """Turn `kubernetes.deploymentUnits` (already joined by the Nix module) into
    `{GitOpsTarget: [manifest, ...]}`.

    The Nix side (`kubernetes.deploymentUnits`) has already resolved each
    object's `ekn.deploymentUnit` name against `deployment.units` and grouped
    objects by target name -- there is no index/lookup left to build here,
    just a merge for the (unusual but valid) case of two named targets
    sharing the same path. Each entry is already validated (see
    `ekn.eval.GitOpsTargetEntry`) by the time it reaches here. The branch
    these all land on is instance-wide
    (`deployment.deployBranch`/`deployment.sourceBranch`), not part of a target --
    targets are pure path-routing.

    Each target's `rawFiles` (paths only, per easykubenix) are read and
    parsed here and appended to the same manifest list `objects` populates
    -- from here on a raw-file-sourced manifest is just a dict like any
    other; `flatten_manifests` writes it via the same YAML emitter
    either way, which is what actually preserves
    its order (parsed-from-file dicts already have the right order;
    Nix-evaluated ones don't, but weren't order-sensitive to begin with).
    """
    result: defaultdict[GitOpsTarget, list[Manifest]] = defaultdict(list)
    for entry in gitops_targets.values():
        target = GitOpsTarget(path=entry.target.path)
        result[target].extend(entry.objects)
        result[target].extend(load_raw_manifest(p) for p in entry.raw_files)
    return dict(result)


def flatten_manifests(  # noqa: C901 -- tracked complexity/arg-count debt, nixidae/nixidae#2027
    data: Sequence[JsonValue],
    subdir: str = "./",
    kustomize: bool = False,
    *,
    skip_crds: bool = False,
) -> list[tuple[str, str]]:
    """Render a list of manifests to `(path, yaml_content)` pairs, optionally
    alongside a kustomize `kustomization.yaml` (plus a ksops generator for any
    manifest carrying a `sops` key). Pure YAML/kustomize rendering -- no git
    involvement, which is why this lives here rather than in git.py."""
    if not isinstance(data, list):
        raise TypeError(f"expected list, got {type(data).__name__}")

    base = PurePosixPath(subdir)
    files: list[tuple[str, str]] = []
    resources: list[str] = []
    generators: list[str] = []

    for manifest in data:
        if not isinstance(manifest, dict):
            continue
        metadata = manifest.get("metadata")
        kind = manifest.get("kind")
        if not isinstance(metadata, dict) or not isinstance(kind, str):
            continue
        if skip_crds and kind == "CustomResourceDefinition":
            continue
        namespace = metadata.get("namespace", "none")
        name = metadata.get("name")
        if not isinstance(namespace, str) or not isinstance(name, str):
            continue
        path = base / namespace / kind / f"{name}.yaml"
        # Direct events save 28% serialization CPU on 1,625 SOLID objects (#62).
        yaml_content = dump_manifest(manifest)
        files.append((str(path), yaml_content))

        if not kustomize:
            continue
        rel_path = str(path.relative_to(base))
        if isinstance(manifest.get("sops"), dict):
            generator_path = base / namespace / kind / f"{name}.ksops-generator.yaml"
            generator_name = f"{namespace}-{kind.lower()}-{name}-ksops"
            generator_content = dump_manifest(
                {
                    "apiVersion": "viaduct.ai/v1",
                    "kind": "ksops",
                    "metadata": {
                        "name": generator_name,
                        "annotations": {
                            "config.kubernetes.io/function": "exec:\n  path: ksops\n",
                        },
                    },
                    # Relative to the kustomization root (where kustomize
                    # invokes the ksops KRM function from), not to the
                    # generator file's own directory -- a bare "{name}.yaml"
                    # here fails at kustomize-build time with "no such file
                    # or directory" once the generator and plain file live
                    # in a subdirectory (namespace/kind/), which is always.
                    "files": [rel_path],
                },
            )
            files.append((str(generator_path), generator_content))
            generators.append(str(generator_path.relative_to(base)))
        else:
            resources.append(rel_path)

    if kustomize:
        kustomization: dict[str, Any] = {
            "apiVersion": "kustomize.config.k8s.io/v1beta1",
            "kind": "Kustomization",
        }
        if resources:
            kustomization["resources"] = resources
        if generators:
            kustomization["generators"] = generators
        kustomization_content = dump_manifest(kustomization)
        files.append((str(base / "kustomization.yaml"), kustomization_content))

    return files


def branches(result: GitOpsManifestsResult) -> tuple[str, str | None]:
    """Read the instance-wide `(deployBranch, sourceBranch)` pair.

    One pair per easykubenix instance -- an "environment" is just whichever
    `--file`/`--flake`+`--attr` entrypoint you evaluate, so there is no
    separate environment concept here. `sourceBranch` is `None` when the
    dual-commit source-snapshot feature is disabled for this instance.
    Validated by `GitOpsBranches` (see eval.py) at evaluation time, so
    there's nothing left to check here.
    """
    branch_config = result.config.git_ops
    return branch_config.deploy_branch, branch_config.source_branch


def _identity(manifest: Manifest, path: str) -> str:
    metadata = manifest.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    namespace = metadata.get("namespace") or "none"
    return f"{path}: {namespace}/{manifest.get('kind')}/{metadata.get('name')}"


def without_seeded(manifests: list[Manifest], path: str) -> tuple[list[Manifest], list[str]]:
    """The manifests safe to commit, and a description of each one withheld.

    **A seeded object must not reach a branch another applier reads.** It
    carries `$ekn:env:VARNAME` where a credential goes, and only `ekn`
    resolves that. A controller syncing the committed file applies the
    sentinel as the literal value, over the credential `ekn kubeapply` had
    already put there -- and nothing in the file distinguishes the two,
    because staying schema-valid is the whole point of a string sentinel.

    `kubernetes.generatedExportable` states this rule, but
    `kubernetes.deploymentUnits` reads `generated` rather than that, so a
    unit whose own `modules` render a seeded Secret went straight past it.
    The `seededGitOpsObjects` assertion misses the same case: it fires on an
    object *routed* to a unit, and a unit's own modules route nothing.
    Issue #14.

    The field itself keeps the object, deliberately. `ekn kubeapply --target
    <name>` has to apply it -- delivering that credential is the whole
    reason seeds exist. Only what gets written to a branch is filtered.

    A Secret with a reference and no annotation is refused, not withheld:
    withholding it would delete it from the branch (`seeds.unwrapped`).
    """
    try:
        seeds.refuse_unwrapped(manifests)
    except seeds.UnwrappedReferenceError as exc:
        raise GitOpsTargetError(f"{path}: {exc}") from exc
    committable: list[Manifest] = []
    withheld: list[str] = []
    for manifest in manifests:
        if seeds.is_seeded(manifest):
            withheld.append(_identity(manifest, path))
        else:
            committable.append(manifest)
    return committable, withheld


def is_crd_file(path: str) -> bool:
    """Identify CRD manifests and generators in the generated namespace/kind/name layout."""
    parsed = PurePosixPath(path)
    return parsed.parent.name == "CustomResourceDefinition" and parsed.suffix in (".yaml", ".yml")


def without_crd_references(content: str) -> str | None:
    """Remove generated CRD references, omitting an empty generated kustomization."""
    document = yaml.load(content, Loader=yaml.CSafeLoader)
    if not isinstance(document, dict):
        return content
    changed = False
    for field in ("resources", "generators"):
        entries = document.get(field)
        if not isinstance(entries, list):
            continue
        kept = [entry for entry in entries if not (isinstance(entry, str) and is_crd_file(entry))]
        if kept == entries:
            continue
        changed = True
        if kept:
            document[field] = kept
        else:
            del document[field]
    if document == {"apiVersion": "kustomize.config.k8s.io/v1beta1", "kind": "Kustomization"}:
        return None
    return dump_manifest(document) if changed else content


def file_groups(result: GitOpsManifestsResult, *, skip_crds: bool = False) -> list[tuple[str, str]]:
    """Merge every GitOps target's rendered objects into one file list.

    Targets are pure path-routing (`deployment.units.<name>.path`) -- there is
    only one `(deployBranch, sourceBranch)` pair per instance (see
    `branches`), so there is nothing left to group by branch here.

    Seeded objects are left out -- see `without_seeded`.
    """
    gitops_targets = result.config.kubernetes.gitops_targets
    # An empty set is not an error here any more. A `tf`-only instance routes
    # no Kubernetes object at all and still has something to commit, so the
    # "nothing to commit" check belongs where both sources are known -- see
    # `release.gitops_files`.
    routed = resolved_targets(gitops_targets)

    files: dict[str, str] = {}
    withheld: list[str] = []
    for target, target_manifests in routed.items():
        committable, target_withheld = without_seeded(target_manifests, target.path)
        withheld.extend(target_withheld)
        for path, content in flatten_manifests(committable, target.path, kustomize=True, skip_crds=skip_crds):
            existing = files.get(path)
            if existing is not None and existing != content:
                raise GitOpsTargetError(f"conflicting generated content for {path}")
            files[path] = content
    if withheld:
        listed = "\n".join(f"  {entry}" for entry in withheld)
        # Said out loud, because the branch is rewritten from this list: an
        # object left out of it is deleted from the branch on this commit,
        # not merely not-added.
        _log.warning(
            "not committing seeded object(s) -- only `ekn kubeapply` can resolve "
            f"`$ekn:env:` references, and a controller syncing the file would apply the "
            f"sentinel over the live credential. They are removed from the branch if "
            f"present.\n{listed}"
        )
    return list(files.items())


__all__ = [
    "GitOpsTarget",
    "GitOpsTargetError",
    "branches",
    "file_groups",
    "flatten_manifests",
    "is_crd_file",
    "load_raw_manifest",
    "resolved_targets",
    "without_crd_references",
    "without_seeded",
]
