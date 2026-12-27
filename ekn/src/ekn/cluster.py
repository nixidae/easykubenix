"""Read or repair a live cluster against an instance: the library half of `ekn clusterdiff`, `secrets` and `reclaim`.

Each function evaluates the instance, opens the API, and checks `ekn.clusterUid`
with `clusterfence.require` before it reads or writes anything.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import structlog
from kappy.apply import with_environment_label

from ekn import clusterfence, kubeapply, kubeclient, seeds
from ekn.clusterdiff import _object_label, cluster_diff, prune_text
from ekn.engine import ENVIRONMENT_LABEL, FIELD_MANAGER
from ekn.errors import EknError
from ekn.eval import evaluate_kubeapply_config
from ekn.reclaim import reclaim as reclaim_objects
from ekn.sops import maybe_decrypt

if TYPE_CHECKING:
    from collections.abc import Sequence

    from kappy.apply import Manifest, Prunable
    from kr8s.asyncio import Api

    from ekn.eval import Instance, KubeApplyConfigResult

_log = structlog.get_logger()

_CRD_KIND: Final = "CustomResourceDefinition"


class ReclaimError(EknError):
    """A reclaim that names more than one unit, or moves ownership onto the manager it moves it from."""


async def connect(cfg: KubeApplyConfigResult, *, unidentified_cluster: bool = False) -> Api:
    """The API of the ambient kubeconfig, once `clusterfence.require` agrees it is *cfg*'s cluster."""
    api = await kubeclient.api()
    await clusterfence.require(api, cfg.cluster_uid, environment=cfg.environment, override=unidentified_cluster)
    return api


@dataclass(frozen=True, slots=True)
class Diff:
    """What an apply would do to the cluster."""

    changes: str
    """A unified diff of the objects it sends. Empty: it changes none."""
    prunes: tuple[Prunable, ...] = ()
    """The objects its prune deletes. Empty when the caller did not ask."""

    def text(self) -> str:
        """The diff, then one line for each object that the prune deletes."""
        return self.changes + prune_text(self.prunes)


async def diff(  # noqa: PLR0913 -- each argument is one flag of `ekn clusterdiff` or `kubeapply`
    instance: Instance,
    *,
    targets: Sequence[str] = (),
    exclude: Sequence[str] = (),
    prune: bool = False,
    skip_crds: bool = False,
    unidentified_cluster: bool = False,
) -> Diff:
    """What a server-side apply of *instance* would change on the cluster.

    *targets* and *exclude* select units as `kubeapply` does. Each group is
    asked about as the field manager that applies it. *prune* also answers
    what `kubeapply` with its own *prune* would delete; *skip_crds* leaves no
    CRD out of that, because deleting one deletes every object of its kind.

    Raises `kubeapply.KubeApplyError` for a *prune* that `kubeapply` refuses.
    """
    cfg = await evaluate_kubeapply_config(instance, targets, exclude=exclude)
    if prune:
        kubeapply.refuse_unknown_prune_scope(cfg)

    def compared(obj: Manifest) -> bool:
        return not (skip_crds and obj.get("kind") == _CRD_KIND)

    groups = [(group.field_manager, [obj for obj in group.objects if compared(obj)]) for group in cfg.groups]
    decrypted = [(manager, sources, [await maybe_decrypt(obj) for obj in sources]) for manager, sources in groups]
    # An object that carried a `sops:` block holds a decrypted credential in
    # some field. `cluster_diff` hides every value of such an object once it is
    # not a Secret, keyed on the label computed from the decrypted object.
    # nixidae/security#68.
    encrypted = frozenset(
        _object_label(plain)
        for _manager, sources, objects in decrypted
        for source, plain in zip(sources, objects, strict=True)
        if isinstance(source.get("sops"), dict)
    )
    api = await connect(cfg, unidentified_cluster=unidentified_cluster)
    changes = "".join(
        [
            await cluster_diff(
                # The apply stamps this label too.
                [with_environment_label(obj, ENVIRONMENT_LABEL, cfg.environment) for obj in objects],
                api=api,
                field_manager=manager,
                skip_crds=skip_crds,
                encrypted=encrypted,
            )
            for manager, _sources, objects in decrypted
        ]
    )
    if not prune:
        return Diff(changes)
    whole = [
        [*objects, *(obj for obj in group.objects if not compared(obj))]
        for group, (_manager, _sources, objects) in zip(cfg.groups, decrypted, strict=True)
    ]
    return Diff(changes, tuple(await kubeapply.would_prune(cfg, whole, api=api)))


async def expected_seeds(
    instance: Instance,
    *,
    targets: Sequence[str] = (),
    unidentified_cluster: bool = False,
) -> list[seeds.SeedRow]:
    """The bootstrap credentials *instance* expects, and whether each is in the cluster.

    No reachable cluster is not an error: this answers before a cluster exists,
    and `SeedRow.in_cluster` is then None. A reachable cluster that is the wrong
    one raises `clusterfence.ClusterFenceError`.
    """
    cfg = await evaluate_kubeapply_config(instance, targets)
    rows = seeds.describe(cfg.objects)
    if not rows:
        return []
    api: Api | None = None
    try:
        api = await kubeclient.api()
    except Exception:
        # Any failure to reach a cluster means the same thing here.
        _log.info("no cluster reachable; reporting what is expected only")
        _log.debug("cluster unreachable", exc_info=True)
    else:
        await clusterfence.require(api, cfg.cluster_uid, environment=cfg.environment, override=unidentified_cluster)
    return await seeds.inspect(rows, api=api)


@dataclass(frozen=True, slots=True)
class Reclaimed:
    """What `reclaim` did: *changed* of *objects* now name *manager* where they named the old one."""

    objects: int
    changed: int
    manager: str


async def reclaim(
    instance: Instance,
    *,
    target: str | None = None,
    old: Sequence[str] = (),
    dry_run: bool = False,
    unidentified_cluster: bool = False,
) -> Reclaimed:
    """Move server-side-apply ownership from the managers *old* names onto the one *instance* applies as.

    Empty *old* means `engine.FIELD_MANAGER`. See `ekn reclaim --help` for when this is needed.
    """
    cfg = await evaluate_kubeapply_config(instance, [target] if target else [])
    # The manager this apply would write as: the named target's, or the instance's.
    new = cfg.groups[-1].field_manager
    previous = list(old) or [FIELD_MANAGER]
    if new in set(previous):
        msg = f"refusing to reclaim {new!r} onto itself; --field-manager-from names the *old* manager"
        raise ReclaimError(msg)
    api = await connect(cfg, unidentified_cluster=unidentified_cluster)
    changed = await reclaim_objects(cfg.objects, api, old=previous, new=new, dry_run=dry_run)
    return Reclaimed(objects=len(cfg.objects), changed=changed, manager=new)


__all__ = ["Diff", "ReclaimError", "Reclaimed", "connect", "diff", "expected_seeds", "reclaim"]
