from __future__ import annotations

import cProfile
import json
import os
import pstats
import sys
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from os import PathLike
from pathlib import Path as _SyncPath
from typing import TYPE_CHECKING, Annotated, Any, Protocol, cast
from urllib.parse import SplitResult, urlsplit

import anyio
import structlog
from anyio import Path
from huggorm.errors import NixError
from huggorm.fod import (
    derivation_name_from_path,
    extract_fod_hash_mismatch,
    extract_unique_fod_hash_mismatch,
    find_fod_hash_literal,
    replace_fod_hash,
)
from pydantic import BaseModel, Field, StringConstraints

from ekn import nix, storeplaceholders, tracing
from ekn.engine import FIELD_MANAGER, UNIT_LABEL
from ekn.errors import EknError
from ekn.gitops import load_raw_manifest
from ekn.storecheck import STORE_DIR, store_paths_in_text
from ekn.tofuschema import shipped_units

# `JsonValue` is type-only despite the pydantic models below: it is used in
# plain function signatures, never in a model field, so nothing resolves it
# at runtime. `runtime-evaluated-base-classes` in ruff-strict.toml is what
# keeps that distinction enforced if a field ever does use it.
if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator, Iterable, Sequence

    from huggorm import StorePath
    from huggorm.jsonprimop import JsonValue
    from opentelemetry.util.types import AttributeValue

# Every `_evaluator()` call anywhere below reads these -- letting `ekn deploy`
# turn on verbosity/print-build-logs for its whole Validate -> cache-push ->
# Commit chain (each step opens its own evaluator) without threading extra
# parameters through every `evaluate_*` helper's signature.
# "warn", not "error", and `ekn.nix` never goes below warn either: at "error" a
# `builtins.warn` -- and with it every `config.warnings` entry and every
# `mkRenamedOptionModule` deprecation notice -- is discarded inside Nix.
# `nix.print_warning` prints them. Everything above warn is still suppressed,
# so this adds no progress chatter.
_log = structlog.get_logger()
_VERBOSITY: ContextVar[str] = ContextVar("_verbosity", default="warn")
_PRINT_BUILD_LOGS: ContextVar[bool] = ContextVar("_print_build_logs", default=False)
_BUILD_STORE: ContextVar[str | None] = ContextVar("_build_store", default=None)


_NonEmptyStr = Annotated[str, StringConstraints(min_length=1)]


class _OutPathInfo(BaseModel):
    out_path: str = Field(alias="outPath")


class _GitOpsTargetRef(BaseModel):
    """`deployment.units.<name>` as it reaches Python -- see easykubenix's
    gitops.nix, which narrows the submodule to the fields that survive
    serialization. Only `path` is read on the render path; `fieldManager` is
    read on the apply path (see `_unpack_gitops_target`)."""

    path: _NonEmptyStr


class TofuUnit(BaseModel):
    """Validated `deployment.tofuUnits` entry -- one `class = "tf"` deployment
    unit, as `ekn.tofu` needs it.

    `config_file`, `json_schema` and `tofu` are store paths. Nix produces them without
    building them, so `evaluate_tofu_units` realises both before anything here
    is used; a path that has not been realised does not exist on disk.

    Deliberately a separate model from `GitOpsTargetEntry` rather than a wider
    version of it. That one requires `objects`, and three consumers read
    `.objects` off it -- widening the Kubernetes schema so half its entries
    carry none would cost each of them a branch and buy nothing.
    """

    name: _NonEmptyStr
    config_file: _NonEmptyStr = Field(alias="configFile")
    json_schema: _NonEmptyStr = Field(alias="jsonSchema")
    tofu: _NonEmptyStr
    #: The transitive closure, deepest first, this unit excluded. Every entry
    #: is itself a `tf` unit; easykubenix asserts that a dependency does not
    #: cross classes.
    dependencies: list[_NonEmptyStr] = Field(default_factory=list)
    target: _GitOpsTargetRef


class GitOpsBranches(BaseModel):
    """Validated `deployment.*` -- the branch pair, and the `tf` units whose
    rendered configuration is committed alongside the manifests.

    `source_branch` null disables the dual-commit source-snapshot feature for
    this instance, see `cli.py`'s `_gitops_branches`.

    `tofu_units` is here rather than beside `kubernetes.deploymentUnits`
    because that is where Nix puts it, and Nix puts it there because a `tf`
    unit renders no Kubernetes object. Defaulted, so an instance that declares
    none validates unchanged.
    """

    deploy_branch: _NonEmptyStr = Field(alias="deployBranch")
    source_branch: _NonEmptyStr | None = Field(default=None, alias="sourceBranch")
    tofu_units: dict[str, TofuUnit] = Field(default_factory=dict, alias="tofuUnits")


class GitOpsTargetEntry(BaseModel):
    """Validated `kubernetes.deploymentUnits` entry -- one named GitOps target's
    routed objects/raw files plus its resolved `deployment.units.<name>` entry,
    see `ekn.gitops.resolved_targets`."""

    target: _GitOpsTargetRef
    objects: list[dict[str, Any]]
    raw_files: list[_NonEmptyStr] = Field(default_factory=list, alias="rawFiles")


class _GitOpsKubernetesConfig(BaseModel):
    gitops_targets: dict[str, GitOpsTargetEntry] = Field(alias="deploymentUnits")


class _GitOpsEknConfig(BaseModel):
    #: `ekn.assertCached`. Empty is off, and is also what an easykubenix
    #: older than the option gives.
    assert_cached: list[str] = Field(default_factory=list, alias="assertCached")
    #: `ekn.assertCachedKeys`. Empty checks no signature.
    assert_cached_keys: list[str] = Field(default_factory=list, alias="assertCachedKeys")


class _GitOpsManifestsConfig(BaseModel):
    kubernetes: _GitOpsKubernetesConfig
    git_ops: GitOpsBranches = Field(alias="deployment")
    ekn: _GitOpsEknConfig = Field(default_factory=_GitOpsEknConfig)


class GitOpsManifestsResult(BaseModel):
    """Return shape of `evaluate_gitops_manifests`, consumed by cli.py's
    `_gitops_branches`/`_gitops_file_groups`. Validating this at the Nix
    boundary (rather than `_dig()`-ing raw JSON apart by hand downstream)
    means a misconfigured `deployment.deployBranch` fails here, once, with a
    precise field-path error message."""

    config: _GitOpsManifestsConfig


class CacheConfigResult(BaseModel):
    #: `ekn.cacheTo`, always as a list. Nix accepts a bare string for the
    #: ordinary one-destination case; normalising here means every consumer
    #: has one shape to handle rather than a branch it can forget.
    cache_to: list[str] = Field(default_factory=list)
    #: Every store path the rendered manifest names, found in its text. The
    #: push copies these closures. See `evaluate_cache_config`.
    cache_paths: list[str] = Field(default_factory=list)
    # Seconds to allow the push; None waits forever. `ekn.cacheTimeoutSec`
    # says why there is a bound at all.
    cache_timeout_sec: float | None = None
    # `ekn.cacheAcceptNewHostKeys`. See `ssh_opts_for_push`.
    cache_accept_new_host_keys: bool = True

    @property
    def pushes(self) -> bool:
        """Whether there is a destination, and a path to send to it."""
        return bool(self.cache_to and self.cache_paths)


class SopsAgeIdentity(BaseModel):
    """Validated `kubernetes.sopsAgeIdentities` entry -- see
    `ekn.sops.ensure_age_identities`."""

    namespace: _NonEmptyStr
    secret_name: _NonEmptyStr = Field(alias="secretName")
    key: _NonEmptyStr = "key.txt"
    sops_config_file: _NonEmptyStr | None = Field(default=None, alias="sopsConfigFile")
    sops_files: list[_NonEmptyStr] = Field(default_factory=list, alias="sopsFiles")


class ApplyGroup(BaseModel):
    """One deployment unit's complete object set, and how to apply it.

    A `--target X` apply is a list of these: every unit X depends on, deepest
    first, and X itself last. A whole-instance apply is a single group with no
    unit.

    Grouped rather than one flat list because `fieldManager` is per unit. A
    bootstrap unit hands its objects to the controller that takes them over,
    and applying a dependency's objects under *that* manager would put two
    managers on the same fields the moment anyone applies the dependency on
    its own.
    """

    unit: str | None
    field_manager: str
    objects: list[dict[str, Any]]
    #: Whether a `--prune` deletes in this group's scope: true for a unit the
    #: caller named and for the whole-instance group, false for a dependency
    #: pulled in. `ekn kubeapply --target <dependency> --prune` prunes that one.
    prunable: bool = True


class EngineWorkload(BaseModel):
    """One `deployment.engine.pause` entry -- see `ekn.enginepause`."""

    namespace: _NonEmptyStr
    name: _NonEmptyStr
    kind: _NonEmptyStr = "Deployment"


