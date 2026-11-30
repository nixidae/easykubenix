"""The schema checks before an apply: Kubernetes objects and OpenTofu units."""

from __future__ import annotations

import json
import sys
import time
from typing import TYPE_CHECKING, Any, TextIO

import structlog
from anyio import Path

from ekn.errors import EknError
from ekn.schemacheck import Catalog, add_rendered_crds, check
from ekn.schemapolicy import check_policies
from ekn.schemasource import load_installed, load_server as _load_server_spec, load_spec_dir
from ekn.tofuschema import check as tofu_schema_check

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import kr8s.asyncio

    from ekn.eval import TofuUnit
    from ekn.schemacheck import Report
    from ekn.schemapolicy import PolicyResult

_log = structlog.get_logger()


class SchemaCheckError(EknError):
    """An object or a tf unit breaks its schema."""


def _report_schemas(
    report: Report,
    policies: PolicyResult,
    catalog: Catalog,
    *,
    seconds: dict[str, float],
    stream: TextIO = sys.stdout,
) -> None:
    """Print *report* and *policies*, violations to *stream*, then exit 1 if
    either holds one."""
    for gvk, origin in sorted(catalog.overridden.items()):
        _log.debug("a rendered CRD replaces the schema", kind=str(gvk), replaced=origin.value)
    if catalog.overridden:
        _log.info("rendered CRDs replace other sources' schemas", kinds=len(catalog.overridden))
    for ref in sorted(set(report.unknown)):
        _log.warning("no schema for this kind; not checked", object=str(ref))
    stream.writelines(f"{violation}\n" for violation in report.violations)
    stream.writelines(f"{violation}\n" for violation in policies.violations)
    for violation in policies.warnings:
        _log.warning("admission policy warns", violation=str(violation))
    checked = {origin.value: count for origin, count in report.checked.items()}
    if report.cel.evaluated or report.cel.skipped:
        _log.info("CEL rules", evaluated=report.cel.evaluated, skipped=dict(report.cel.skipped.most_common()))
    if policies.admitted or policies.skipped or policies.undecided:
        _log.info(
            "admission policies",
            objects=policies.admitted,
            evaluated=policies.evaluated,
            skipped=dict(policies.skipped.most_common()),
            undecided=dict(policies.undecided.most_common()),
        )
    violations = len(report.violations) + len(policies.violations)
    if violations:
        _log.error("schema check failed", violations=violations, checked=checked, seconds=seconds)
        msg = f"schema check failed: {violations} violation(s)"
        raise SchemaCheckError(msg, logged=True)
    _log.info("schema check passed", checked=checked, unchecked=len(report.unknown), seconds=seconds)


async def check_schemas(
    objects: list[dict[str, Any]],
    load: Callable[[Catalog], Awaitable[None]],
    *,
    stream: TextIO = sys.stdout,
) -> None:
    """Check *objects* against the rendered CRDs plus what *load* adds, and report.

    Timed always, not behind EKN_TIMING: it runs before every apply, so its
    cost is a number an operator should see. `load` is reading and converting
    schemas; `check` includes compiling each kind's validator on first use.
    """
    started = time.monotonic()
    catalog = Catalog()
    add_rendered_crds(catalog, objects)
    await load(catalog)
    loaded = time.monotonic()
    report = check(objects, catalog)
    checked = time.monotonic()
    policies = check_policies(objects, catalog)
    seconds = {
        "load": round(loaded - started, 3),
        "check": round(checked - loaded, 3),
        "policies": round(time.monotonic() - checked, 3),
    }
    _report_schemas(report, policies, catalog, seconds=seconds, stream=stream)


async def load_spec(catalog: Catalog, spec_dir: str) -> None:
    files = await load_spec_dir(catalog, spec_dir)
    _log.info("read the pinned OpenAPI spec", group_versions=files)


async def check_schemas_live(api: kr8s.asyncio.Api, cluster: str, objects: list[dict[str, Any]]) -> None:
    """Check *objects* against the cluster's own OpenAPI v3 and the rendered CRDs."""

    async def load(catalog: Catalog) -> None:
        await load_server(catalog, api, cluster)

    await check_schemas(objects, load)


async def load_server(catalog: Catalog, api: kr8s.asyncio.Api, cluster: str) -> None:
    files = await _load_server_spec(catalog, api, cluster)
    _log.info("read the cluster's OpenAPI v3", group_versions=files, cluster=cluster)
    installed = await load_installed(catalog, api)
    _log.info("read the cluster's admission policies and namespaces", objects=installed)


async def check_tofu_schema(name: str, config_file: str, schema_file: str, *, stream: TextIO = sys.stdout) -> bool:
    """Check one `config.tf.json` against its unit's JSON Schema, and report."""
    started = time.monotonic()
    config = json.loads(await Path(config_file).read_text())
    schema = json.loads(await Path(schema_file).read_text())
    violations = tofu_schema_check(config, schema)
    seconds = round(time.monotonic() - started, 3)
    stream.writelines(f"{name}: {violation}\n" for violation in violations)
    if violations:
        _log.error("tofu schema check failed", unit=name, violations=len(violations), seconds=seconds)
        return False
    _log.info("tofu schema check passed", unit=name, seconds=seconds)
    return True


async def check_tofu_units(units: list[TofuUnit]) -> None:
    results = [
        await check_tofu_schema(unit.name, f"{unit.config_file}/config.tf.json", unit.json_schema) for unit in units
    ]
    if not all(results):
        msg = "tofu schema check failed"
        raise SchemaCheckError(msg, logged=True)
