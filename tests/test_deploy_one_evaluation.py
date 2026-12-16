# SPDX-License-Identifier: Apache-2.0
"""`ekn deploy` commits, validates and pushes one evaluation (#1130).

It evaluated three times: for the GitOps files, for the validation and for
the cache push. Each read the working tree, so an edit between them committed
one manifest and pushed the paths of another. Nothing here reaches Nix, a
cluster or git: the run stops where the branch would move.
"""

from __future__ import annotations

from typing import Any

import pytest

from ekn import cachepush, cli, release, schemagate, tofu, validation
from ekn.eval import CacheConfigResult, DeployEvaluation, GitOpsManifestsResult, ValidationResult

CACHE = CacheConfigResult(cache_to=["ssh-ng://cache"], cache_paths=["/nix/store/" + "a" * 32 + "-source"])
GITOPS = GitOpsManifestsResult.model_validate(
    {"config": {"kubernetes": {"deploymentUnits": {}}, "deployment": {"deployBranch": "deploy"}}}
)
VALIDATION = ValidationResult.model_construct()


class StopError(Exception):
    pass


@pytest.mark.parametrize(("verify", "cache_push"), [(True, True), (False, False)])
async def test_a_deploy_reads_one_evaluation(monkeypatch: pytest.MonkeyPatch, verify: bool, cache_push: bool) -> None:
    asked: list[dict[str, Any]] = []
    validated: list[ValidationResult] = []
    checked: list[list[Any]] = []
    pushed: list[CacheConfigResult] = []

    async def evaluate(_instance: Any, **kwargs: Any) -> DeployEvaluation:
        asked.append(kwargs)
        return DeployEvaluation(
            gitops=GITOPS,
            validation=VALIDATION if kwargs["validate"] else None,
            tofu_units=[] if kwargs["validate"] else None,
            cache=CACHE if kwargs["cache"] else None,
        )

    async def evaluate_again(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the deploy evaluated the configuration a second time")

    async def validate(cfg: ValidationResult) -> None:
        validated.append(cfg)

    async def check(units: list[Any]) -> None:
        checked.append(units)

    async def push(cfg: CacheConfigResult, **_kwargs: Any) -> None:
        pushed.append(cfg)

    async def fetchable(*_args: Any) -> None:
        return None

    async def finalize(*_args: Any, **_kwargs: Any) -> None:
        raise StopError

    monkeypatch.setattr(release, "evaluate_deploy_config", evaluate)
    for module, name in (
        (release, "evaluate_gitops_manifests"),
        (validation, "evaluate_validation_file"),
        (validation, "evaluate_validation_config"),
        (cli, "evaluate_cache_config"),
        (tofu, "evaluate_tofu_units"),
    ):
        monkeypatch.setattr(module, name, evaluate_again)
    monkeypatch.setattr(
        release, "gitops_files", lambda _result: release.GitOpsFiles("deploy", None, [("a.yaml", "{}")], [])
    )
    monkeypatch.setattr(release, "validate", validate)
    monkeypatch.setattr(schemagate, "check_tofu_units", check)
    monkeypatch.setattr(cachepush, "push_cache_config", push)
    monkeypatch.setattr(release, "assert_committed_fetchable", fetchable)
    monkeypatch.setattr(release, "finalize", finalize)

    with pytest.raises(StopError):
        await cli.Deploy(file=".", no_verify=not verify, cache_push=cache_push).run()

    assert asked == [{"validate": verify, "cache": cache_push}]
    assert validated == ([VALIDATION] if verify else [])
    assert checked == ([[]] if verify else [])
    assert pushed == ([CACHE] if cache_push else [])