class KubeApplyConfigResult(BaseModel):
    groups: list[ApplyGroup]
    environment: str
    resource_priority: dict[str, int]
    sops_age_identities: list[SopsAgeIdentity]
    #: `deployment.handAppliedUnits` -- the units a whole-instance prune must
    #: leave alone.
    #:
    #: `None` means the evaluated configuration does not offer the option, so
    #: the exclusion set is *unknown*. A whole-instance prune then refuses to
    #: run rather than proceeding with an empty exclusion set, which would
    #: delete every hand-applied unit's objects. An easykubenix older than
    #: the option is the way this happens; see `KubeApply.run`.
    hand_applied_units: list[str] | None = Field(default=None, alias="handAppliedUnits")
    #: The units a whole-instance apply left out on request: their objects are
    #: not in `groups`, and a prune leaves them alone. See `spared_units`.
    excluded_units: list[str] = Field(default_factory=list)
    #: `deployment.declaredUnits`, read only to warn. See `kappy.apply._delete`.
    declared_units: list[str] | None = Field(default=None, alias="declaredUnits")
    #: `kubernetes.apiMappings` -- kind to apiVersion, so a prune scans kinds
    #: this apply no longer generates. See `apply_and_prune`'s `prune_kinds`.
    api_mappings: dict[str, str] = Field(default_factory=dict, alias="apiMappings")
    #: `deployment.engine.pause` -- the engine workloads a direct apply scales
    #: to zero. Empty means the configuration names none, which is the
    #: ordinary shape for an instance with no GitOps engine; `--pause-engine`
    #: refuses rather than silently pausing nothing. See `enginepause`.
    engine_pause: list[EngineWorkload] = Field(default_factory=list, alias="enginePause")
    #: `ekn.assertCached` -- the substituters to ask about every store path
    #: this apply names. Empty is off, and right for an instance with no
    #: CSI-backed store. See `storecheck.assert_fetchable`.
    assert_cached: list[str] = Field(default_factory=list, alias="assertCached")
    #: `ekn.assertCachedKeys` -- the nodes' `trusted-public-keys`. Empty
    #: checks no signature, and is also what an easykubenix older than the
    #: option gives.
    assert_cached_keys: list[str] = Field(default_factory=list, alias="assertCachedKeys")
    #: `deployment.unitFieldManagers` -- unit name to its `fieldManager`.
    #: Read **only while the engine is paused**; see `apply.field_manager_for`.
    unit_field_managers: dict[str, str] = Field(default_factory=dict, alias="unitFieldManagers")
    #: `ekn.preApplyCommand`, already realised. `None` is the ordinary
    #: shape. See `cli._run_pre_apply`.
    pre_apply_command: str | None = Field(default=None, alias="preApplyCommand")
    #: `ekn.clusterUid` -- the `kube-system` Namespace uid this configuration
    #: is allowed to reach. `None` means the configuration declares none, or
    #: predates the option; both are "unknown cluster", which every fenced
    #: command refuses without a flag. See `clusterfence.require`.
    cluster_uid: str | None = Field(default=None, alias="clusterUid")
    #: What the cache push sends, from this same evaluation (#1130). `None`
    #: when the caller did not ask: `--no-cache-push`.
    cache: CacheConfigResult | None = None
    #: The `tf` units the objects name in `ekn.dev/tofu-units`, built, from
    #: this same evaluation. Empty when the caller did not ask.
    shipped_tofu_units: list[TofuUnit] = Field(default_factory=list)

    @property
    def spared_units(self) -> tuple[str, ...]:
        """The units a whole-instance prune must not touch.

        One value for both apply paths: an object left out of the desired set
        but still inside the prune selector is deleted.
        """
        return (*(self.hand_applied_units or ()), *self.excluded_units)

    @property
    def objects(self) -> list[dict[str, Any]]:
        """Every object this apply sends, across all groups, in apply order."""
        return [obj for group in self.groups for obj in group.objects]


class _ValidationPackageInfo(BaseModel):
    out_path: str = Field(alias="outPath")
    version: str


class _ValidationKubernetesConfig(BaseModel):
    package: _ValidationPackageInfo


class _ValidationInfo(BaseModel):
    kubeadm_config: dict[str, Any] = Field(alias="kubeadmConfig")
    pod_subnet: str = Field(alias="podSubnet")
    service_subnet: str = Field(alias="serviceSubnet")
    debug: bool
    etcd_package: _OutPathInfo = Field(alias="etcdPackage")
    #: `validation.openapiSpec`, realised.
    openapi_spec: str = Field(alias="openapiSpec")


class _ApplyInfo(BaseModel):
    resource_priority: dict[str, int] = Field(alias="resourcePriority")
    environment: str


class _InternalInfo(BaseModel):
    manifest_json_file: _OutPathInfo = Field(alias="manifestJSONFile")


class _ValidationConfig(BaseModel):
    kubernetes: _ValidationKubernetesConfig
    validation: _ValidationInfo
    ekn: _ApplyInfo
    internal: _InternalInfo
    novalidate_keys: list[dict[str, str]] = Field(alias="novalidateKeys")


class ValidationResult(BaseModel):
    config: _ValidationConfig


class _FlakeEknKubernetesConfig(BaseModel):
    generated: list[dict[str, Any]]


class _FlakeEknConfig(BaseModel):
    kubernetes: _FlakeEknKubernetesConfig


class FlakeEknResult(BaseModel):
    config: _FlakeEknConfig


@contextmanager
def building_in(store_uri: str | None, trusted_keys: Iterable[str] = ()) -> Generator[None]:
    """Build in `store_uri` for every `_evaluator()` opened inside this block.

    Evaluation stays local; a build, an import from a derivation and a
    `realise_string` run in that store, and Nix copies each output ekn reads
    back to the local store. `None` builds locally, which is the default.

    A caller opts in: `ekn.buildStore` offers a store, and nothing here reads
    it. That needs a first evaluation, which a caller such as solid-kubernetes'
    `solid` does through `evaluate_identity`.

    `trusted_keys` are the store's signing keys, `ekn.buildStoreKeys`: the
    copy back checks signatures, and Nix gives that copy no switch. They stay
    trusted for the rest of the process (`nix.trust_keys`).
    """
    if store_uri is not None:
        nix.trust_keys(trusted_keys)
    token = _BUILD_STORE.set(store_uri)
    try:
        yield
    finally:
        _BUILD_STORE.reset(token)


@contextmanager
def verbose_session(verbosity: str, *, print_build_logs: bool) -> Generator[None]:
    """Turn up Nix's own logging for every `_evaluator()` opened inside
    this block -- real Nix build/eval progress that `nix run
    --print-build-logs` can't see (that flag only covers building the `ekn`
    CLI package itself, not what it does at runtime)."""
    verbosity_token = _VERBOSITY.set(verbosity)
    print_token = _PRINT_BUILD_LOGS.set(print_build_logs)
    try:
        yield
    finally:
        _VERBOSITY.reset(verbosity_token)
        _PRINT_BUILD_LOGS.reset(print_token)


def _profiler_eval_settings() -> dict[str, str] | None:
    """Build eval-profiler settings from EKN_EVAL_PROFILER* env vars, if set.

    Unset by default so normal runs are unaffected. Set EKN_EVAL_PROFILER=
    flamegraph (plus optionally EKN_EVAL_PROFILE_FILE and
    EKN_EVAL_PROFILER_FREQUENCY) to profile the exact same code path a real
    `ekn eval`/`ekn render` invocation takes.
    """
    profiler = os.environ.get("EKN_EVAL_PROFILER")
    if not profiler:
        return None
    return {
        "eval-profiler": profiler,
        "eval-profile-file": os.environ.get("EKN_EVAL_PROFILE_FILE", "nix.profile"),
        "eval-profiler-frequency": str(int(os.environ.get("EKN_EVAL_PROFILER_FREQUENCY", "0"))),
    }


PROFILE_TOP_N = 30
"""How many rows the stderr summary prints. The file has everything."""


@contextmanager
def python_profile() -> Generator[None]:
    """Profile the Python side of a run, when `EKN_PROFILE` is set.

    **The blind spot this closes.** `EKN_EVAL_PROFILER` profiles the Nix
    evaluator and `EKN_TIMING` names each stage, but neither can see inside
    a stage. Measured on a full nixlab2 render: 11-12s wall, of which
    `to_python(kubernetes.generated)` is 8.8-9.6s and the evaluator accounts
    for only 5.4s. So roughly 4s per render is import-from-derivation
    realisation plus marshalling 919 objects across the wire, and until this
    existed nothing could attribute any of it.

    `EKN_PROFILE=1` enables it; `EKN_PROFILE_FILE` says where the `pstats`
    dump goes, defaulting to `ekn.profile`. A summary goes to stderr too,
    because a bare `pstats` file needs another tool to read and the point is
    to see the answer.

    **Two backends, and the choice is about waiting.** `EKN_PROFILE=1` is
    cProfile, which counts calls. `EKN_PROFILE=pyinstrument` samples the wall
    clock and keeps an `await` in the frame that issued it, which is the only
    one of the two that can say anything useful about a command that spends
    its time waiting on an API server. Use it for `kubeapply` and `deploy`;
    use cProfile when the question is what runs too often. See
    `_cprofile_profile` and `_pyinstrument_profile`.

    It wraps `command.run()` inside `cli.py`'s `anyio.run`, so it covers
    whichever command is running rather than evaluation alone.

    **It profiles the event loop's thread only.** huggorm runs the evaluator
    on a thread of its own, so the time this attributes to a `to_python` call
    is the wait for that thread, not the evaluation on it.
    `EKN_EVAL_PROFILER` covers the other side.

    **The two do not add up to the wall clock, and a third gap sits between
    them.** The eval profiler samples at call boundaries, so every Python
    primop is invisible to it -- YAML parsing included. Measured on one
    nixlab2 render that is about 2.8s, between a 4.8s evaluator and a 7.6s
    stage. Neither profiler attributes it.

    Measure on a warm store. Render once unprofiled first, or a first-time
    import-from-derivation build lands inside the number and reads as
    evaluation.
    """
    backend = os.environ.get("EKN_PROFILE")
    if not backend:
        yield
        return
    if backend == "pyinstrument":
        with _pyinstrument_profile():
            yield
        return
    with _cprofile_profile():
        yield


@contextmanager
def _cprofile_profile() -> Generator[None]:
    """Deterministic profile: every call counted, `pstats` written.

    Right for the question "what does this do too much of". Wrong for a
    command that mostly waits: it traces each call, which weighs on a hot
    Python loop, and it has nowhere to put an `await` except the event loop's
    own frame.
    """
    profiler = cProfile.Profile()
    profiler.enable()
    try:
        yield
    finally:
        profiler.disable()
        destination = os.environ.get("EKN_PROFILE_FILE", "ekn.profile")
        profiler.dump_stats(destination)
        stats = pstats.Stats(profiler, stream=sys.stderr)
        sys.stderr.write(f"\n[EKN_PROFILE] Python-side profile, {PROFILE_TOP_N} rows by cumulative time\n")
        # Cumulative, not total: the question this answers is "which stage
        # costs the wall clock", and an await that spends its time in a
        # child frame has no total time of its own at all.
        stats.sort_stats("cumulative").print_stats(PROFILE_TOP_N)
        sys.stderr.write(f"[EKN_PROFILE] full profile written to {destination}\n")


