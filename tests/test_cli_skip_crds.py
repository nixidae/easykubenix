from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from libpynix import build_parser

from ekn import cli, cluster, release, render, schemagate
from ekn.eval import KubeApplyConfigResult

if TYPE_CHECKING:
    from huggorm.jsonprimop import JsonValue


@pytest.mark.parametrize("operation", ["render", "diff", "clusterdiff"])
def test_inspection_commands_accept_skip_crds(operation: str) -> None:
    parsed = build_parser(cli.Ekn).parse_args([operation, "--skip-crds"])
    assert parsed.skip_crds is True


@pytest.mark.parametrize("operation", ["commit", "deploy", "kubeapply"])
def test_delivery_commands_reject_skip_crds(operation: str) -> None:
    with pytest.raises(SystemExit):
        build_parser(cli.Ekn).parse_args([operation, "--skip-crds"])


@pytest.mark.parametrize("skip_crds", [False, True])
@pytest.mark.parametrize("validate", [False, True])
async def test_render_validates_crds_before_filtering_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], skip_crds: bool, validate: bool
) -> None:
    objects: list[JsonValue] = [
        {
            "apiVersion": "apiextensions.k8s.io/v1",
            "kind": "CustomResourceDefinition",
            "metadata": {"name": "probes.example.org"},
        },
        {"apiVersion": "example.org/v1", "kind": "Probe", "metadata": {"name": "probe"}},
    ]
    checked: list[object] = []

    async def evaluate(*_args: object, **kwargs: object) -> tuple[list[JsonValue], str | None]:
        assert kwargs["with_spec"] is validate
        return objects, "spec" if validate else None

    async def check(manifests: object, *_args: object, **_kwargs: object) -> None:
        checked.append(manifests)

    monkeypatch.setattr(render, "evaluate_generated_with_spec", evaluate)
    monkeypatch.setattr(schemagate, "check_schemas", check)
    command = object.__new__(cli.Render)
    command.file = None
    command.flake = None
    command.attr = None
    command.validate = validate
    command.package_placeholders = False
    command.skip_crds = skip_crds
    command.target = []
    await command.run()
    output = capsys.readouterr().out
    assert "kind: Probe" in output
    assert ("kind: CustomResourceDefinition" in output) is (not skip_crds)
    assert checked == ([objects] if validate else [])


async def test_diff_passes_skip_flag_to_render_and_comparison(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    flags: list[object] = []

    async def resolve(*_args: object, **kwargs: object) -> release.GitOpsFiles:
        flags.append(kwargs["skip_crds"])
        return release.GitOpsFiles("deploy", None, [], [])

    def diff(*_args: object, **kwargs: object) -> str:
        flags.append(kwargs["skip_crds"])
        return "visible workload diff\n"

    async def status(*_args: object) -> None:
        pass

    monkeypatch.setattr(release, "resolve", resolve)
    monkeypatch.setattr(release, "diff_manifests", diff)
    monkeypatch.setattr(cli, "try_jj_status", status)
    command = object.__new__(cli.Diff)
    command.file = None
    command.flake = None
    command.attr = None
    command.skip_crds = True
    command.package_placeholders = False
    await command.run()
    assert flags == [True, True]
    assert capsys.readouterr().out == "visible workload diff\n"


@pytest.mark.parametrize("skip_crds", [False, True])
async def test_clusterdiff_filters_before_decryption_and_keeps_cluster_fence(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], skip_crds: bool
) -> None:
    objects = [
        {
            "apiVersion": "apiextensions.k8s.io/v1",
            "kind": "CustomResourceDefinition",
            "metadata": {"name": "probes.example.org"},
        },
        {"apiVersion": "example.org/v1", "kind": "Probe", "metadata": {"name": "probe"}},
    ]
    cfg = KubeApplyConfigResult.model_validate(
        {
            "groups": [{"unit": None, "field_manager": "argocd-controller", "objects": objects}],
            "environment": "test",
            "resource_priority": {},
            "sops_age_identities": [],
        }
    )
    selected: list[dict[str, Any]] = objects[1:] if skip_crds else objects
    decrypted: list[object] = []
    calls: list[str] = []
    api = object()

    async def evaluate(*_args: object, **_kwargs: object) -> KubeApplyConfigResult:
        return cfg

    async def decrypt(manifest: object) -> object:
        decrypted.append(manifest)
        return manifest

    async def connect() -> object:
        return api

    async def fence(actual_api: object, declared: object, *, environment: str, override: bool) -> None:
        assert actual_api is api
        assert (declared, environment, override) == (cfg.cluster_uid, cfg.environment, False)
        calls.append("fence")

    async def diff(manifests: object, **kwargs: object) -> str:
        label = {"ekn.dev/environment": "test"}
        assert manifests == [{**obj, "metadata": {**obj["metadata"], "labels": label}} for obj in selected]
        assert kwargs == {
            "api": api,
            "field_manager": "argocd-controller",
            "skip_crds": skip_crds,
            "encrypted": frozenset(),
        }
        calls.append("diff")
        return "visible custom resource diff\n"

    monkeypatch.setattr(cluster, "evaluate_kubeapply_config", evaluate)
    monkeypatch.setattr(cluster, "maybe_decrypt", decrypt)
    monkeypatch.setattr("ekn.kubeclient.api", connect)
    monkeypatch.setattr("ekn.clusterfence.require", fence)
    monkeypatch.setattr(cluster, "cluster_diff", diff)
    await cli.ClusterDiff(file=".", skip_crds=skip_crds).run()
    assert decrypted == selected
    assert calls == ["fence", "diff"]
    assert capsys.readouterr().out == "visible custom resource diff\n"


async def test_diff_flags_sops_objects_for_value_hiding(monkeypatch: pytest.MonkeyPatch) -> None:
    """`cluster.diff` reads the `sops:` marker before decryption and passes the
    decrypted object's label to `cluster_diff`, so its values are hidden.
    nixidae/security#68.
    """
    objects = [
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "app", "namespace": "ns"}, "sops": {"mac": "x"}},
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "plain", "namespace": "ns"}},
    ]
    cfg = KubeApplyConfigResult.model_validate(
        {
            "groups": [{"unit": None, "field_manager": "ekn", "objects": objects}],
            "environment": "test",
            "resource_priority": {},
            "sops_age_identities": [],
        }
    )
    api = object()
    seen: dict[str, object] = {}

    async def evaluate(*_args: object, **_kwargs: object) -> KubeApplyConfigResult:
        return cfg

    async def decrypt(manifest: dict[str, object]) -> dict[str, object]:
        # SOPS strips its own marker; the decrypted object has no `sops:` key.
        return {key: value for key, value in manifest.items() if key != "sops"}

    async def connect() -> object:
        return api

    async def fence(*_args: object, **_kwargs: object) -> None:
        pass

    async def diff(_manifests: object, **kwargs: object) -> str:
        seen["encrypted"] = kwargs["encrypted"]
        return ""

    monkeypatch.setattr(cluster, "evaluate_kubeapply_config", evaluate)
    monkeypatch.setattr(cluster, "maybe_decrypt", decrypt)
    monkeypatch.setattr("ekn.kubeclient.api", connect)
    monkeypatch.setattr("ekn.clusterfence.require", fence)
    monkeypatch.setattr(cluster, "cluster_diff", diff)
    await cli.ClusterDiff(file=".", skip_crds=False).run()
    assert seen["encrypted"] == frozenset({"ns/ConfigMap/app"})
