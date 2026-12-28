"""Apply an instance's objects to a cluster: the body of `ekn kubeapply`.

`ekn.cli` parses the flags; this module holds what a program that imports ekn
calls.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path as _Path
from typing import TYPE_CHECKING, Any, TypedDict, cast

import anyio
import structlog
from kappy.apply import KindNotServedError, api_object_key, build_object
from kappy.converge import DEFAULT_CONCURRENCY, DEFAULT_SETTLE_SECONDS, DEFAULT_WAIT_SECONDS, object_key
from kappy.directapply import report_failures
from kappy.readiness import DEFAULT_READY_SECONDS
from pydantic import ValidationError

from ekn import cachepush, clusterfence, enginepause, fastcache, kubeclient, livestate, schemagate, seeds, storecheck
from ekn.engine import DELIVERY_MANAGERS, ENVIRONMENT_LABEL, apply_and_prune, converge_direct, prune_generation
from ekn.errors import EknError
from ekn.eval import Instance, evaluate_kubeapply_config, timed_stage
from ekn.packageplaceholders import evaluation_mode as package_placeholder_evaluation
from ekn.sops import ensure_age_identities, maybe_decrypt
from ekn.validation import load_manifest_objects, prepare_validation_objects

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Collection, Iterable, Mapping, Sequence
    from os import PathLike

    import kr8s.asyncio
    from kappy.apply import Manifest, ObjectKey, Prunable
    from kr8s.asyncio.objects import APIObject

    from ekn.eval import ApplyGroup, KubeApplyConfigResult

_log = structlog.get_logger()


class KubeApplyError(EknError):
    """The apply cannot go on."""


async def run_pre_apply(
    cfg: KubeApplyConfigResult,
    *,
    target: str | None,
    cache_push: bool = True,
    cache_allow_failure: bool = False,
) -> None:
    """Run `ekn.preApplyCommand`, and stop the apply if it fails.

    **The manifest is the objects this apply sends, not the whole instance.**
    A `--target` slice is the slice, so a hook that reads store paths out of
    it sees those that this apply names. Seeds are not resolved yet and SOPS
    objects are still encrypted: `apply_groups` does both later. Issue #5.

    **A non-zero exit always aborts.** A hook that pushes a closure and
    fails, ignored, leaves a cluster pointed at store paths nothing it can
    reach holds -- which is the bug this hook is usually written to avoid.
    So there is no `--pre-apply-allow-failure`: the hook decides what it
    tolerates, and `ekn` tells it what the deploy tolerates through
    `EKN_CACHE_ALLOW_FAILURE` and `EKN_CACHE_PUSH`. A hook that wants to be
    advisory exits 0 itself.
    """
    command = cfg.pre_apply_command
    if command is None:
        return

    with tempfile.TemporaryDirectory(prefix="ekn-preapply-") as tmp:
        manifest = _Path(tmp) / "manifest.json"
        manifest.write_text(json.dumps({"apiVersion": "v1", "kind": "List", "items": cfg.objects}, indent=2))
        env = {
            **os.environ,
            "EKN_MANIFEST": str(manifest),
            "EKN_ENVIRONMENT": cfg.environment,
            "EKN_TARGET": target or "",
            # What the deploy around it tolerates, so the script can match
            # it. `1`/`0` rather than `true`/`false`: `[ "$X" = 1 ]` in a
            # POSIX shell needs no case handling.
            "EKN_CACHE_PUSH": "1" if cache_push else "0",
            "EKN_CACHE_ALLOW_FAILURE": "1" if cache_allow_failure else "0",
        }
        _log.info(f"running ekn.preApplyCommand: {command}")
        with timed_stage("kubeapply: preApplyCommand"):
            # The hook's own output goes to this terminal; see `release.git_push`.
            completed = await anyio.run_process(
                [command, str(manifest)],
                stdout=None,
                stderr=None,
                env=env,
                check=False,
            )
            rc = completed.returncode
    if rc != 0:
        msg = f"ekn.preApplyCommand exited {rc} -- nothing has been applied"
        _log.error(msg)
        raise KubeApplyError(msg, logged=True)


@dataclass(frozen=True)
class ConvergeOptions:
    """The `--converge` knobs, passed as one object.

    Grouped so `apply_groups` does not grow four more parameters for a mode
    that either is on or is not.
    """

    enabled: bool = False
    concurrency: int = DEFAULT_CONCURRENCY
    settle_seconds: float = DEFAULT_SETTLE_SECONDS
    wait_seconds: float = DEFAULT_WAIT_SECONDS
    allow_recreate: bool = False


class PruneScope(TypedDict):
    """Where a prune of one group looks, and whose objects it may delete."""

    environment: str
    unit: str | None
    hand_applied: Collection[str]
    declared_units: Collection[str] | None
    prune_kinds: Mapping[str, str]
    delivery_managers: Collection[str]


def prune_scope(cfg: KubeApplyConfigResult, group: ApplyGroup) -> PruneScope:
    """The prune scope of *group*, for both apply paths and for `would_prune`."""
    return {
        "environment": cfg.environment,
        "unit": group.unit,
        "hand_applied": cfg.spared_units,
        "declared_units": cfg.declared_units,
        # Every kind the configuration knows, so a prune finds the objects
        # of a component removed from it. Without this the scan covers
        # only kinds this apply still touches, which is precisely the set
        # a removal empties.
        "prune_kinds": cfg.api_mappings,
        "delivery_managers": {*DELIVERY_MANAGERS, group.field_manager},
    }


def refuse_unknown_prune_scope(cfg: KubeApplyConfigResult) -> None:
    """Raise when *cfg* cannot say which units a whole-instance prune must leave alone."""
    if any(group.unit is None for group in cfg.groups) and cfg.hand_applied_units is None:
        raise KubeApplyError(
            "refusing a whole-instance --prune: this configuration does not offer "
            "deployment.handAppliedUnits, so the units that must not be pruned are unknown.\n"
            "That list is what keeps the prune away from a bootstrap unit's objects -- "
            "ArgoCD, the CNI -- which carry the environment label but are never in a "
            "whole-instance apply's desired set.\n"
            "Update easykubenix, or apply a single unit with --target <name> --prune."
        )


async def would_prune(
    cfg: KubeApplyConfigResult,
    objects: Sequence[Sequence[Manifest]],
    *,
    api: kr8s.asyncio.Api,
) -> list[Prunable]:
    """What `apply_groups` with ``prune=True`` deletes, in its order. Deletes nothing.

    *objects* holds the decrypted objects of each of *cfg*'s groups: all of
    them, because one that is missing here reads as removed.
    """
    refuse_unknown_prune_scope(cfg)
    found: list[Prunable] = []
    # An object that moved between two units of one apply has the label of its
    # new unit once that unit is applied, and is then in no later group's scope.
    elsewhere: set[tuple[str, ObjectKey]] = set()
    for group, specs in zip(cfg.groups, objects, strict=True):
        desired: dict[ObjectKey, type[APIObject]] = {}
        for spec in specs:
            try:
                obj = await build_object(spec, api)
            except KindNotServedError:
                # The CRD comes with this apply, so no such object is live. A
                # kind served in another version only is: keep its key.
                elsewhere.add((_api_group(str(spec.get("apiVersion"))), object_key(spec)))
                continue
            desired[api_object_key(obj)] = type(obj)
        if group.prunable:
            pruned = await prune_generation(api, desired=desired, dry_run=True, **prune_scope(cfg, group))
            found += [item for item in pruned if (_api_group(item.cls.version), item.key) not in elsewhere]
        elsewhere |= {(_api_group(cls.version), key) for key, cls in desired.items()}
    return found


def _api_group(api_version: str) -> str:
    return api_version.rpartition("/")[0]


async def _converge_group(  # noqa: PLR0913 -- the same state `apply_and_prune` takes, for the same apply
    group: ApplyGroup,
    objects: list[dict[str, Any]],
    *,
    api: kr8s.asyncio.Api,
    cfg: KubeApplyConfigResult,
    options: ConvergeOptions,
    prune: bool,
    protect: set[ObjectKey],
    unit_managers: Mapping[str, str] | None,
    cache: fastcache.ApplyCache | None = None,
    ready_seconds: float = DEFAULT_READY_SECONDS,
) -> None:
    """One group, converged rather than applied in barriers.

    Exits non-zero on any object that did not converge. A converging run that
    ended with failures and exited 0 would be worse than the aborting apply
    it replaces: the failures are *reported*, so the run looks like it said
    something, and a `&&` chain carries on regardless.

    **The prune runs only after everything converged**, and that ordering is
    the whole safety of it. Pruning deletes what this generation does not
    contain, and an object that failed to apply is indistinguishable from one
    the configuration dropped if you only look at the cluster.
    """
    with timed_stage("kubeapply: converge", objects=len(objects)):
        report, desired = await converge_direct(
            objects,
            api=api,
            environment=cfg.environment,
            resource_priority=cfg.resource_priority,
            field_manager=group.field_manager,
            concurrency=options.concurrency,
            settle_seconds=options.settle_seconds,
            wait_seconds=options.wait_seconds,
            ready_seconds=ready_seconds,
            allow_recreate=options.allow_recreate,
            unit_managers=unit_managers,
            cache=cache,
        )
    report_failures(report)
    if not report.ok:
        scope = "instance" if group.unit is None else f"unit {group.unit}"
        raise KubeApplyError(
            f"{len(report.failures)} object(s) did not converge in this {scope}"
            + (". Nothing was pruned: a failed apply and a removed object look the same to a prune." if prune else "")
        )
    if prune:
        with timed_stage("kubeapply: prune"):
            await prune_generation(
                api,
                desired=desired,
                protect=protect,
                **prune_scope(cfg, group),
            )


@contextlib.asynccontextmanager
async def _engine_paused(
    workloads: list[enginepause.Workload],
    *,
    api: kr8s.asyncio.Api,
) -> AsyncIterator[set[ObjectKey]]:
    """Stop the engine for the body, and start it again whatever happens.

    Yields the object keys the body must neither apply nor prune. See
    `enginepause.without_pause_targets` for why both.

    **The resume is in a `finally`, and an exception during it is chained
    rather than swallowed.** The apply failing and the engine staying down
    are different problems with different urgencies, and a run that reports
    only the first leaves a cluster with no reconciler and nobody watching.
    """
    paused = await enginepause.pause(workloads, api=api)
    try:
        yield enginepause.object_keys(workloads)
    finally:
        failed = await enginepause.resume(paused, api=api)
        if failed:
            _log.error(enginepause.resume_reminder(paused))
            listed = "\n".join(f"  {entry}" for entry in failed)
            msg = f"the GitOps engine was not fully resumed:\n{listed}"
            raise EngineNotResumedError(msg)


async def hold_the_engine(
    cfg: KubeApplyConfigResult,
    *,
    api: kr8s.asyncio.Api,
    stack: contextlib.AsyncExitStack,
) -> set[ObjectKey]:
    """Pause the engine for the rest of the command, and say what it holds.

    Refuses when the configuration names no engine. An apply that believes
    the engine is stopped while it is running is the state `--pause-engine`
    exists to avoid, so the empty case must not look like success.
    """
    if not cfg.engine_pause:
        raise KubeApplyError(
            "--pause-engine, but this configuration names no engine to pause.\n"
            "Set deployment.engine.pause to the workloads holding cluster-wide write "
            "permission -- for a stock ArgoCD that is the application controller alone.\n"
            "Refusing rather than pausing nothing, because an apply that believes the "
            "engine is stopped while it is running is the state this flag exists to avoid."
        )
    workloads = [enginepause.Workload(namespace=w.namespace, name=w.name, kind=w.kind) for w in cfg.engine_pause]
    return await stack.enter_async_context(_engine_paused(workloads, api=api))


class EngineNotResumedError(EknError):
    """The apply finished and the engine is still scaled to zero.

    Its own type because it must not read as an apply failure: the apply may
    well have succeeded, and what needs attention is the cluster having no
    reconciler.
    """


async def apply_groups(  # noqa: PLR0913 -- each argument is one decision `ekn kubeapply` exposes as a flag
    cfg: KubeApplyConfigResult,
    *,
    api: kr8s.asyncio.Api,
    prune: bool,
    cluster: str | None = None,
    converge: ConvergeOptions | None = None,
    held_by_engine_pause: set[ObjectKey] | None = None,
    assume_unchanged: bool = False,
    ready_seconds: float = DEFAULT_READY_SECONDS,
) -> None:
    """Decrypt and seed-resolve every group, then apply them in order.

    Two passes, deliberately. A missing seed variable has to abort the whole
    run rather than leave a cluster half bootstrapped, and with `--target`
    pulling a dependency's objects in, "half" now means a dependency applied
    and the unit that needs it not. A seed already in the cluster with its
    variable unset is applied with the value the cluster already holds, so its
    other fields still reconcile -- see `seeds.resolve`.

    Split out of `KubeApply.run` to keep that method under the complexity
    limit.
    """
    if prune:
        refuse_unknown_prune_scope(cfg)

    prepared: list[tuple[ApplyGroup, seeds.SeedPlan]] = []
    try:
        with timed_stage("kubeapply: decrypt and resolve seeds"):
            for group in cfg.groups:
                decrypted = [await maybe_decrypt(obj) for obj in group.objects]
                prepared.append((group, await seeds.resolve(decrypted, api=api)))
    except (seeds.MissingVariablesError, seeds.UnresolvableSeedError, seeds.UnwrappedReferenceError) as exc:
        raise KubeApplyError(str(exc)) from exc
    for _group, plan in prepared:
        seeds.report(plan.actions)

    held = held_by_engine_pause or set()
    # Only while the engine is stopped. A whole-instance apply otherwise
    # writes everything as its own manager, which keeps conflict detection
    # for a run that happens again -- and a full deploy standing in for a
    # paused engine is not one of those. See `apply.field_manager_for`.
    unit_managers = cfg.unit_field_managers if held_by_engine_pause is not None else None

    # After seed resolution and before the first apply. A seed rewrites an
    # object's data, so checking earlier would assert paths this run is not
    # the one sending -- and checking later would be checking after the
    # damage.
    if cfg.assert_cached:
        sending = [spec for _group, plan in prepared for spec in plan.objects if object_key(spec) not in held]
        paths = storecheck.store_paths_in(sending)
        try:
            with timed_stage("kubeapply: assert every store path is fetchable", paths=len(paths)):
                await storecheck.assert_fetchable(
                    paths,
                    substituters=cfg.assert_cached,
                    trusted_keys=cfg.assert_cached_keys,
                    resign=storecheck.resend_unsigned,
                )
        except (storecheck.StorePathsUnavailableError, storecheck.NoSubstitutersError) as exc:
            raise KubeApplyError(str(exc)) from exc

    with timed_stage("kubeapply: open the apply cache"):
        cache = await open_apply_cache(
            api,
            environment=cfg.environment,
            kinds=_kinds_of(prepared),
            # The fence already read it. `None` here is a caller that has none --
            # no fenced command -- and `open_cache` reads it itself.
            cluster=cluster,
            assume_unchanged=assume_unchanged,
            never_record=_uncacheable(cfg),
            engine_managers=_engine_managers(cfg),
        )
    try:
        await _apply_prepared(
            prepared,
            cfg=cfg,
            api=api,
            prune=prune,
            converge=converge,
            held=held,
            unit_managers=unit_managers,
            cache=cache,
            ready_seconds=ready_seconds,
        )
    finally:
        if cache is not None:
            cache.save()
            report_cache(cache, assume_unchanged=assume_unchanged)


def report_cache(cache: fastcache.ApplyCache, *, assume_unchanged: bool) -> None:
    """What the cache did, in one line, for both apply commands.

    `assume_unchanged` is on it because without it `skipped=0` has two
    readings and the operator cannot tell them apart: everything changed, or
    the flag was never passed. Reported after a full apply of 1235 objects
    took an apiserver to 4 GB and the `skipped=0` in the log said nothing
    about why.

    The sweep's own size goes here rather than in `livestate`, which logs it
    at DEBUG -- and `main` fixes the level at INFO, so nothing reads that.
    This line is where somebody looks for it anyway.

    `cold` is how many of the skips were decided by the rendered hash rather
    than by a record of this machine's own. It is most of them on a first run
    and zero on a settled one, which is the difference between "the cache
    worked" and "the cache was empty and the annotation carried it".
    """
    swept = {"swept": len(cache.live), "kinds": cache.swept_kinds, "cold": cache.cold} if cache.live is not None else {}
    _log.info(
        "apply cache",
        skipped=cache.skipped,
        recorded=cache.recorded,
        assume_unchanged=assume_unchanged,
        **swept,
        path=str(cache.path),
    )


async def open_apply_cache(  # noqa: PLR0913 -- one cache, and each argument is a different thing it must not get wrong
    api: kr8s.asyncio.Api,
    *,
    environment: str,
    kinds: set[tuple[str, str]],
    cluster: str | None = None,
    assume_unchanged: bool = False,
    never_record: set[ObjectKey] | None = None,
    engine_managers: set[str] | None = None,
) -> fastcache.ApplyCache | None:
    """The record of what this machine applied, and what the cluster holds now.

    The sweep runs only under `--assume-unchanged`, because it is the only
    thing that reads it: an ordinary apply sends every object regardless and
    would pay one LIST per kind for an answer it never asks for.
    """
    cache = await fastcache.open_cache(
        api,
        environment=environment,
        cluster=cluster,
        assume_unchanged=assume_unchanged,
        never_record=never_record or set(),
        engine_managers=engine_managers or set(),
    )
    if cache is None or not assume_unchanged:
        return cache
    cache.swept_kinds = len(kinds)
    cache.live = await livestate.sweep(
        api,
        kinds,
        # Everything `ekn` applies carries it, so an object without it is not
        # one this cache has an entry for. It narrows the sweep to this
        # environment on a cluster that holds several.
        selector=f"{ENVIRONMENT_LABEL}={environment}",
    )
    if not cache.primed():
        _log.info(
            "--assume-unchanged: nothing recorded for this environment yet, so this run applies "
            "everything and records where each object landed. Later runs skip what nothing has written.",
            cache=str(cache.path),
        )
    return cache


def _kinds_of(prepared: list[tuple[ApplyGroup, seeds.SeedPlan]]) -> set[tuple[str, str]]:
    """Every `(kind, apiVersion)` this run could skip an object of.

    The sweep's scope, and deliberately not `kubernetes.apiMappings`: a prune
    scans every kind the configuration knows, because a removed object is one
    this run does not mention. A skip is only ever about an object this run
    does mention.
    """
    return {
        (str(spec.get("kind")), str(spec.get("apiVersion", "v1"))) for _group, plan in prepared for spec in plan.objects
    }


def _engine_managers(cfg: KubeApplyConfigResult) -> set[str]:
    """Who else is expected to own fields on this configuration's objects.

    Not a new option: `deployment.units.<name>.fieldManager` already names
    "the controller that takes the objects over afterwards", which is exactly
    the question, and a unit that names none inherits `deployment.fieldManager`.

    The two constants are not optional. `kube-controller-manager` owns fields
    on a Deployment and `kube-apiserver` on a CustomResourceDefinition, on
    every real cluster and by design -- and CRDs are where a cold run's whole
    cost lives, so leaving them out would make the one case this exists for
    unskippable.

    It only ever loosens `livestate.skippable`, which is why it can be derived
    rather than declared: too narrow costs speed, never correctness.
    """
    return {*cfg.unit_field_managers.values(), "kube-controller-manager", "kube-apiserver"}


def uncacheable_objects(objects: Iterable[dict[str, Any]]) -> set[ObjectKey]:
    """Objects `fastcache` must never write a digest for.

    A SOPS-encrypted object and a seeded one both carry a value that is not in
    git, and the rest of the manifest is. So a digest of what was sent is a
    brute-force oracle for that one field, and the cheap answer is to send
    these every time -- there are tens of them, not hundreds.

    **The manifest as rendered, before decryption and before seed
    resolution.** Both steps remove the marker that says which object this is
    about, so the same set computed one step later is empty and says nothing.
    """
    return {object_key(obj) for obj in objects if isinstance(obj.get("sops"), dict) or seeds.is_seeded(obj)}


def _uncacheable(cfg: KubeApplyConfigResult) -> set[ObjectKey]:
    """`uncacheable_objects` over every group's rendered manifest."""
    return uncacheable_objects(obj for group in cfg.groups for obj in group.objects)