@contextmanager
def _pyinstrument_profile() -> Generator[None]:
    """Sampling profile that keeps `await` in the frame that awaited.

    **Why a second backend rather than a better use of the first.** cProfile
    has one frame for every wait: measured on a render, `epoll.poll` was
    8.108s of an 11.039s profile. That is honest and useless -- it says the
    command waited, not what for. `ekn kubeapply` is almost entirely
    concurrent waiting on an API server, so cProfile would put nearly all of
    a deploy in that one line.

    pyinstrument samples the wall clock and is async-aware, so the wait is
    attributed to the frame that issued it. The same 8s becomes whichever
    apply, prune or discovery call is holding it.

    Sampling also costs a few percent where tracing costs much more, which
    matters when the thing being measured is a deploy that cannot be repeated
    cheaply.

    `EKN_PROFILE_INTERVAL` sets the sampling interval in seconds, default
    0.001. Raise it for a long deploy: the output shrinks with it, and a
    stage that only shows up below a millisecond is not the one costing the
    run.

    **It profiles the event loop's thread, exactly like the other backend.**
    The evaluator runs on a huggorm thread, so time inside a `to_python` call
    is the wait rather than the evaluation. Neither
    backend closes that gap; see the note on `python_profile`.

    Imported here rather than at module scope so the dependency is optional
    and the release build carries no profiler.
    """
    try:
        from pyinstrument import Profiler
    except ImportError:  # pragma: no cover -- the dev environment has it
        sys.stderr.write(
            "[EKN_PROFILE] EKN_PROFILE=pyinstrument needs the `profile` extra; "
            "the dev shell has it, a release build does not.\n"
        )
        yield
        return

    interval = float(os.environ.get("EKN_PROFILE_INTERVAL", "0.001"))
    profiler = Profiler(interval=interval, async_mode="enabled")
    profiler.start()
    try:
        yield
    finally:
        profiler.stop()
        # `_SyncPath`, because `Path` in this module is `anyio.Path` and its
        # `write_text` is a coroutine. This runs in a sync context manager.
        destination = _SyncPath(os.environ.get("EKN_PROFILE_FILE", "ekn.profile.html"))
        sys.stderr.write(f"\n[EKN_PROFILE] wall-clock profile, {interval}s interval\n")
        sys.stderr.write(profiler.output_text(unicode=True, color=True))
        destination.write_text(profiler.output_html())
        sys.stderr.write(f"[EKN_PROFILE] full profile written to {destination}\n")


@asynccontextmanager
async def _evaluator() -> AsyncGenerator[nix.Evaluator]:
    async with nix.evaluator(
        verbosity=_VERBOSITY.get(),
        print_build_logs=_PRINT_BUILD_LOGS.get(),
        settings=_profiler_eval_settings(),
        build_store=_BUILD_STORE.get(),
        eval_cores=os.environ.get("EKN_EVAL_CORES"),
    ) as eval_:
        yield eval_


@dataclass(frozen=True, slots=True)
class Instance:
    """The instance a command reads: `--file`, or `--flake` with an optional
    customer, then narrowed by `--attr`."""

    file: str | PathLike[str] | None = None
    flake_uri: str | None = None
    customer: str | None = None
    attr_path: str | None = None

    @classmethod
    def of(
        cls, *, file: str | PathLike[str] | None = None, flake: str | None = None, attr: str | None = None
    ) -> Instance:
        """The instance `--file`, `--flake URI[#customer]` and `--attr` name.

        A flake URI that is empty or `.` is the current directory.
        """
        if flake is None:
            return cls(file, None, None, attr)
        uri, _, customer = flake.partition("#")
        if not uri or uri == ".":
            uri = str(_SyncPath.cwd())
        return cls(file, uri, customer or None, attr)


async def evaluate(instance: Instance) -> object:
    """*instance* as plain Python data: what `ekn eval` prints.

    A flake with a customer evaluates its `eknConfig`, and *attr_path* is not read.
    """
    if instance.flake_uri is not None:
        if instance.customer:
            return await evaluate_flake_ekn(instance.flake_uri, instance.customer)
        return await evaluate_flake(instance.flake_uri, instance.attr_path)
    if instance.file is not None:
        return await evaluate_file(instance.file, instance.attr_path)
    raise ValueError("specify --file or --flake")


async def _resolve_proxy(eval_: nix.Evaluator, instance: Instance) -> nix.Value:
    """Resolve --file/--flake[+--customer] into a proxy, then narrow by
    attr_path if given -- the branching prelude duplicated verbatim across
    evaluate_with_fod_update/evaluate_flake_ekn/evaluate_generated_with_spec/
    evaluate_gitops_manifests/evaluate_kubeapply_config/evaluate_cache_config/
    evaluate_validation_config. Deliberately does not descend into `.config`
    -- callers that need that (all but evaluate_with_fod_update) do it
    themselves right after, since evaluate_with_fod_update's retry loop
    to_python's whatever attr_path picks directly and never descended into
    `.config`.
    """
    if instance.flake_uri is not None:
        outputs = await eval_.flake(instance.flake_uri)
        if instance.customer:
            system = await (await eval_.expr("builtins.currentSystem")).to_python()
            proxy = outputs.attr("eknConfig").attr(str(system)).attr(instance.customer)
        else:
            proxy = outputs
    elif instance.file is not None:
        proxy = await eval_.file(str(instance.file))
    else:
        raise ValueError("specify --file or --flake")

    if instance.attr_path:
        proxy = await proxy.select(instance.attr_path)

    return proxy


async def _root_and_cluster(proxy: nix.Value) -> tuple[nix.Value | None, nix.Value]:
    """The configuration `proxy` names, as `(root, cluster)`.

    An easykubenix root (`class = "root"`, easykubenix/root.nix) holds its
    clusters as units. With one, that unit is the cluster; with several,
    `--attr` names the unit (`...units.<name>.kubernetes`). Anything else is
    a cluster with no root.
    """
    if await proxy.has_attr("config"):
        proxy = proxy.attr("config")
    if await proxy.has_attr("kubernetes") or not await proxy.has_attr("units"):
        return None, proxy
    names = await proxy.attr("deployment").attr("kubernetesUnits").to_python()
    if not isinstance(names, list) or len(names) != 1:
        found = ", ".join(str(name) for name in names) if isinstance(names, list) else "?"
        raise ValueError(
            f"this root holds {found or 'no'} Kubernetes units; name one with --attr <root>.config.units.<name>.kubernetes"
        )
    return proxy, proxy.attr("units").attr(str(names[0])).attr("kubernetes")


async def _kubernetes_config(proxy: nix.Value) -> nix.Value:
    """The cluster `proxy` names: itself, or a root's one Kubernetes unit."""
    return (await _root_and_cluster(proxy))[1]


async def evaluate_file(file: str | PathLike[str], attr_path: str | None) -> object:
    async with _evaluator() as eval_:
        root = await eval_.file(str(file))

        proxy = root
        if attr_path:
            proxy = await proxy.select(attr_path)

        return await proxy.to_python()


async def evaluate_file_multi(
    file: str | PathLike[str],
    *attr_paths: str | None,
) -> list[object]:
    results: list[object] = []
    async with _evaluator() as eval_:
        root = await eval_.file(str(file))
        for attr_path in attr_paths:
            proxy = root
            if attr_path:
                proxy = await proxy.select(attr_path)
            results.append(await proxy.to_python())
    return results


async def evaluate_with_fod_update(
    instance: Instance,
    *,
    source_file: str | PathLike[str],
    max_updates: int = 10,
) -> object:
    """Like `evaluate_file`/`evaluate_flake`, but auto-patch one fixed-output
    hash on mismatch and retry, up to `max_updates` times.

    Unlike pynix's `--update-fod` loop (built around
    building one explicit derivation attr and verifying the mismatch belongs
    to that attr's closure), this forces an arbitrary JSON value -- e.g.
    kubenix's `kubernetes.crds`, which reads file content from several
    independent fetchers via IFD (`parseYAMLStream` etc.) rather than being a
    single derivation itself. There is no one target derivation to check
    closure membership against, so this trusts the caller to invoke it one
    mismatch at a time against a `source_file` whose fetcher is currently
    unpinned (e.g. `lib.fakeHash`) -- `extract_fod_hash_mismatch` still
    refuses to guess if Nix's diagnostic doesn't match its exact shape, and
    `find_fod_hash_literal` refuses if `source_file` has more than one
    plausible empty/placeholder hash literal.
    """
    source_path = Path(source_file)
    updates = 0
    async with _evaluator() as eval_:
        while True:
            async with eval_.messages() as messages:
                try:
                    proxy = await _resolve_proxy(eval_, instance)
                    return await proxy.to_python()
                except NixError as exc:
                    error = exc
            # The exception's own message is sometimes just a wrapper: "Cannot
            # build X, 1 dependency failed" for a dependency FOD, or "build of
            # resolved derivation X failed" when ca-derivations resolves it.
            # The two-line diagnostic then arrives as a log message, as in
            # pynix's `--update-fod` loop.
            mismatch = extract_fod_hash_mismatch(str(error))
            if mismatch is None:
                mismatch = extract_unique_fod_hash_mismatch(messages)
            if mismatch is None:
                raise error
            if updates >= max_updates:
                raise RuntimeError(f"stopped after {max_updates} fixed-output hash updates") from error
            source = await source_path.read_text()
            literal = find_fod_hash_literal(
                source,
                mismatch.specified,
                derivation_name=derivation_name_from_path(mismatch.drv_path),
            )
            updated = replace_fod_hash(source, literal, mismatch.got)
            await source_path.write_text(updated)
            updates += 1
            await eval_.forget_files()


async def evaluate_flake(flake_uri: str, attr_path: str | None) -> object:
    async with _evaluator() as eval_:
        root = await eval_.flake(flake_uri)

        proxy = root
        if attr_path:
            proxy = await proxy.select(attr_path)

        return await proxy.to_python()


async def evaluate_flake_ekn(flake_uri: str, customer: str) -> FlakeEknResult:
    async with _evaluator() as eval_:
        proxy = await _resolve_proxy(eval_, Instance(flake_uri=flake_uri, customer=customer))
        proxy = await _kubernetes_config(proxy)

        generated = await proxy.attr("kubernetes").attr("generated").to_python()
        return FlakeEknResult.model_validate(
            {
                "config": {
                    "kubernetes": {
                        "generated": generated,
                    },
                },
            }
        )


def _timing_enabled() -> bool:
    return bool(os.environ.get("EKN_TIMING"))


def _log_timing(label: str, elapsed: float) -> None:
    if _timing_enabled():
        sys.stderr.write(f"[EKN_TIMING] {label}: {elapsed:.3f}s\n")


