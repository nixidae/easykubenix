"""Check an instance's objects against their schemas, with no API server: the library half of `ekn schema-check`."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx
import structlog

from ekn import clusterfence, kubeclient, schemagate
from ekn.eval import evaluate_schemacheck_config
from ekn.schemacheck import GroupVersionKind
from ekn.schemasource import load_yannh
from ekn.validation import load_manifest_objects

if TYPE_CHECKING:
    from ekn.eval import Instance, SchemaCheckConfig
    from ekn.schemacheck import Catalog

_log = structlog.get_logger()


async def schemas(instance: Instance, *, offline: bool = False, unidentified_cluster: bool = False) -> None:
    """Check every object *instance* renders, and raise `schemagate.SchemaCheckError` on a violation.

    Built-in kinds come from the cluster's own OpenAPI v3, and from
    yannh/kubernetes-json-schema when the cluster cannot be reached. With
    *offline*, from `validation.openapiSpec` alone: no cluster and no network.
    A CRD in the render replaces any other schema for its kinds.
    """
    cfg = await evaluate_schemacheck_config(instance, live=not offline)
    objects = await load_manifest_objects(cfg.manifest_json_file)

    async def load(catalog: Catalog) -> None:
        if offline:
            await schemagate.load_spec(catalog, cfg.openapi_spec)
        elif cfg.environment is not None:
            await _load_live(catalog, objects, cfg, cfg.environment, unidentified_cluster=unidentified_cluster)

    await schemagate.check_schemas(objects, load)


async def _load_live(
    catalog: Catalog,
    objects: list[dict[str, Any]],
    cfg: SchemaCheckConfig,
    environment: str,
    *,
    unidentified_cluster: bool,
) -> None:
    declared, kubernetes_version = cfg.cluster_uid, cfg.kubernetes_version
    try:
        api = await kubeclient.api()
        uid = await clusterfence.require(api, declared, environment=environment, override=unidentified_cluster)
        await schemagate.load_server(catalog, api, uid or declared or "unidentified")
    except (httpx.TransportError, OSError, ValueError) as exc:
        # A cluster that cannot be reached is the case yannh exists for.
        # One that answers with the wrong uid raised ClusterFenceError, which is none of these.
        _log.warning("cannot reach the cluster; using yannh/kubernetes-json-schema", error=str(exc))
        found = await load_yannh(
            catalog,
            {GroupVersionKind.of(obj) for obj in objects},
            kubernetes_version,
            declared or "unidentified",
        )
        _log.info("read yannh's schemas", kinds=found, kubernetes=kubernetes_version)
        # After yannh, which outranks it: the pinned spec fills only what
        # yannh lacks -- CustomResourceDefinition itself, and the ObjectMeta
        # a custom resource's metadata is checked against.
        await schemagate.load_spec(catalog, cfg.openapi_spec)


__all__ = ["schemas"]