async def _apply_prepared(  # noqa: PLR0913 -- the state `apply_groups` built, handed on whole
    prepared: list[tuple[ApplyGroup, seeds.SeedPlan]],
    *,
    cfg: KubeApplyConfigResult,
    api: kr8s.asyncio.Api,
    prune: bool,
    converge: ConvergeOptions | None,
    held: set[ObjectKey],
    unit_managers: Mapping[str, str] | None,
    cache: fastcache.ApplyCache | None,
    ready_seconds: float,
) -> None:
    """Apply each prepared group, in order.

    Split from `apply_groups` so the cache is saved in one `finally` around
    the whole loop, rather than per group.
    """
    for group, plan in prepared:
        unit = group.unit or ""
        with timed_stage(f"kubeapply: apply {unit or 'the instance'}", unit=unit, objects=len(plan.objects)):
            # Both halves, and neither is safe alone. Applying a paused workload
            # re-applies its replica count and wakes the engine mid-apply;
            # skipping it without protecting it makes it absent from the desired
            # set, which a prune answers with a delete. See
            # `enginepause.without_pause_targets`.
            objects = [spec for spec in plan.objects if object_key(spec) not in held]
            protected = plan.protected | held
            if converge is not None and converge.enabled:
                await _converge_group(
                    group,
                    objects,
                    api=api,
                    cfg=cfg,
                    options=converge,
                    prune=prune and group.prunable,
                    protect=protected,
                    unit_managers=unit_managers,
                    cache=cache,
                    ready_seconds=ready_seconds,
                )
                continue
            await apply_and_prune(
                objects,
                api=api,
                field_manager=group.field_manager,
                resource_priority=cfg.resource_priority,
                **prune_scope(cfg, group),
                # A dependency's objects are applied, not pruned: a `--prune`
                # that deletes in a scope nobody asked about is a surprise. See
                # `ApplyGroup.prunable`.
                prune=prune and group.prunable,
                # A seed whose variable is unset is not ours to delete, and nor is
                # a workload this run has scaled to zero. See `SeedPlan.protected`
                # and `enginepause`.
                protect=protected,
                cache=cache,
                ready_seconds=ready_seconds,
            )