@contextmanager
def timed_stage(label: str, **attributes: AttributeValue) -> Generator[None]:
    """A span named *label* (`ekn.tracing`) around the block, and with
    EKN_TIMING set, `[EKN_TIMING] label: N.NNNs` on stderr at its end -- the
    format `_log_timing` uses."""
    with tracing.tracer.start_as_current_span(label, attributes=attributes):
        if not _timing_enabled():
            yield
            return
        start = time.monotonic()
        try:
            yield
        finally:
            _log_timing(label, time.monotonic() - start)


async def evaluate_generated_with_spec(
    instance: Instance,
    *,
    with_spec: bool,
    targets: Sequence[str] = (),
) -> tuple[JsonValue, str | None]:
    """Resolve a file or flake target down to `kubernetes.generated`, or with
    `targets` to exactly what `ekn kubeapply --target` would send.

    Unlike `evaluate_file`/`evaluate_flake`, this never to_python's the whole
    module `config` -- easykubenix options without a default (e.g. unset
    `gitops.branch`) would blow up a blanket deep evaluation even when unused.
    Uses `generated` (a flat list) rather than `generatedByPath`, which costs
    an extra O(n) chain of `lib.recursiveUpdate` calls in Nix just to
    pre-group by namespace/kind/name -- callers that need that grouping (e.g.
    GitOps routing) build the lookup themselves in Python instead.
    """
    t_start = time.monotonic()
    async with _evaluator() as eval_:
        t_session_ready = time.monotonic()
        _log_timing("session/store/eval-session setup", t_session_ready - t_start)

        proxy = await _resolve_proxy(eval_, instance)
        proxy = await _kubernetes_config(proxy)

        t_before_force = time.monotonic()
        if targets:
            groups = await _target_groups(proxy.attr("kubernetes").attr("deploymentUnits"), targets)
            result: JsonValue = [obj for group in groups for obj in group["objects"]]
        else:
            result = await proxy.attr("kubernetes").attr("generated").to_python()
        t_after_force = time.monotonic()
        _log_timing("to_python(the selected objects)", t_after_force - t_before_force)
        # In this session: a second one costs ~4.6s of evaluator start-up on
        # nixlab3, against 0.4s for the whole schema check.
        spec = await proxy.attr("validation").attr("openapiSpec").realise_string() if with_spec else None
        _log_timing("total evaluate_generated_with_spec", time.monotonic() - t_start)
        return result, spec


async def evaluate_gitops_manifests(
    instance: Instance,
) -> GitOpsManifestsResult:
    """Resolve to `{"config": {"kubernetes": {"deploymentUnits": ...},
    "deployment": {"deployBranch": ..., "sourceBranch": ...}}}`.

    Used by Diff/Commit/Deploy, which only ever read these fields via
    `_gitops_file_groups`/`_gitops_branches`. Diff/Commit previously went
    through the generic `_evaluate` -> `evaluate_file`/`evaluate_flake`,
    which to_python's the *entire* narrowed `config` (every option in
    every module, not just these fields) before `_dig()`-ing them out --
    forcing everything else was pure waste.
    """
    async with _evaluator() as eval_:
        root, proxy = await _root_and_cluster(await _resolve_proxy(eval_, instance))
        return await _gitops_manifests(root, proxy)


async def _gitops_manifests(root: nix.Value | None, proxy: nix.Value) -> GitOpsManifestsResult:
    """`evaluate_gitops_manifests`'s answer, from a configuration already
    evaluated: `ekn deploy` asks it of the evaluation it also validates and
    pushes (#1130)."""
    ekn_opts = proxy.attr("ekn")
    assert_cached = await ekn_opts.attr("assertCached").to_python() if await ekn_opts.has_attr("assertCached") else []
    assert_cached_keys = (
        await ekn_opts.attr("assertCachedKeys").to_python() if await ekn_opts.has_attr("assertCachedKeys") else []
    )

    gitops_proxy = proxy.attr("deployment")
    # A root's tofu units are the root's, not the cluster's.
    tofu_proxy = (root if root is not None else proxy).attr("deployment")
    with timed_stage("gitops: to_python(kubernetes.deploymentUnits, deployment.deployBranch/sourceBranch)"):
        gitops_targets = await proxy.attr("kubernetes").attr("deploymentUnits").to_python()
        deploy_branch = await gitops_proxy.attr("deployBranch").to_python()
        source_branch = await gitops_proxy.attr("sourceBranch").to_python()
        tofu_units = await tofu_proxy.attr("tofuUnits").to_python()
    if not isinstance(tofu_units, dict):
        raise TypeError("deployment.tofuUnits did not evaluate to an object")

    # `configFile` only, deliberately, and not the wrapped `tofu` beside
    # it. A commit writes the rendered configuration and never runs
    # anything, so realising the binary would build OpenTofu and every
    # pinned provider for nothing. `evaluate_tofu_units` realises both,
    # because that path does run them.
    if tofu_units:
        with timed_stage("gitops: realise(deployment.tofuUnits.*.configFile)"):
            for name in tofu_units:
                await tofu_proxy.attr("tofuUnits").attr(name).attr("configFile").realise_string()

    return GitOpsManifestsResult.model_validate(
        {
            "config": {
                "kubernetes": {
                    "deploymentUnits": gitops_targets,
                },
                "deployment": {
                    "deployBranch": deploy_branch,
                    "sourceBranch": source_branch,
                    "tofuUnits": tofu_units,
                },
                "ekn": {"assertCached": assert_cached, "assertCachedKeys": assert_cached_keys},
            },
        }
    )


@dataclass(frozen=True, slots=True)
class DeployEvaluation:
    """Everything `ekn deploy` reads, from one evaluation.

    Three evaluations read the working tree three times: an edit between them
    committed one manifest, validated another and pushed the paths of a
    third (#1130). One evaluator copies each source path once, so its reads
    agree."""

    gitops: GitOpsManifestsResult
    #: `None` with `--no-verify`.
    validation: ValidationResult | None
    #: Every `tf` unit, built, for the schema check; `None` with `--no-verify`.
    tofu_units: list[TofuUnit] | None
    #: `None` with `--no-cache-push`.
    cache: CacheConfigResult | None


async def evaluate_deploy_config(instance: Instance, *, validate: bool, cache: bool) -> DeployEvaluation:
    """`ekn deploy`'s GitOps files, validation, `tf` units and cache push, from
    one evaluation. See `DeployEvaluation`."""
    async with _evaluator() as eval_:
        root, proxy = await _root_and_cluster(await _resolve_proxy(eval_, instance))
        gitops = await _gitops_manifests(root, proxy)
        validation = await _validation_config(proxy) if validate else None
        # A root declares the `tf` units, not its cluster unit (easykubenix/root.nix).
        units = await _tofu_units((root or proxy).attr("deployment").attr("tofuUnits"), None) if validate else None
        pushed = await _cache_config(proxy) if cache else None
    return DeployEvaluation(gitops=gitops, validation=validation, tofu_units=units, cache=pushed)


async def evaluate_tofu_units(
    instance: Instance,
    target: str | frozenset[str] | None = None,
) -> list[TofuUnit]:
    """`deployment.tofuUnits`, built and ready to run.

    With *target* a name, the chain one `ekn tofu` run covers: that unit's
    dependency closure deepest first, then the unit itself. With a set of
    names, exactly those units, without their dependencies. With none, every
    `tf` unit the instance declares, which is what `ekn commit` writes.

    The realisation is the reason this cannot be a plain `to_python`. Nix
    reports `configFile`, `jsonSchema` and `tofu` as store paths without
    building them, so without this every caller would get paths that are not
    on disk.
    """
    async with _evaluator() as eval_:
        proxy = await _resolve_proxy(eval_, instance)
        if await proxy.has_attr("config"):
            proxy = proxy.attr("config")
        return await _tofu_units(proxy.attr("deployment").attr("tofuUnits"), target)


async def _tofu_units(units_proxy: nix.Value, target: str | frozenset[str] | None) -> list[TofuUnit]:
    """`evaluate_tofu_units` on an evaluation already open: *units_proxy*
    is its `deployment.tofuUnits`. A set of names reads only those units."""
    declared: JsonValue
    if isinstance(target, frozenset):
        names = await units_proxy.attr_names()
        unknown = sorted(target - set(names))
        if unknown:
            known = ", ".join(sorted(names)) or "none"
            raise ValueError(f'no deployment unit with class "tf" named {", ".join(unknown)}. Declared: {known}')
        wanted = sorted(target)
        with timed_stage("tofu: to_python the named units"):
            declared = {name: await units_proxy.attr(name).to_python() for name in wanted}
    else:
        with timed_stage("tofu: to_python(deployment.tofuUnits)"):
            declared = await units_proxy.to_python()
        if not isinstance(declared, dict):
            raise TypeError("deployment.tofuUnits did not evaluate to an object")
        if target is None:
            wanted = list(declared)
        else:
            entry = declared.get(target)
            if entry is None:
                known = ", ".join(sorted(declared)) or "none"
                raise ValueError(f'no deployment unit named "{target}" with class "tf". Declared: {known}')
            if not isinstance(entry, dict):
                raise TypeError(f"deployment.tofuUnits.{target} did not evaluate to an object")
            dependencies = entry.get("dependencies") or []
            if not isinstance(dependencies, list):
                raise TypeError(f"deployment.tofuUnits.{target}.dependencies is not a list")
            wanted = [*(str(name) for name in dependencies), target]

    # One realise per path, and the build happens here rather than at the
    # first subprocess. A failure to build is a Nix error with a Nix
    # message; a missing store path at `tofu init` time is a confusing
    # one.
    with timed_stage("tofu: realise(configFile, jsonSchema, tofu)"):
        for name in wanted:
            unit_proxy = units_proxy.attr(name)
            await unit_proxy.attr("configFile").realise_string()
            await unit_proxy.attr("jsonSchema").realise_string()
            await unit_proxy.attr("tofu").realise_string()

    return [TofuUnit.model_validate(declared[name]) for name in wanted]


