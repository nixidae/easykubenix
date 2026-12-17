"""`kubeapply.apply_manifest_file`: what `ekn _applyManifest` does, as a function."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from kappy.readiness import DEFAULT_READY_SECONDS

from ekn import kubeapply, kubeclient

if TYPE_CHECKING:
    from pathlib import Path

OBJECTS: list[dict[str, object]] = [
    {"kind": "ConfigMap", "apiVersion": "v1", "metadata": {"name": "a", "namespace": "default"}}
]


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, object]]]:
    """Every engine call the apply makes, with no cluster behind it."""
    seen: list[tuple[str, dict[str, object]]] = []

    async def prepare(path: str, novalidate: set[tuple[str, str, str]]) -> list[dict[str, object]]:
        seen.append(("prepare", {"path": path, "novalidate": novalidate}))
        return list(OBJECTS)

    async def api(**_kwargs: object) -> object:
        return object()

    async def apply_and_prune(_objects: list[object], **kwargs: object) -> None:
        seen.append(("apply_and_prune", kwargs))

    async def prune_generation(_api: object, **kwargs: object) -> None:
        seen.append(("prune_generation", kwargs))

    monkeypatch.setattr(kubeapply, "prepare_validation_objects", prepare)
    monkeypatch.setattr(kubeclient, "api", api)
    monkeypatch.setattr(kubeapply, "apply_and_prune", apply_and_prune)
    monkeypatch.setattr(kubeapply, "prune_generation", prune_generation)
    monkeypatch.setattr(kubeapply, "report_failures", lambda _report: None)
    return seen


async def test_it_applies_and_prunes_in_one_pass(calls: list[tuple[str, dict[str, object]]]) -> None:
    options = kubeapply.ManifestOptions(
        environment="env",
        hand_applied=("bootstrap",),
        resource_priority={"Namespace": 1},
        novalidate_keys=frozenset({("APIService", "", "x")}),
    )

    await kubeapply.apply_manifest_file("/m.json", options)

    [(prepare, prepared), (apply, applied)] = calls
    assert (prepare, prepared) == ("prepare", {"path": "/m.json", "novalidate": {("APIService", "", "x")}})
    assert apply == "apply_and_prune"
    assert applied["environment"] == "env"
    assert applied["hand_applied"] == ["bootstrap"]
    assert applied["resource_priority"] == {"Namespace": 1}
    assert applied["cache"] is None
    assert applied["ready_seconds"] is None


@pytest.mark.parametrize("ok", [True, False])
async def test_converge_prunes_only_when_everything_converged(
    calls: list[tuple[str, dict[str, object]]], monkeypatch: pytest.MonkeyPatch, *, ok: bool
) -> None:
    report = SimpleNamespace(ok=ok, failures=[] if ok else [object()])

    async def converge(_objects: object, **kwargs: object) -> tuple[object, object]:
        calls.append(("converge_direct", kwargs))
        return report, ["desired"]

    monkeypatch.setattr(kubeapply, "converge_direct", converge)
    options = kubeapply.ManifestOptions(environment="env", converge=True)

    if ok:
        await kubeapply.apply_manifest_file("/m.json", options)
    else:
        with pytest.raises(kubeapply.KubeApplyError, match="1 object"):
            await kubeapply.apply_manifest_file("/m.json", options)

    names = [name for name, _ in calls]
    assert names == (["prepare", "converge_direct", "prune_generation"] if ok else ["prepare", "converge_direct"])
    assert calls[1][1]["ready_seconds"] == DEFAULT_READY_SECONDS


async def test_the_side_files_are_read_and_checked(tmp_path: Path) -> None:
    priority = tmp_path / "priority.json"
    priority.write_text(json.dumps({"Namespace": 1}))
    keys = tmp_path / "keys.json"
    keys.write_text(json.dumps([{"kind": "APIService", "namespace": "", "name": "x"}]))

    assert await kubeapply.read_resource_priority(priority) == {"Namespace": 1}
    assert await kubeapply.read_novalidate_keys(keys) == {("APIService", "", "x")}

    with pytest.raises(kubeapply.KubeApplyError, match="JSON object"):
        await kubeapply.read_resource_priority(keys)
    with pytest.raises(kubeapply.KubeApplyError, match="JSON list"):
        await kubeapply.read_novalidate_keys(priority)