@dataclass(frozen=True, kw_only=True)
class Options:
    """What `ekn kubeapply` takes as flags, for a program that calls `kubeapply`.

    Each field has the default the flag has. `ekn kubeapply --help` says what
    each one does.
    """

    targets: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    """Apply the whole instance less these units, and prune none of theirs.
    Does not combine with `targets`."""
    prune: bool = False
    converge: ConvergeOptions = ConvergeOptions()
    ready_seconds: float = DEFAULT_READY_SECONDS
    assume_unchanged: bool = False
    pause_engine: bool = False
    skip_schema_check: bool = False
    cache_push: bool = True
    cache_allow_failure: bool = False
    unidentified_cluster: bool = False
    """Apply although `ekn.clusterUid` is unset: `--i-dont-know-which-cluster-this-is`."""


async def kubeapply(
    instance: Instance,
    options: Options | None = None,
    *,
    kubeconfig: str | None = None,
) -> None:
    """Evaluate *instance* and apply its objects to the cluster *kubeconfig* names.

    `None` is the ambient kubeconfig. The caller prepares the working tree
    first (`ekn.worktree.prepare`), as `ekn kubeapply` does.

    Raises `KubeApplyError` for a configuration that cannot be applied,
    `NixError` for a failed evaluation and `kr8s.ServerError` for an apply the
    API server refused.
    """
    options = options or Options()
    targets = ",".join(options.targets)
    with package_placeholder_evaluation(enabled=False), timed_stage("kubeapply", targets=targets):
        try:
            with timed_stage("kubeapply: evaluate"):
                cfg = await evaluate_kubeapply_config(
                    instance,
                    options.targets,
                    cache=options.cache_push,
                    exclude=options.exclude,
                    tofu_units=not options.skip_schema_check,
                )
        except ValidationError as exc:
            msg = f"invalid kubeapply config: {exc}"
            raise KubeApplyError(msg) from exc
        except ValueError as exc:
            # An unknown unit name, or `targets` with `exclude`.
            raise KubeApplyError(str(exc)) from exc

        if not options.skip_schema_check:
            # Before the push and the fence: it needs no cluster, so a unit
            # that would fail inside the cluster stops the apply before
            # anything is touched. Something in the cluster runs each unit an
            # object names in `ekn.dev/tofu-units`, so this apply is the last
            # point where a broken config.tf.json can be refused.
            with timed_stage("kubeapply: check the shipped tofu units"):
                await schemagate.check_tofu_units(cfg.shipped_tofu_units)

        # Before the push, not only before the apply. The hook exists for a
        # path `ekn.cacheTo` cannot place, so it has to be able to repair
        # what the push depends on. Issue #5.
        await run_pre_apply(
            cfg,
            target=targets or None,
            cache_push=options.cache_push,
            cache_allow_failure=options.cache_allow_failure,
        )

        # Before the apply, and before the assertion that follows it. The push
        # puts paths on `ekn.cacheTo`; the assertion asks whether a *node* can
        # fetch them. A leg whose only substituter is the workload it is
        # needed to start passes the push and fails the assertion.
        if not options.cache_push:
            _log.info("--no-cache-push: not pushing to ekn.cacheTo")
        elif cfg.cache is not None:
            with timed_stage("kubeapply: cache-push (total, incl. network copy)"):
                await cachepush.push_cache_config(cfg.cache, allow_failure=options.cache_allow_failure)

        async with contextlib.AsyncExitStack() as stack:
            api = await kubeclient.api(kubeconfig=kubeconfig)
            # Above `ensure_age_identities`, which creates a Namespace and a
            # Secret, and above `hold_the_engine`, which scales workloads
            # down. Both write before a single manifest is applied, so a
            # fence below them is a fence after the damage.
            with timed_stage("kubeapply: check the cluster"):
                cluster = await clusterfence.require(
                    api, cfg.cluster_uid, environment=cfg.environment, override=options.unidentified_cluster
                )
            # Below the fence, which picks the cache, and above the first write.
            if not options.skip_schema_check:
                with timed_stage("kubeapply: check the schemas against the cluster"):
                    await schemagate.check_schemas_live(api, cluster or "unidentified", cfg.objects)
            if cfg.sops_age_identities:
                await ensure_age_identities(cfg.sops_age_identities, api=api)
            held = await hold_the_engine(cfg, api=api, stack=stack) if options.pause_engine else set()
            await apply_groups(
                cfg,
                api=api,
                prune=options.prune,
                cluster=cluster,
                held_by_engine_pause=held,
                converge=options.converge,
                assume_unchanged=options.assume_unchanged,
                ready_seconds=options.ready_seconds,
            )