def _unpack_gitops_target(
    gitops_targets: JsonValue,
    target: str,
) -> tuple[list[dict[str, Any]], list[tuple[JsonValue, str | None]], str, list[str]]:
    """Pull one `kubernetes.deploymentUnits` entry apart into the four things
    a `--target` apply needs: its objects (with `.ekn` routing metadata
    stripped), its raw-file paths, the field manager to apply as, and the
    units it depends on.

    Split out of `evaluate_kubeapply_config` purely to keep that function
    under the complexity limit -- every branch here is a shape guard over a
    `to_python`'d value, which is inherently branchy and says nothing about
    the surrounding control flow.

    A wrong shape raises TypeError: it means the Nix side produced something
    this code cannot read, which is the same class of bug as passing the
    wrong type to a function. An unknown `target` is a plain ValueError --
    it is a typo on the command line, not a malformed evaluation, and is the
    one failure here a user is actually likely to hit.
    """
    if not isinstance(gitops_targets, dict):
        raise TypeError("kubernetes.deploymentUnits did not evaluate to an object")
    if target not in gitops_targets:
        raise _unknown_unit(target, gitops_targets)
    resolved = gitops_targets[target]
    if not isinstance(resolved, dict):
        raise TypeError(f"gitops target {target!r} did not evaluate to an object")

    resolved_objects = resolved.get("objects")
    if not isinstance(resolved_objects, list):
        raise TypeError(f"gitops target {target!r} has no objects list")
    objects = [{k: v for k, v in obj.items() if k != "ekn"} for obj in resolved_objects if isinstance(obj, dict)]

    raw_file_paths = resolved.get("rawFiles") or []
    if not isinstance(raw_file_paths, list):
        raise TypeError(f"gitops target {target!r} rawFiles must be a list")

    resolved_target = resolved.get("target")
    if not isinstance(resolved_target, dict):
        raise TypeError(f"gitops target {target!r} has no resolved target config")
    field_manager = resolved_target.get("fieldManager")
    if not isinstance(field_manager, str):
        raise TypeError(f"gitops target {target!r} has no fieldManager")

    dependencies = resolved.get("dependencies") or []
    if not isinstance(dependencies, list):
        raise TypeError(f"gitops target {target!r} dependencies must be a list")

    # Every raw file in a unit's entry belongs to that unit, by construction:
    # `kubernetes.deploymentUnits` groups them by their own `deploymentUnit`.
    return (
        objects,
        [(path, target) for path in raw_file_paths],
        field_manager,
        [name for name in dependencies if isinstance(name, str)],
    )


def _raw_manifest_in_unit(path: str, unit: str | None) -> dict[str, Any]:
    """Load one `kubernetes.rawFiles` entry, carrying its unit label.

    Every other object gets `ekn.dev/deployment-unit` from Nix, where
    `stampRouted` writes it into the rendered manifest. A raw file is never
    parsed by Nix -- that is the whole point of one -- so there is nothing
    there to stamp, and the label has to be added here instead.

    It is not optional. `ekn` applies a routed raw file with the environment
    label like everything else, and the prune scope is decided by whether the
    unit label is *there*: without it, the next whole-instance `--prune` sees
    an object of this environment that belongs to no unit, does not find it
    in its own desired set, and deletes it. A bootstrap unit's raw file is
    typically ArgoCD's own `install.yaml`.

    Stamped on both apply paths, never on the commit path. Both applies write
    as the same field manager, so stamping on only one of them would make the
    label flip with whichever ran last -- the same trap `stampRouted` exists
    for. `ekn commit` leaves the file byte-identical, which is what
    `kubernetes.rawFiles` is for.
    """
    manifest = load_raw_manifest(path)
    if unit is None:
        return manifest
    metadata = manifest.get("metadata")
    metadata = dict(metadata) if isinstance(metadata, dict) else {}
    labels = metadata.get("labels")
    labels = dict(labels) if isinstance(labels, dict) else {}
    labels.setdefault(UNIT_LABEL, unit)
    metadata["labels"] = labels
    return {**manifest, "metadata": metadata}


def _load_raw_manifests(paths: list[tuple[str, str | None]]) -> list[dict[str, Any]]:
    """Read `kubernetes.rawFiles` entries here, in Python.

    Not by having Nix `builtins.readFile` + `fromJSON`/eval them, which is
    exactly the round-trip `kubernetes.rawFiles` exists to avoid (see its
    description in easykubenix's kubernetes.nix). Once parsed, a
    raw-file-sourced manifest applies through
    `apply_and_prune`/`maybe_decrypt` identically to any other object.
    """
    return [_raw_manifest_in_unit(path, unit) for path, unit in paths if isinstance(path, str)]


def _unknown_unit(name: str, declared: Iterable[str]) -> ValueError:
    return ValueError(f"unknown gitops target {name!r}; declared targets: {', '.join(sorted(declared)) or '(none)'}")


async def _target_groups(units: nix.Value, targets: Sequence[str], *, realise: bool = False) -> list[dict[str, Any]]:
    """The `ApplyGroup` fields a `--target` apply sends, in order: each
    target's dependency closure, deepest first, then the target. A unit
    appears once, where it first comes, and only a named one is prunable.

    Each unit is `to_python`'d on its own, never the whole attrset: that
    carries every unit's objects, and on nixlab3 cost 38s against 20s for one.
    """
    declared = await units.attr_names()
    order: list[str] = []
    for target in targets:
        if target not in declared:
            raise _unknown_unit(target, declared)
        dependencies = await units.attr(target).attr("dependencies").to_python()
        if not isinstance(dependencies, list):
            raise TypeError(f"gitops target {target!r} dependencies must be a list")
        for name in [*map(str, dependencies), target]:
            if name not in declared:
                raise _unknown_unit(name, declared)
            if name not in order:
                order.append(name)
    entries = {name: await _read(units.attr(name), realise=realise) for name in order}
    await _fetch_raw_files(str(path) for name in order for path, _ in _unpack_gitops_target(entries, name)[1])
    return [{**_unit_group(entries, name), "prunable": name in targets} for name in order]


def _nix_string(text: str) -> str:
    """*text*, printable ASCII, as a Nix string literal.

    JSON's `\\"` and `\\\\` mean the same in Nix; its `\\u`, `\\b` and `\\f` do not, which
    printable ASCII never needs. `$` is escaped against `${`.
    """
    return json.dumps(text).replace("$", "\\$")


def _without_units(units: Iterable[str]) -> str:
    """A Nix function over an object list that drops the objects of *units*."""
    excluded = _nix_string(json.dumps(sorted(units)))
    label = _nix_string(UNIT_LABEL)
    return (
        f"objects: let excluded = builtins.fromJSON {excluded}; in "
        f"builtins.filter (o: !(builtins.elem (o.metadata.labels.{label} or null) excluded)) objects"
    )


def _unit_label(obj: object) -> object:
    metadata = obj.get("metadata") if isinstance(obj, dict) else None
    labels = metadata.get("labels") if isinstance(metadata, dict) else None
    return labels.get(UNIT_LABEL) if isinstance(labels, dict) else None


async def _whole_instance_group(
    proxy: nix.Value, field_manager: str, exclude: Sequence[str], *, realise: bool = False
) -> dict[str, Any]:
    """`kubernetes.generated` and the raw files as one `ApplyGroup`'s fields,
    less the objects of the units in `exclude`.

    The filter reads the unit label, which easykubenix renders onto every
    object of a unit and `_raw_manifest_in_unit` adds to a raw file. It runs
    in Nix before the read, so with *realise* nothing an excluded unit names
    is built (nixidae/nixidae#1757), and again here for the raw files.
    """
    kubernetes = proxy.attr("kubernetes")
    if exclude:
        with timed_stage("kubeapply: read the unit names"):
            declared = await kubernetes.attr("deploymentUnits").attr_names()
        for name in exclude:
            if name not in declared:
                raise _unknown_unit(name, declared)
    generated_value = kubernetes.attr("generated")
    if exclude:
        generated_value = await generated_value.apply(_without_units(exclude))
    generated = await _read(generated_value, realise=realise)
    if not isinstance(generated, list):
        raise ValueError("kubernetes.generated did not evaluate to a list")  # noqa: TRY004 -- callers report a ValueError as a bad configuration
    with timed_stage("kubeapply: to_python the raw files"):
        raw_files = await kubernetes.attr("rawFiles").to_python()
    if not isinstance(raw_files, list):
        raise ValueError("kubernetes.rawFiles did not evaluate to a list")  # noqa: TRY004 -- callers report a ValueError as a bad configuration
    raw_file_paths: list[tuple[str, str | None]] = []
    for entry in raw_files:
        if not isinstance(entry, dict):
            continue
        entry_path = entry.get("path")
        if not isinstance(entry_path, str):
            continue
        entry_unit = entry.get("deploymentUnit")
        raw_file_paths.append((entry_path, entry_unit if isinstance(entry_unit, str) else None))
    with timed_stage("kubeapply: fetch the raw files", files=len(raw_file_paths)):
        await _fetch_raw_files(path for path, _ in raw_file_paths)
    with timed_stage("kubeapply: load the raw files", files=len(raw_file_paths)):
        objects = [*generated, *_load_raw_manifests(raw_file_paths)]
    return {
        "unit": None,
        # `deployment.fieldManager`, and not the built-in default.
        #
        # A whole-instance apply has no unit to ask, and hard-coding the
        # default here is what split ownership on every deployment that names
        # a successor per unit: the targeted applies wrote as the successor,
        # this one wrote as `ekn`, and neither could drop a field the other
        # owned. The symptom is an object the API server refuses for ever --
        # a probe that changed handler type keeps both handlers.
        "field_manager": field_manager,
        "objects": [obj for obj in objects if _unit_label(obj) not in exclude],
    }


def _unit_group(units: JsonValue, name: str) -> dict[str, Any]:
    """One deployment unit as an `ApplyGroup`'s fields."""
    objects, raw_file_paths, field_manager, _ = _unpack_gitops_target(units, name)
    return {
        "unit": name,
        "field_manager": field_manager,
        "objects": [*objects, *_load_raw_manifests([(str(p), u) for p, u in raw_file_paths])],
    }


async def _read(value: nix.Value, *, realise: bool) -> JsonValue:
    """*value* as plain data. With *realise*, every store path it names is
    built first and each downstream placeholder becomes its path
    (`Value.to_json_with_outputs_built`): one build of what these objects name, and no
    more. The outputs stay in the build store; `_fetch_raw_files` brings
    back the only ones ekn reads."""
    if realise:
        with timed_stage("kubeapply: build what the objects name"):
            return await value.to_json_with_outputs_built()
    return await value.to_python()


