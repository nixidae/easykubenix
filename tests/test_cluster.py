"""`ekn.cluster`: the cluster-facing commands as library calls."""

from __future__ import annotations

import pytest

from ekn import cluster
from ekn.clusterfence import ClusterFenceError
from ekn.eval import Instance, KubeApplyConfigResult

SEEDED: dict[str, object] = {
    "apiVersion": "v1",
    "kind": "Secret",
    "metadata": {
        "name": "repo-creds",
        "namespace": "argocd",
        "annotations": {"ekn.dev/env-0": "ARGOCD_REPO_PASSWORD"},
    },
    "stringData": {"password": "$ekn:env:ARGOCD_REPO_PASSWORD"},
}


def _config(objects: list[dict[str, object]], cluster_uid: str | None = "declared-uid") -> KubeApplyConfigResult:
    return KubeApplyConfigResult.model_validate(
        {
            "groups": [{"unit": None, "field_manager": "ekn", "objects": objects}],
            "environment": "test",
            "resource_priority": {},
            "sops_age_identities": [],
            "clusterUid": cluster_uid,
        }
    )


def _evaluating(monkeypatch: pytest.MonkeyPatch, cfg: KubeApplyConfigResult) -> None:
    async def evaluate(*_args: object, **_kwargs: object) -> KubeApplyConfigResult:
        return cfg

    monkeypatch.setattr(cluster, "evaluate_kubeapply_config", evaluate)


async def test_expected_seeds_without_a_cluster_answers_what_is_expected(monkeypatch: pytest.MonkeyPatch) -> None:
    _evaluating(monkeypatch, _config([SEEDED]))

    async def unreachable(*_args: object, **_kwargs: object) -> object:
        raise OSError("connection refused")

    monkeypatch.setattr("ekn.kubeclient.api", unreachable)
    rows = await cluster.expected_seeds(Instance(file="."))
    assert [(row.variable, row.in_cluster) for row in rows] == [("ARGOCD_REPO_PASSWORD", None)]


async def test_expected_seeds_refuses_a_reachable_wrong_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    _evaluating(monkeypatch, _config([SEEDED]))

    async def reachable(*_args: object, **_kwargs: object) -> object:
        return object()

    async def other_cluster(*_args: object, **_kwargs: object) -> str:
        return "another-uid"

    monkeypatch.setattr("ekn.kubeclient.api", reachable)
    monkeypatch.setattr("ekn.clusterfence.read_cluster_id", other_cluster)
    with pytest.raises(ClusterFenceError):
        await cluster.expected_seeds(Instance(file="."))


async def test_expected_seeds_with_nothing_seeded_opens_no_api(monkeypatch: pytest.MonkeyPatch) -> None:
    _evaluating(monkeypatch, _config([{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "a"}}]))

    async def never(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("opened an API for a configuration that expects no credential")

    monkeypatch.setattr("ekn.kubeclient.api", never)
    assert await cluster.expected_seeds(Instance(file=".")) == []