@dataclass(frozen=True, kw_only=True)
class ManifestOptions:
    """What `ekn _applyManifest` takes as flags. `ekn _applyManifest --help` says what each one does."""

    environment: str
    unit: str | None = None
    hand_applied: tuple[str, ...] = ()
    resource_priority: Mapping[str, int] = field(default_factory=dict)
    novalidate_keys: frozenset[tuple[str, str, str]] = frozenset()
    assume_unchanged: bool = False
    ready_seconds: float | None = None
    """None ignores `ekn.probe`, except with `converge`, where it is the default."""
    converge: bool = False


async def read_resource_priority(path: str | PathLike[str]) -> dict[str, int]:
    """An `ekn.resourcePriority` JSON file: `{kind: priority}`."""
    loaded = json.loads(await anyio.Path(path).read_text())
    if not isinstance(loaded, dict):
        raise KubeApplyError("resource priority file must hold a JSON object")
    return cast("dict[str, int]", loaded)


async def read_novalidate_keys(path: str | PathLike[str]) -> frozenset[tuple[str, str, str]]:
    """A `kubernetes.novalidateKeys` JSON file: a list of `{kind, namespace, name}`."""
    loaded = json.loads(await anyio.Path(path).read_text())
    if not isinstance(loaded, list):
        raise KubeApplyError("novalidate keys file must hold a JSON list")
    return frozenset((k["kind"], k["namespace"], k["name"]) for k in cast("list[dict[str, str]]", loaded))


