"""Read or repair a live cluster against an instance: the library half of `ekn clusterdiff`, `secrets` and `reclaim`.

Each function evaluates the instance, opens the API, and checks `ekn.clusterUid`
with `clusterfence.require` before it reads or writes anything.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog

from ekn import clusterfence, kubeclient, seeds
from ekn.clusterdiff import _object_label, cluster_diff
from ekn.engine import FIELD_MANAGER
from ekn.errors import EknError
from ekn.eval import evaluate_kubeapply_config
from ekn.reclaim import reclaim as reclaim_objects
from ekn.sops import maybe_decrypt

if TYPE_CHECKING:
    from collections.abc import Sequence

    from kr8s.asyncio import Api

    from ekn.eval import Instance, KubeApplyConfigResult

_log = structlog.get_logger()


class ReclaimError(EknError):
    """A reclaim that names more than one unit, or moves ownership onto the manager it moves it from."""


async def connect(cfg: KubeApplyConfigResult, *, unidentified_cluster: bool = False) -> Api:
    """The API of the ambient kubeconfig, once `clusterfence.require` agrees it is *cfg*'s cluster."""
    api = await kubeclient.api()
    await clusterfence.require(api, cfg.cluster_uid, environment=cfg.environment, override=unidentified_cluster)
    return api


async def diff(
    instance: Instance,
    *,
    targets: Sequence[str] = (),
    skip_crds: bool = False,
    unidentified_cluster: bool = False,
) -> str:
    """A unified diff of what a server-side apply of *instance* would change on the cluster. Empty: nothing."""
    cfg = await evaluate_kubeapply_config(instance, targets)
    selected = [obj for obj in cfg.objects if not (skip_crds and obj.get("kind") == "CustomResourceDefinition")]
    objects = [await maybe_decrypt(obj) for obj in selected]
    # An object that carried a `sops:` block holds a decrypted credential in
    # some field. `cluster_diff` hides every value of such an object once it is
    # not a Secret, keyed on the label computed from the decrypted object.
    # nixidae/security#68.
    encrypted = frozenset(
        _object_label(decrypted)
        for source, decrypted in zip(selected, objects, strict=True)
        if isinstance(source.get("sops"), dict)
    )
    api = await connect(cfg, unidentified_cluster=unidentified_cluster)
    return await cluster_diff(objects, api=api, skip_crds=skip_crds, encrypted=encrypted)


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


__all__ = ["ReclaimError", "Reclaimed", "connect", "diff", "expected_seeds", "reclaim"]