async def _fetch_raw_files(paths: Iterable[str]) -> None:
    """Copy each raw manifest file this machine lacks from the build store.

    They are the only outputs ekn reads itself (`_load_raw_manifests`);
    everything else the objects name goes to the cluster by path."""
    build_store = _BUILD_STORE.get()
    if build_store is None:
        return
    async with nix.session(verbosity=_VERBOSITY.get()) as session:
        local = session.store()
        # A raw file may sit inside a store path; the store path is what copies.
        roots = {path.removeprefix(f"{STORE_DIR}/").split("/")[0] for path in paths if path.startswith(f"{STORE_DIR}/")}
        builds = session.store(build_store)
        # What neither store holds stays missing, and `_load_raw_manifests` says so.
        missing = [
            path
            for path in (nix.store_path(f"{STORE_DIR}/{root}") for root in sorted(roots))
            if not await local.is_valid_path(path) and await builds.is_valid_path(path)
        ]
        if missing:
            await builds.copy_closure(local, missing)


async def _groups(
    proxy: nix.Value, targets: Sequence[str], field_manager: str, exclude: Sequence[str], *, realise: bool
) -> list[dict[str, Any]]:
    """The groups to apply, read once, or twice when a placeholder is left.

    A content-addressed or dynamic output is a placeholder until it is built,
    so a read that did not build reads again, building.
    """
    if targets:
        # Each group keeps its own `fieldManager`; see `ApplyGroup`.
        with timed_stage("kubeapply: to_python the targets' units"):
            groups = await _target_groups(proxy.attr("kubernetes").attr("deploymentUnits"), targets, realise=realise)
    else:
        with timed_stage("kubeapply: to_python the whole instance"):
            groups = [await _whole_instance_group(proxy, field_manager, exclude, realise=realise)]
    if not storeplaceholders.has_placeholders([group["objects"] for group in groups]):
        return groups
    if not realise:
        return await _groups(proxy, targets, field_manager, exclude, realise=True)
    # A string whose context was discarded keeps its placeholder: nothing says what to build.
    raise ValueError("a downstream placeholder is in the objects to apply, and its string names no derivation to build")


async def _instance_field_manager(deployment: Any) -> str:
    """`deployment.fieldManager`, or the built-in default without it.

    Its own function because `evaluate_kubeapply_config` is at the complexity
    ceiling, and a branch there is worth less than this name.

    Absent on an easykubenix older than the option, where every apply used the
    built-in default anyway -- so falling back to it changes nothing for such
    a consumer.
    """
    if not await deployment.has_attr("fieldManager"):
        return FIELD_MANAGER
    value = await deployment.attr("fieldManager").to_python()
    if not isinstance(value, str) or not value:
        raise ValueError("deployment.fieldManager did not evaluate to a non-empty string")
    return value


async def evaluate_kubeapply_config(
    instance: Instance,
    targets: Sequence[str],
    *,
    cache: bool = False,
    exclude: Sequence[str] = (),
    tofu_units: bool = False,
) -> KubeApplyConfigResult:
    """Resolve the object list `ekn kubeapply` should apply, plus the
    `ekn.environment`/`ekn.resourcePriority` `apply_and_prune` needs
    and `kubernetes.sopsAgeIdentities` (SOPS age decrypt identities some
    consumer needs bootstrapped as a Secret -- see `ekn.sops.ensure_age_identities`).

    `targets` narrows to those `kubernetes.deploymentUnits` entries' objects,
    `.ekn` routing metadata stripped, each preceded by one group per unit it
    depends on; empty, to_python's the full `kubernetes.generated` instead as
    a single group -- never both, so this only ever forces the one field it
    actually needs.

    `ekn.environment` does not follow that split: both scopes are the same
    environment. What separates them is the `ekn.dev/deployment-unit` label
    easykubenix renders onto a unit's objects, which the caller turns into a
    prune selector -- see `apply.prune_selector`.

    `exclude` leaves those units out of the whole-instance group, and the
    result's `spared_units` keeps a prune away from them. It does not combine
    with `targets`: a targeted apply already names what it sends.

    `cache` adds the cache push's paths from this evaluation. A second
    evaluation reads the working tree again, and an edit between the two
    pushed one manifest and applied another (#1130).

    `tofu_units` adds the `tf` units the objects ship, for the schema check
    before the apply, from this evaluation: a second one cost 14-18 s on a
    test environment (2026-12-01).
    """
    if targets and exclude:
        raise ValueError("exclude and targets do not combine: name the units to apply, or the units to leave out")
    async with _evaluator() as eval_:
        with timed_stage("kubeapply: evaluate the configuration"):
            root, proxy = await _root_and_cluster(await _resolve_proxy(eval_, instance))
        # A root declares the `tf` units, not its cluster unit (easykubenix/root.nix).
        tofu_units_proxy = (root or proxy).attr("deployment").attr("tofuUnits")

        environment = await proxy.attr("ekn").attr("environment").to_python()

        deployment = proxy.attr("deployment")
        # Read before the groups, because the untargeted group needs it.
        instance_manager = await _instance_field_manager(deployment)

        # The push sends what the objects name, so it is built here, with them.
        groups = await _groups(proxy, targets, instance_manager, exclude, realise=cache)

        # Absent on an easykubenix older than the option. Left as `None`, which
        # a whole-instance `--prune` reads as "the exclusion set is unknown"
        # and refuses to run on. Defaulting to `[]` here would instead delete
        # every hand-applied unit's objects, silently and on the first run.
        hand_applied = (
            await deployment.attr("handAppliedUnits").to_python()
            if await deployment.has_attr("handAppliedUnits")
            else None
        )
        declared = (
            await deployment.attr("declaredUnits").to_python() if await deployment.has_attr("declaredUnits") else None
        )
        unit_managers = (
            await deployment.attr("unitFieldManagers").to_python()
            if await deployment.has_attr("unitFieldManagers")
            else {}
        )
        # `[]` and "the option does not exist" mean the same thing here, unlike
        # for `handAppliedUnits`: both say this configuration names no engine,
        # and `--pause-engine` refuses on either rather than pausing nothing.
        engine_pause = (
            await deployment.attr("engine").attr("pause").to_python() if await deployment.has_attr("engine") else []
        )
        ekn_opts = proxy.attr("ekn")
        assert_cached = (
            await ekn_opts.attr("assertCached").to_python() if await ekn_opts.has_attr("assertCached") else []
        )
        assert_cached_keys = (
            await ekn_opts.attr("assertCachedKeys").to_python() if await ekn_opts.has_attr("assertCachedKeys") else []
        )
        # An easykubenix older than the option reads as `None`, which is the
        # same as declaring none: the fence refuses and names the flag. That
        # is the right way round -- a version that cannot express the answer
        # must not be read as "any cluster will do".
        cluster_uid = await ekn_opts.attr("clusterUid").to_python() if await ekn_opts.has_attr("clusterUid") else None
        shipped = shipped_units(obj for group in groups for obj in group["objects"]) if tofu_units else set()
        pre_apply_command = None
        if await ekn_opts.has_attr("preApplyCommand"):
            declared_command = ekn_opts.attr("preApplyCommand")
            # `to_python` first, because `realise_string` on a null is an
            # error and null is the ordinary case. `realise_string` then
            # builds what the Nix string context names, so the program
            # exists on disk before anything tries to run it.
            if await declared_command.to_python() is not None:
                with timed_stage("kubeapply: realise ekn.preApplyCommand"):
                    pre_apply_command = await declared_command.realise_string()

        return KubeApplyConfigResult.model_validate(
            {
                "groups": groups,
                "environment": environment,
                "resource_priority": await proxy.attr("ekn").attr("resourcePriority").to_python(),
                "sops_age_identities": await proxy.attr("kubernetes").attr("sopsAgeIdentities").to_python(),
                "handAppliedUnits": hand_applied,
                "excluded_units": list(exclude),
                "declaredUnits": declared,
                "apiMappings": await proxy.attr("kubernetes").attr("apiMappings").to_python(),
                "enginePause": engine_pause,
                "assertCached": assert_cached,
                "assertCachedKeys": assert_cached_keys,
                "unitFieldManagers": unit_managers,
                "preApplyCommand": pre_apply_command,
                "clusterUid": cluster_uid,
                "cache": await _cache_config(proxy, named=_named_paths(groups)) if cache else None,
                "shipped_tofu_units": await _tofu_units(tofu_units_proxy, frozenset(shipped)) if shipped else [],
            }
        )


async def evaluate_cache_config(
    instance: Instance,
) -> CacheConfigResult:
    """Resolve `ekn.cacheTo` and the store paths to push there, for the
    automatic pre-git-push cache push (see `cli.py`'s `Deploy.run`).

    **The paths come from the manifest's text, not from its Nix string
    context**, and that is the whole point. Context is what a module can
    take away: nixkube's `discardStringContext` strips it from every
    `nixkube/discard` resource, and a push that followed context then copied
    nothing and reported success. Reading the text finds the same set
    `ekn.assertCached` asks about, so the push and the assertion cannot
    disagree about what this apply names.

    Building `internal.manifestJSONFile` realises every path the manifest
    still names *with* context, which is what makes them copyable. A path
    whose context was stripped is not realised by that build, and
    `push_closure_to_store` says so rather than pushing a smaller set.

    The manifest is `kubernetes.generated`. It has no raw file and no object of
    a unit with its own `modules`, so a path that only those name is not in the
    answer (nixidae/nixidae#2129).
    """
    async with _evaluator() as eval_:
        proxy = await _resolve_proxy(eval_, instance)
        return await _cache_config(await _kubernetes_config(proxy))


def _named_paths(groups: list[dict[str, Any]]) -> set[str]:
    """Every store path the groups' objects name, as their text names it."""
    return {f"{STORE_DIR}/{name}" for name in store_paths_in_text(json.dumps([group["objects"] for group in groups]))}


