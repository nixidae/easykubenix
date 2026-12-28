"""`cluster.diff(prune=True)` lists what the apply's prune deletes, no more and no less."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from kappy.apply import PRUNE_OPT_OUT_ANNOTATION, ObjectKey
from kappy.testing import FakeApi

from ekn import cli, cluster, kubeapply
from ekn.engine import ENVIRONMENT_LABEL, UNIT_LABEL
from ekn.errors import EknError
from ekn.eval import Instance, KubeApplyConfigResult

if TYPE_CHECKING:
    from kappy.apply import Resource

CRD = "CustomResourceDefinition"


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


def _served(kind: str, version: str = "v1", *, namespaced: bool = True) -> Resource:
    return {
        "version": version,
        "kind": kind,
        "name": f"{kind.lower()}s",
        "singularName": kind.lower(),
        "namespaced": namespaced,
    }


SERVED = [
    _served("ConfigMap"),
    _served("PersistentVolumeClaim"),
    _served(CRD, "apiextensions.k8s.io/v1", namespaced=False),
]


def _object(name: str, unit: str, *, kind: str = "ConfigMap", api_version: str = "v1") -> dict[str, Any]:
    return {
        "apiVersion": api_version,
        "kind": kind,
        "metadata": {"name": name, "namespace": "ns", "labels": {UNIT_LABEL: unit}},
    }


def _crd(name: str) -> dict[str, Any]:
    return {"apiVersion": "apiextensions.k8s.io/v1", "kind": CRD, "metadata": {"name": name}}


def _group(unit: str | None, *objects: dict[str, Any], **fields: object) -> dict[str, Any]:
    return {"unit": unit, "field_manager": "ekn", "objects": list(objects), **fields}


def _config(*groups: dict[str, Any], **fields: object) -> KubeApplyConfigResult:
    return KubeApplyConfigResult.model_validate(
        {
            "groups": list(groups),
            "environment": "test",
            "resource_priority": {},
            "sops_age_identities": [],
            "handAppliedUnits": ["bootstrap"],
            "declaredUnits": ["bootstrap", "mailer", "shop", "web"],
            "apiMappings": {"ConfigMap": "v1", "PersistentVolumeClaim": "v1", CRD: "apiextensions.k8s.io/v1"},
            **fields,
        }
    )


def _cluster(live: dict[ObjectKey, dict[str, Any]]) -> FakeApi:
    """The objects of an earlier apply: each has its metadata over the environment label."""
    return FakeApi(
        resources=SERVED,
        listed=list(live),
        labels={ENVIRONMENT_LABEL: "test"},
        extra_metadata={key.name: metadata for key, metadata in live.items()},
    )


def _in_unit(unit: str, **metadata: object) -> dict[str, Any]:
    return {"labels": {UNIT_LABEL: unit}, **metadata}


#: One object for each rule of the prune, in a cluster with four units.
LIVE = {
    ObjectKey("ns", "ConfigMap", "kept"): _in_unit("web"),
    ObjectKey("ns", "ConfigMap", "gone"): _in_unit("web"),
    ObjectKey("ns", "PersistentVolumeClaim", "database"): _in_unit("web"),
    ObjectKey("ns", "PersistentVolumeClaim", "bucket"): _in_unit("web", annotations={PRUNE_OPT_OUT_ANNOTATION: "true"}),
    ObjectKey("ns", "ConfigMap", "owned"): _in_unit("web", ownerReferences=[{"kind": "Owner", "name": "o"}]),
    ObjectKey("ns", "ConfigMap", "copied"): _in_unit("web", managedFields=[{"manager": "kube-controller-manager"}]),
    ObjectKey("ns", "ConfigMap", "elsewhere"): {"labels": {ENVIRONMENT_LABEL: "other"}},
    ObjectKey("ns", "ConfigMap", "cni"): _in_unit("bootstrap"),
    ObjectKey("ns", "ConfigMap", "mail"): _in_unit("mailer"),
    ObjectKey("ns", "ConfigMap", "moved"): _in_unit("web"),
    ObjectKey("ns", "ConfigMap", "stock"): _in_unit("shop"),
    ObjectKey("none", CRD, "kept.example.org"): _in_unit("web"),
    ObjectKey("none", CRD, "gone.example.org"): _in_unit("web"),
}

KEPT = _object("kept", "web")
KEPT_CRD = _crd("kept.example.org")
GONE = ObjectKey("ns", "ConfigMap", "gone")
DATABASE = ObjectKey("ns", "PersistentVolumeClaim", "database")
GONE_CRD = ObjectKey("none", CRD, "gone.example.org")
MOVED = ObjectKey("ns", "ConfigMap", "moved")


async def _diff(
    monkeypatch: pytest.MonkeyPatch, cfg: KubeApplyConfigResult, api: FakeApi, **options: Any
) -> cluster.Diff:
    async def evaluate(*_args: object, **_kwargs: object) -> KubeApplyConfigResult:
        return cfg

    async def connect(*_args: object, **_kwargs: object) -> FakeApi:
        return api

    async def no_changes(*_args: object, **_kwargs: object) -> str:
        return ""

    monkeypatch.setattr(cluster, "evaluate_kubeapply_config", evaluate)
    monkeypatch.setattr(cluster, "connect", connect)
    monkeypatch.setattr(cluster, "cluster_diff", no_changes)
    return await cluster.diff(Instance(file="."), **options)


async def _applied(
    monkeypatch: pytest.MonkeyPatch, cfg: KubeApplyConfigResult, api: FakeApi, *, converge: bool
) -> list[ObjectKey]:
    """What a real `apply_groups(prune=True)` deletes."""

    async def no_cache(*_args: object, **_kwargs: object) -> None:
        return None

    async def established(*_args: object, **_kwargs: object) -> None:
        pass

    monkeypatch.setattr(kubeapply, "open_apply_cache", no_cache)
    monkeypatch.setattr("kappy.apply._wait_established", established)
    await kubeapply.apply_groups(
        cfg, api=api.as_api(), prune=True, converge=kubeapply.ConvergeOptions(enabled=converge)
    )
    return api.deleted


@pytest.mark.parametrize("converge", [False, True])
@pytest.mark.parametrize(
    ("cfg", "expected"),
    [
        pytest.param(
            _config(
                _group(None, KEPT, _object("moved", "shop"), _object("stock", "shop"), KEPT_CRD),
                excluded_units=["mailer"],
            ),
            {GONE, DATABASE, GONE_CRD},
            id="whole instance less an excluded unit",
        ),
        pytest.param(
            _config(_group("web", KEPT, _object("moved", "web"))),
            {GONE, DATABASE, GONE_CRD, ObjectKey("none", CRD, "kept.example.org")},
            id="one unit",
        ),
        pytest.param(
            _config(_group("shop", prunable=False), _group("web", KEPT, _object("moved", "web"))),
            {GONE, DATABASE, GONE_CRD, ObjectKey("none", CRD, "kept.example.org")},
            id="a dependency is not pruned",
        ),
        pytest.param(
            _config(_group("shop", _object("stock", "shop"), _object("moved", "shop")), _group("web", KEPT)),
            {GONE, DATABASE, GONE_CRD, ObjectKey("none", CRD, "kept.example.org")},
            id="an object that moved to an earlier unit",
        ),
        pytest.param(
            _config(_group("web", KEPT), _group("shop", _object("stock", "shop"), _object("moved", "shop"))),
            {GONE, DATABASE, GONE_CRD, ObjectKey("none", CRD, "kept.example.org"), MOVED},
            id="an object that moved to a later unit",
        ),
    ],
)
async def test_the_diff_lists_what_the_apply_prunes(
    monkeypatch: pytest.MonkeyPatch, cfg: KubeApplyConfigResult, expected: set[ObjectKey], *, converge: bool
) -> None:
    api = _cluster(LIVE)

    found = await _diff(monkeypatch, cfg, api, prune=True)

    assert (api.deleted, api.patched) == ([], [])
    keys = [item.key for item in found.prunes]
    assert set(keys) == expected
    assert await _applied(monkeypatch, cfg, api, converge=converge) == keys


async def test_the_diff_lists_a_stale_object_of_another_group_than_an_applied_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The unit `web` applies `example.com`'s Gadget of that name. The one of `example.org` is stale in `shop`."""
    api = FakeApi(
        resources=[_served("Gadget", "example.com/v1"), _served("Gadget", "example.org/v1")],
        listed=[ObjectKey("ns", "Gadget", "one")],
        labels={ENVIRONMENT_LABEL: "test", UNIT_LABEL: "shop"},
        api_versions={"one": "example.org/v1"},
    )
    cfg = _config(
        _group("web", _object("one", "web", kind="Gadget", api_version="example.com/v1")),
        _group("shop"),
        apiMappings={"Gadget": "example.com/v1"},
    )

    found = await _diff(monkeypatch, cfg, api, prune=True)

    assert [(item.cls.version, item.key.name) for item in found.prunes] == [("example.org/v1", "one")]