async def apply_manifest_file(manifest_file: str, options: ManifestOptions) -> None:
    """Apply an evaluated manifest JSON file to the ambient kubeconfig's cluster, and prune.

    No Nix: the caller already holds the file. `easykubenix`'s
    `validation.script` uses it to put the manifests on a throwaway API server.

    Raises `KubeApplyError` when `converge` leaves objects behind, and
    `kr8s.ServerError` for an apply the API server refused.
    """
    objects = await prepare_validation_objects(manifest_file, set(options.novalidate_keys))
    api = await kubeclient.api()
    cache = (
        await open_apply_cache(
            api,
            environment=options.environment,
            kinds={(str(spec.get("kind")), str(spec.get("apiVersion", "v1"))) for spec in objects},
            assume_unchanged=True,
            # From the file, not from `objects`: these are the objects
            # this cache must never hold a digest of, and the `sops:`
            # block that says so is gone by the time `objects` exists.
            never_record=uncacheable_objects(await load_manifest_objects(manifest_file)),
        )
        if options.assume_unchanged
        else None
    )
    try:
        if options.converge:
            await _converge_manifest(objects, api=api, options=options, cache=cache)
        else:
            await apply_and_prune(
                objects,
                api=api,
                environment=options.environment,
                unit=options.unit,
                hand_applied=list(options.hand_applied),
                resource_priority=dict(options.resource_priority),
                cache=cache,
                ready_seconds=options.ready_seconds,
            )
    finally:
        if cache is not None:
            cache.save()
            report_cache(cache, assume_unchanged=options.assume_unchanged)


async def _converge_manifest(
    objects: list[dict[str, Any]],
    *,
    api: kr8s.asyncio.Api,
    options: ManifestOptions,
    cache: fastcache.ApplyCache | None,
) -> None:
    report, desired = await converge_direct(
        objects,
        api=api,
        environment=options.environment,
        resource_priority=dict(options.resource_priority),
        ready_seconds=DEFAULT_READY_SECONDS if options.ready_seconds is None else options.ready_seconds,
        cache=cache,
    )
    report_failures(report)
    if not report.ok:
        raise KubeApplyError(
            f"{len(report.failures)} object(s) did not converge."
            " Nothing was pruned: a failed apply and a removed object look the same to a prune."
        )
    await prune_generation(
        api,
        desired=desired,
        environment=options.environment,
        unit=options.unit,
        hand_applied=list(options.hand_applied),
    )