async def _cache_config(proxy: nix.Value, *, named: set[str] | None = None) -> CacheConfigResult:
    """`evaluate_cache_config`'s answer, from a cluster configuration already
    evaluated. `ekn kubeapply` asks it of the evaluation it applies, so the
    push and the apply read the working tree once (#1130).

    *named*: the paths the objects to apply name, built already
    (`_groups`). Without it, the paths come from building
    `internal.manifestJSONFile`, which names every object's."""
    declared = await proxy.attr("ekn").attr("cacheTo").to_python()
    if declared is None:
        return CacheConfigResult.model_validate({"cache_to": []})
    # A bare string is the ordinary one-destination case; normalise it
    # here so nothing downstream has to branch on the shape.
    cache_to = [declared] if isinstance(declared, str) else declared

    timeout_sec = await proxy.attr("ekn").attr("cacheTimeoutSec").to_python()
    accept_new = await proxy.attr("ekn").attr("cacheAcceptNewHostKeys").to_python()

    if named is None:
        with timed_stage("cache-push: build the manifest and realise its closure"):
            manifest_out = await proxy.attr("internal").attr("manifestJSONFile").realise_string()
        named = {f"{STORE_DIR}/{name}" for name in store_paths_in_text(await Path(manifest_out).read_text())}
    cache_paths = sorted(named)
    return CacheConfigResult.model_validate(
        {
            "cache_to": cache_to,
            "cache_paths": cache_paths,
            "cache_timeout_sec": timeout_sec,
            "cache_accept_new_host_keys": accept_new,
        }
    )


async def realise_attr(
    file: str | PathLike[str] | None,
    flake_uri: str | None,
    attr_path: str,
) -> str:
    """Build the Nix value at `attr_path` and return its realised store path.

    Backs `ekn pushcache`: builds an arbitrary user-specified attribute
    (whose rendered value keeps Nix string context on every store path it
    references) and realises that context -- i.e. actually builds the full
    closure -- so `push_closure_to_store` has a real path to copy.
    """
    async with _evaluator() as eval_:
        if flake_uri is not None:
            proxy = await eval_.flake(flake_uri)
        elif file is not None:
            proxy = await eval_.file(str(file))
        else:
            raise ValueError("specify --file or --flake")

        proxy = await proxy.select(attr_path)

        return await proxy.realise_string()


_MIB = 1024 * 1024

_SSH_STORE_SCHEMES = frozenset({"ssh", "ssh-ng"})


def ssh_destination(uri: str) -> SplitResult | None:
    """*uri* parsed, when it names a store Nix reaches over ssh. Else `None`.

    `urlsplit` and not a regex, so a `?ssh-key=...` query stays out of the
    host name and a `:2222` port stays out of it too.
    """
    split = urlsplit(uri)
    return split if split.scheme in _SSH_STORE_SCHEMES and split.hostname else None


def ssh_opts_for_push(uri: str, current: str | None, *, accept_new_host_keys: bool) -> str | None:
    """The `NIX_SSHOPTS` a push to *uri* wants, or `None` to keep *current*.

    Nix hands this variable to OpenSSH verbatim, so `accept-new` here makes
    the same trust-on-first-use decision an operator makes by hand after a
    push failed on an unknown key. `ekn deploy` cannot prompt, so the
    alternative is not a stricter deploy but a stopped one.
    `ekn.cacheAcceptNewHostKeys` holds the whole argument. Issue #18.

    A `current` that already names `StrictHostKeyChecking` is an explicit
    answer to this question, so it wins.
    """
    if not accept_new_host_keys or ssh_destination(uri) is None:
        return None
    if "StrictHostKeyChecking" in (current or ""):
        return None
    return f"{current or ''} -o StrictHostKeyChecking=accept-new".strip()


_SSH_PROBE_SECONDS = 5

#: Lower-cased fragments of OpenSSH's own stderr. Matching the text is what
#: there is: ssh exits 255 for every one of these.
_CHANGED_KEY_SIGN = "remote host identification has changed"
_UNKNOWN_KEY_SIGNS = ("host key verification failed", "host key is known")
_UNREACHABLE_SIGNS = (
    "connection refused",
    "connection timed out",
    "could not resolve hostname",
    "name or service not known",
    "no route to host",
    "network is unreachable",
    "operation timed out",
)


def _classify_ssh_stderr(stderr: str, target: str, port: int | None) -> str | None:
    at_port = f" -p {port}" if port else ""
    lowered = stderr.lower()
    if _CHANGED_KEY_SIGN in lowered:
        host = target.partition("@")[2] or target
        return (
            f"{target}'s host key changed since this machine recorded it. "
            f"Check why, then `ssh-keygen -R {host}` to drop the old one."
        )
    if any(sign in lowered for sign in _UNKNOWN_KEY_SIGNS):
        return (
            f"{target}'s host key is not trusted here, and that is enough to fail the push. "
            f"`ssh -o StrictHostKeyChecking=accept-new{at_port} {target}` accepts it, "
            f"and `ekn.cacheAcceptNewHostKeys` does the same on every push."
        )
    if any(sign in lowered for sign in _UNREACHABLE_SIGNS):
        return f"{target} did not answer ssh, so the host key is not the problem: {stderr.strip().splitlines()[-1]}"
    return None


async def ssh_failure_hint(uri: str) -> str | None:
    """Why a push to *uri* failed, said in the terms Nix does not use.

    Nix reports `failed to start SSH connection to '<host>'` for an unknown
    host key, a refused connection and a rejected login alike, and those need
    different answers. One ssh of our own, after the failure, separates them:
    it reads the same `ssh_config` and the same `known_hosts` files as the
    ssh Nix started, including `/etc/ssh/ssh_known_hosts`, which
    `ssh-keygen -F` never looks at. Issue #18.

    `StrictHostKeyChecking=yes`, never `accept-new`: a diagnosis must not
    change what the machine trusts, and `ekn.cacheAcceptNewHostKeys` has
    already had its turn by the time this runs.

    `None` where there is nothing to add -- a non-ssh destination, no ssh on
    `PATH`, or a host that answered and refused the login.
    """
    split = ssh_destination(uri)
    if split is None:
        return None
    target = f"{split.username}@{split.hostname}" if split.username else str(split.hostname)
    argv = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        f"ConnectTimeout={_SSH_PROBE_SECONDS}",
        *(["-p", str(split.port)] if split.port else []),
        target,
        "exit",
    ]
    try:
        with anyio.fail_after(_SSH_PROBE_SECONDS * 3):
            result = await anyio.run_process(argv, check=False)
    except (OSError, TimeoutError):
        return None
    return _classify_ssh_stderr(result.stderr.decode(errors="replace"), target, split.port)


@contextmanager
def _pushing_ssh_opts(uri: str, *, accept_new_host_keys: bool) -> Generator[None]:
    """Hold `ssh_opts_for_push`'s answer in the environment, then restore it.

    **Outside the session, not inside it.** The RPC worker that opens the
    destination store inherits this process's environment when it spawns, and
    libnixstore reads `NIX_SSHOPTS` when it starts ssh.
    """
    opts = ssh_opts_for_push(uri, os.environ.get("NIX_SSHOPTS"), accept_new_host_keys=accept_new_host_keys)
    if opts is None:
        yield
        return
    previous = os.environ.get("NIX_SSHOPTS")
    os.environ["NIX_SSHOPTS"] = opts
    try:
        yield
    finally:
        if previous is None:
            del os.environ["NIX_SSHOPTS"]
        else:
            os.environ["NIX_SSHOPTS"] = previous


class _NarSized(Protocol):
    def nar_size(self) -> int: ...


class ClosureReader(Protocol):
    """The reads `_closure_size` makes of the source; `AsyncStore` is one."""

    async def compute_fs_closure(self, paths: list[StorePath], /) -> list[StorePath]: ...

    async def query_path_info(self, path: StorePath, /) -> _NarSized: ...


class ValidPathsReader(Protocol):
    """The read `_closure_size` makes of the destination; `AsyncStore` is one."""

    async def query_valid_paths(self, paths: list[StorePath], /) -> list[StorePath]: ...


@dataclass(frozen=True, slots=True)
class ClosureSize:
    """A closure, and the part of it that the destination lacks."""

    paths: int
    nar_bytes: int
    missing_paths: int
    missing_nar_bytes: int


class PathChecker(Protocol):
    """The read `_refuse_unrealised` makes of a store; `AsyncStore` is one."""

    async def is_valid_path(self, path: StorePath, /) -> bool: ...


async def _closure_size(source: ClosureReader, dest: ValidPathsReader, paths: list[str]) -> ClosureSize:
    """How much the copy covers, and how much of it *dest* lacks, in paths and NAR bytes.

    The sizes come from *source*, a local store. *dest* answers one query for
    the whole closure, as the copy itself asks it. What *dest* lacks is the
    most that goes over the link: it can fetch a part from its substituters.
    """
    closure = await source.compute_fs_closure([nix.store_path(path) for path in paths])
    held = {path.to_string() for path in await dest.query_valid_paths(closure)} if closure else set()
    nar_bytes = missing_paths = missing_nar_bytes = 0
    for member in closure:
        size = (await source.query_path_info(member)).nar_size()
        nar_bytes += size
        if member.to_string() not in held:
            missing_paths += 1
            missing_nar_bytes += size
    return ClosureSize(len(closure), nar_bytes, missing_paths, missing_nar_bytes)


class UnrealisedPathsError(EknError):
    """The push was refused because this machine does not hold every path."""


async def _refuse_unrealised(
    source: PathChecker, paths: list[str], dest: PathChecker | None = None, builds: PathChecker | None = None
) -> tuple[list[str], list[str]]:
    """Stop before a copy that would silently move a smaller set.

    A path the manifest names as text is not necessarily on this machine.
    nixkube's `discardStringContext` strips Nix string context from every
    `nixkube/discard` resource, so building the manifest does not realise
    what those resources name -- and the node and pynixd environments are
    exactly those resources.

    Refusing is the point. A push that followed Nix string context did not
    have these paths in its set at all, so it reported success having moved
    nothing a node needs.

    A path the destination already holds is not missing: a build in that
    store (`building_in`) leaves it there and nowhere else. A path the
    build store holds is not missing either: the objects are read without
    copying their outputs back (`Value.to_json_with_outputs_built`).

    Returns the paths to copy from this machine, then those to copy from
    the build store.
    """
    local = [path for path in paths if await source.is_valid_path(nix.store_path(path))]
    missing = [path for path in paths if path not in local]
    if dest is not None:
        missing = [path for path in missing if not await dest.is_valid_path(nix.store_path(path))]
    built = [path for path in missing if builds is not None and await builds.is_valid_path(nix.store_path(path))]
    missing = [path for path in missing if path not in built]
    if not missing:
        return local, built
    listed = "\n".join(f"  {path}" for path in missing)
    raise UnrealisedPathsError(
        f"the manifest names {len(missing)} store path(s) this machine does not have, "
        f"so the push would move a smaller set than the apply needs:\n{listed}\n"
        "nixkube strips Nix string context from `nixkube/discard` resources, which is "
        "what leaves them unbuilt. Set `nixkube.discardStringContext = false` to keep it."
    )