async def test_an_object_that_opts_out_of_prune_is_not_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    bucket, stale = ObjectKey("ns", "PersistentVolumeClaim", "bucket"), DATABASE
    api = _cluster({key: LIVE[key] for key in (bucket, stale)})

    found = await _diff(monkeypatch, _config(_group(None)), api, prune=True)

    assert [item.key for item in found.prunes] == [stale]


async def test_an_excluded_unit_is_not_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    mail = ObjectKey("ns", "ConfigMap", "mail")
    api = _cluster({key: LIVE[key] for key in (mail, GONE)})

    spared = await _diff(monkeypatch, _config(_group(None, KEPT), excluded_units=["mailer"]), api, prune=True)
    dropped = await _diff(monkeypatch, _config(_group(None, KEPT)), api, prune=True)

    assert [item.key for item in spared.prunes] == [GONE]
    assert {item.key for item in dropped.prunes} == {GONE, mail}


async def test_skipped_crds_do_not_read_as_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The CRDs leave the comparison, not the configuration. A CRD that is gone is still named."""
    found = await _diff(monkeypatch, _config(_group(None, KEPT, KEPT_CRD)), _cluster(LIVE), prune=True, skip_crds=True)

    assert [item.key for item in found.prunes if item.key.kind == CRD] == [GONE_CRD]


async def test_a_kind_the_cluster_does_not_serve_yet_stops_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    new = _object("new", "web", kind="Widget", api_version="example.org/v1")

    found = await _diff(monkeypatch, _config(_group(None, KEPT, new)), _cluster({GONE: LIVE[GONE]}), prune=True)

    assert [item.key for item in found.prunes] == [GONE]


async def test_an_unknown_exclusion_set_is_refused_as_the_apply_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _config(_group(None), handAppliedUnits=None)

    with pytest.raises(EknError, match="handAppliedUnits"):
        await _diff(monkeypatch, cfg, _cluster({}), prune=True)
    assert (await _diff(monkeypatch, cfg, _cluster({}))).text() == ""


@pytest.mark.parametrize("prune", [False, True])
async def test_clusterdiff_prints_the_prunes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, prune: bool
) -> None:
    api = _cluster({DATABASE: LIVE[DATABASE], GONE: {}})
    await _diff(monkeypatch, _config(_group(None)), api)

    await cli.ClusterDiff(file=".", prune=prune).run()

    listed = [
        "# ns/ConfigMap/gone: would be deleted, not in the configuration",
        "# ns/PersistentVolumeClaim/database: would be deleted, not in the configuration (unit web)",
    ]
    # An unconfigured structlog, as here, prints to stdout too.
    assert [line for line in capsys.readouterr().out.splitlines() if line.startswith("#")] == (listed if prune else [])
