"""`ekn.check.schemas`: where the built-in kinds' schemas come from."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ekn import check
from ekn.eval import Instance, SchemaCheckConfig

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import pytest

    from ekn.schemacheck import Catalog

OBJECTS: list[dict[str, Any]] = [{"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "a"}}]


def _patch(monkeypatch: pytest.MonkeyPatch, *, environment: str | None) -> list[str]:
    """Stand in for the evaluation and the check; return the sources loaded, in order."""
    loaded: list[str] = []
    cfg = SchemaCheckConfig(
        manifest_json_file="manifest.json",
        kubernetes_version="1.34.0",
        openapi_spec="spec",
        cluster_uid="declared",
        environment=environment,
    )

    async def evaluate(*_args: object, **_kwargs: object) -> SchemaCheckConfig:
        return cfg

    async def objects(_path: str) -> list[dict[str, Any]]:
        return OBJECTS

    async def run_check(
        actual: list[dict[str, Any]], load: Callable[[Catalog], Awaitable[None]], **_kwargs: object
    ) -> None:
        assert actual == OBJECTS
        await load(object())  # type: ignore[arg-type]  # the loaders below never touch the catalog

    async def spec(_catalog: object, spec_dir: str) -> None:
        loaded.append(f"spec:{spec_dir}")

    async def yannh(_catalog: object, _kinds: object, version: str, _cluster: str) -> int:
        loaded.append(f"yannh:{version}")
        return 1

    monkeypatch.setattr(check, "evaluate_schemacheck_config", evaluate)
    monkeypatch.setattr(check, "load_manifest_objects", objects)
    monkeypatch.setattr("ekn.schemagate.check_schemas", run_check)
    monkeypatch.setattr("ekn.schemagate.load_spec", spec)
    monkeypatch.setattr(check, "load_yannh", yannh)
    return loaded


async def test_offline_reads_the_pinned_spec_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = _patch(monkeypatch, environment=None)

    async def never(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("an offline check opened an API")

    monkeypatch.setattr("ekn.kubeclient.api", never)
    await check.schemas(Instance(file="."), offline=True)
    assert loaded == ["spec:spec"]


async def test_an_unreachable_cluster_falls_back_to_yannh_then_the_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = _patch(monkeypatch, environment="test")

    async def unreachable(*_args: object, **_kwargs: object) -> object:
        raise OSError("connection refused")

    monkeypatch.setattr("ekn.kubeclient.api", unreachable)
    await check.schemas(Instance(file="."))
    assert loaded == ["yannh:1.34.0", "spec:spec"]