async def push_closure_to_store(  # noqa: PLR0913 -- tracked complexity/arg-count debt, nixidae/nixidae#2027
    paths: list[str],
    to: str,
    *,
    substitute_on_destination: bool = True,
    check_sigs: bool = False,
    timeout_sec: float | None = None,
    accept_new_host_keys: bool = False,
) -> None:
    """Copy the closure of already-realised `paths` to the store at `to`.

    Pure store-to-store copy, no evaluation involved -- backs both
    `ekn pushcache` (paths from `realise_attr`) and `Deploy`'s automatic
    pre-git-push cache push (paths from `evaluate_cache_config`). Opens a
    fresh source + destination store pair in one session, rather than reusing
    whatever store originally realised the paths -- the physical Nix store on
    disk is what actually matters, not which Store handle built it.

    `timeout_sec` bounds the whole copy and raises `TimeoutError` when it
    runs out. There is a bound because a store URI naming a host that drops
    packets rather than refusing them leaves ssh in `SYN-SENT` until the
    kernel gives up on its SYN retries -- minutes, silently, and a deploy
    that looks hung rather than failed. See easykubenix issue #20.

    The deadline is outside the `async with`, so expiry unwinds the session
    as well, and the stores it opened close with it.

    `accept_new_host_keys` covers an ssh destination whose key this machine
    has never seen -- see `ssh_opts_for_push`.

    `substitute_on_destination` lets the destination fetch a path from its
    own substituters instead of taking it over the link. On by default: the
    destination is usually closer to a public cache than to this machine,
    and the paths that matter here are the ones a cluster already publishes.
    """
    with _pushing_ssh_opts(to, accept_new_host_keys=accept_new_host_keys), anyio.fail_after(timeout_sec):
        async with nix.session(verbosity=_VERBOSITY.get()) as session:
            source = session.store()
            dest = session.store(to)
            build_uri = _BUILD_STORE.get()
            builds = session.store(build_uri) if build_uri not in {None, to} else None
            paths, built = await _refuse_unrealised(source, paths, dest, builds)
            if builds is not None and built:
                await builds.copy_closure(
                    dest,
                    [nix.store_path(path) for path in built],
                    check_sigs=check_sigs,
                    substitute=substitute_on_destination,
                )
            size = await _closure_size(source, dest, paths)
            _log.info(
                "ensuring closure",
                closure_paths=size.paths,
                closure_mib=round(size.nar_bytes / _MIB, 1),
                missing_paths=size.missing_paths,
                missing_mib=round(size.missing_nar_bytes / _MIB, 1),
                to=to,
            )
            started = time.monotonic()
            await source.copy_closure(
                dest,
                [nix.store_path(path) for path in paths],
                check_sigs=check_sigs,
                substitute=substitute_on_destination,
            )
            _log.info(
                "closure present",
                closure_paths=size.paths,
                added_paths=size.missing_paths,
                added_mib=round(size.missing_nar_bytes / _MIB, 1),
                seconds=round(time.monotonic() - started, 1),
                to=to,
            )


async def _validation_config(proxy: Any) -> ValidationResult:
    proxy = await _kubernetes_config(proxy)

    # Deliberately does not force kubernetes.generated/generatedByPath/
    # deploymentUnits: Validate.run() applies manifests via
    # internal.manifestJSONFile (a derivation built straight from
    # kubernetes.generated, see internal.nix) and never reads the fields
    # this function returns beyond what's assembled below -- forcing them
    # here would just be wasted eval work.
    v = proxy.attr("validation")
    with timed_stage("validate: to_python cheap validation/apply fields"):
        kubeadm_config = await v.attr("kubeadmConfig").to_python()
        pod_subnet = await v.attr("podSubnet").to_python()
        service_subnet = await v.attr("serviceSubnet").to_python()
        debug = await v.attr("debug").to_python()
        k8s_version = await proxy.attr("kubernetes").attr("package").attr("version").to_python()

        # ekn.resourcePriority/environment are plain data (no build), used by
        # Validate.run()'s kr8s-based apply_and_prune -- see apply.py. They used
        # to live under `kluctl.*` and be handed to `kluctl deploy`; nothing
        # about them was ever kluctl-specific.
        resource_priority = await proxy.attr("ekn").attr("resourcePriority").to_python()
        environment = await proxy.attr("ekn").attr("environment").to_python()

        # Cheap -- just {kind, namespace, name} triples, not full objects (see
        # kubernetes.nix's novalidateKeys) -- lets Validate.run() skip applying
        # objects that can never be meaningfully verified in this ephemeral
        # harness without re-forcing the entire generated set a second time.
        novalidate_keys = await proxy.attr("kubernetes").attr("novalidateKeys").to_python()

    with timed_stage("validate: build etcdPackage"):
        etcd_out = await v.attr("etcdPackage").realise_string()
    with timed_stage("validate: build openapiSpec"):
        openapi_spec = await v.attr("openapiSpec").realise_string()
    with timed_stage("validate: build kubernetes.package"):
        k8s_out = await proxy.attr("kubernetes").attr("package").realise_string()
    with timed_stage("validate: build internal.manifestJSONFile (forces kubernetes.generated)"):
        manifest_out = await proxy.attr("internal").attr("manifestJSONFile").realise_string()

    return ValidationResult.model_validate(
        {
            "config": {
                "kubernetes": {
                    "package": {"version": k8s_version, "outPath": k8s_out},
                },
                "validation": {
                    "kubeadmConfig": kubeadm_config,
                    "podSubnet": pod_subnet,
                    "serviceSubnet": service_subnet,
                    "debug": debug,
                    "etcdPackage": {"outPath": etcd_out},
                    "openapiSpec": openapi_spec,
                },
                "ekn": {
                    "resourcePriority": resource_priority,
                    "environment": environment,
                },
                "internal": {"manifestJSONFile": {"outPath": manifest_out}},
                "novalidateKeys": novalidate_keys,
            },
        }
    )


async def evaluate_validation_file(
    file: str | PathLike[str],
    attr_path: str | None,
) -> ValidationResult:
    async with _evaluator() as eval_:
        proxy = await eval_.file(str(file))
        if attr_path:
            proxy = await proxy.select(attr_path)
        return await _validation_config(proxy)


async def evaluate_validation_config(flake_uri: str, customer: str) -> ValidationResult:
    async with _evaluator() as eval_:
        proxy = await _resolve_proxy(eval_, Instance(flake_uri=flake_uri, customer=customer))
        return await _validation_config(proxy)


class SchemaCheckConfig(BaseModel):
    """What `ekn schemacheck` reads. See `ekn.schemacheck`."""

    manifest_json_file: str
    kubernetes_version: str
    #: `validation.openapiSpec`, realised.
    openapi_spec: str
    cluster_uid: str | None
    #: `ekn.environment`, read only for a check against a live cluster: the
    #: fence names it, and an offline check has no fence.
    environment: str | None


@dataclass(frozen=True, slots=True)
class Identity:
    """Which cluster an instance is for: `ekn.environment` and `ekn.clusterUid`."""

    environment: str
    cluster_uid: str | None
    #: `ekn.buildStore`: a store this environment offers to build in.
    build_store: str | None = None
    #: `ekn.buildStoreKeys`: the public keys that store signs with.
    build_store_keys: tuple[str, ...] = ()


async def evaluate_identity(instance: Instance) -> Identity:
    """The instance's environment name and declared cluster uid, and nothing else.

    For a caller that must fence a cluster before it does anything that
    needs a render: a lease, a status read. It forces two option values, so
    it costs a fraction of `evaluate_kubeapply_config`. A root resolves to
    its one Kubernetes unit, as everywhere else.
    """
    async with _evaluator() as eval_:
        proxy = await _kubernetes_config(await _resolve_proxy(eval_, instance))
        ekn_opts = proxy.attr("ekn")
        cluster_uid = await ekn_opts.attr("clusterUid").to_python() if await ekn_opts.has_attr("clusterUid") else None
        build_store = await ekn_opts.attr("buildStore").to_python() if await ekn_opts.has_attr("buildStore") else None
        keys = await ekn_opts.attr("buildStoreKeys").to_python() if await ekn_opts.has_attr("buildStoreKeys") else []
        return Identity(
            environment=str(await ekn_opts.attr("environment").to_python()),
            cluster_uid=cast("str | None", cluster_uid),
            build_store=cast("str | None", build_store),
            build_store_keys=tuple(str(key) for key in cast("list[object]", keys)),
        )


async def evaluate_schemacheck_config(
    instance: Instance,
    *,
    live: bool,
) -> SchemaCheckConfig:
    async with _evaluator() as eval_:
        proxy = await _resolve_proxy(eval_, instance)
        proxy = await _kubernetes_config(proxy)
        ekn_opts = proxy.attr("ekn")
        cluster_uid = await ekn_opts.attr("clusterUid").to_python() if await ekn_opts.has_attr("clusterUid") else None
        with timed_stage("schemacheck: build internal.manifestJSONFile (forces kubernetes.generated)"):
            manifest_out = await proxy.attr("internal").attr("manifestJSONFile").realise_string()
        with timed_stage("schemacheck: build validation.openapiSpec"):
            spec_out = await proxy.attr("validation").attr("openapiSpec").realise_string()
        return SchemaCheckConfig(
            manifest_json_file=manifest_out,
            kubernetes_version=str(await proxy.attr("kubernetes").attr("package").attr("version").to_python()),
            openapi_spec=spec_out,
            cluster_uid=cast("str | None", cluster_uid),
            environment=str(await ekn_opts.attr("environment").to_python()) if live else None,
        )


__all__ = [
    "GitOpsManifestsResult",
    "GitOpsTargetEntry",
    "Identity",
    "Instance",
    "NixError",
    "SchemaCheckConfig",
    "SopsAgeIdentity",
    "building_in",
    "evaluate",
    "evaluate_file",
    "evaluate_file_multi",
    "evaluate_flake",
    "evaluate_flake_ekn",
    "evaluate_generated_with_spec",
    "evaluate_gitops_manifests",
    "evaluate_identity",
    "evaluate_kubeapply_config",
    "evaluate_schemacheck_config",
    "evaluate_validation_config",
    "evaluate_validation_file",
    "evaluate_with_fod_update",
    "timed_stage",
]
