# SPDX-License-Identifier: Apache-2.0
"""Where the cluster fence sits inside `ekn kubeapply`.

Not whether it refuses -- `test_clusterfence.py` covers that -- but whether it
refuses *in time*. `ensure_age_identities` creates a Namespace and a Secret,
and `hold_the_engine` scales Deployments and StatefulSets down. Both run
before a single manifest is applied, so a fence below either of them is a
fence after the damage.

Nothing here reaches Nix or a cluster: the evaluation, the API and every step
around the fence are replaced, and what is asserted is the order of calls.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

import kr8s.asyncio
import pytest

from ekn import cachepush, cli, clusterfence, kubeapply, schemagate
from ekn.errors import EknError
from ekn.eval import Instance, KubeApplyConfigResult

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

LIVE = "3b2a1f0e-9d8c-4b7a-8e6f-5d4c3b2a1f0e"
OTHER = "00000000-1111-2222-3333-444444444444"


def _config(cluster_uid: str | None) -> KubeApplyConfigResult:
    return KubeApplyConfigResult.model_validate(
        {
            "groups": [{"unit": None, "field_manager": "ekn", "objects": []}],
            "environment": "test",
            "resource_priority": {},
            # Non-empty, so `ensure_age_identities` is reached at all -- the
            # call is guarded by this list being truthy.
            "sops_age_identities": [
                {"namespace": "argocd", "secretName": "sops-age-key"},
            ],
            "handAppliedUnits": [],
            "declaredUnits": [],
            "clusterUid": cluster_uid,
        }
    )


def _schema_check(calls: list[str], *, fail: bool) -> Callable[..., Awaitable[None]]:
    async def schema_check(*_args: Any, **_kwargs: Any) -> None:
        calls.append("schema_check")
        if fail:
            raise SystemExit(1)

    return schema_check


class Wire(Protocol):
    def __call__(self, cluster_uid: str | None, *, live: str = ..., schemas_fail: bool = ...) -> list[str]: ...


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> Wire:
    """Replace everything around the fence, and record what gets called."""
    calls: list[str] = []

    def use(cluster_uid: str | None, *, live: str = LIVE, schemas_fail: bool = False) -> list[str]:
        async def evaluate(*_args: Any, **_kwargs: Any) -> KubeApplyConfigResult:
            return _config(cluster_uid)

        async def api(*_args: Any, **_kwargs: Any) -> object:
            return object()

        async def identities(*_args: Any, **_kwargs: Any) -> None:
            calls.append("ensure_age_identities")

        async def hold(*_args: Any, **_kwargs: Any) -> set[tuple[str, str, str]]:
            calls.append("hold_the_engine")
            return set()

        async def apply_groups(*_args: Any, **_kwargs: Any) -> None:
            calls.append("apply_groups")

        async def read_cluster_id(*_args: Any, **_kwargs: Any) -> str:
            calls.append("fence")
            return live

        async def nothing(*_args: Any, **_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(kubeapply, "evaluate_kubeapply_config", evaluate)
        monkeypatch.setattr(kr8s.asyncio, "api", api)
        monkeypatch.setattr(kubeapply, "ensure_age_identities", identities)
        monkeypatch.setattr(kubeapply, "hold_the_engine", hold)
        monkeypatch.setattr(kubeapply, "apply_groups", apply_groups)
        monkeypatch.setattr(kubeapply, "run_pre_apply", nothing)
        monkeypatch.setattr(schemagate, "check_schemas_live", _schema_check(calls, fail=schemas_fail))
        monkeypatch.setattr(clusterfence, "read_cluster_id", read_cluster_id)
        monkeypatch.setattr(cachepush, "push_cache_config", nothing)
        return calls

    return use


def _command(**kwargs: Any) -> cli.KubeApply:
    return cli.KubeApply(file=".", **kwargs)


class TestTheFenceComesFirst:
    async def test_a_mismatch_stops_before_anything_is_created(self, wired: Wire) -> None:
        """`ensure_age_identities` is the first write in this command. On the
        wrong cluster it creates a Namespace and a Secret, and it runs before
        any manifest -- so this is the assertion that pins the ordering."""
        calls = wired(OTHER)

        with pytest.raises(EknError):
            await _command().run()

        assert calls == ["fence"]

    async def test_a_mismatch_stops_before_the_engine_is_paused(self, wired: Wire) -> None:
        """The other pre-apply write. Pausing an engine on the wrong cluster
        scales somebody's real workloads to zero."""
        calls = wired(OTHER)

        with pytest.raises(EknError):
            await _command(pause_engine=True).run()

        assert "hold_the_engine" not in calls

    async def test_an_undeclared_cluster_stops_there_too(self, wired: Wire) -> None:
        calls = wired(None)

        with pytest.raises(EknError):
            await _command().run()

        assert calls == ["fence"]

    async def test_a_match_runs_the_whole_apply(self, wired: Wire) -> None:
        """The positive control. Without it every test above passes against a
        fence that refuses unconditionally."""
        calls = wired(LIVE)

        await _command().run()

        assert calls == ["fence", "schema_check", "ensure_age_identities", "apply_groups"]

    async def test_a_schema_violation_stops_before_anything_is_created(self, wired: Wire) -> None:
        calls = wired(LIVE, schemas_fail=True)

        with pytest.raises(SystemExit):
            await _command().run()

        assert calls == ["fence", "schema_check"]

    async def test_skip_schema_check_skips_it(self, wired: Wire) -> None:
        calls = wired(LIVE, schemas_fail=True)

        await _command(skip_schema_check=True).run()

        assert calls == ["fence", "ensure_age_identities", "apply_groups"]

    async def test_the_flag_gets_past_an_undeclared_cluster(self, wired: Wire) -> None:
        calls = wired(None)

        await _command(i_dont_know_which_cluster_this_is=True).run()

        assert calls == ["fence", "schema_check", "ensure_age_identities", "apply_groups"]

    async def test_the_flag_does_not_get_past_a_mismatch(self, wired: Wire) -> None:
        """The same rule `test_clusterfence` states, asserted through the
        command -- so wiring the flag to the wrong argument cannot pass."""
        calls = wired(OTHER)

        with pytest.raises(EknError):
            await _command(i_dont_know_which_cluster_this_is=True).run()

        assert calls == ["fence"]


class TestTheLibraryFunction:
    """`ekn.kubeapply.kubeapply`, called as a program that imports ekn calls it."""

    async def test_it_runs_the_whole_apply_with_no_command_object(self, wired: Wire) -> None:
        calls = wired(LIVE)

        await kubeapply.kubeapply(Instance(file="."), kubeapply.Options())

        assert calls == ["fence", "schema_check", "ensure_age_identities", "apply_groups"]

    async def test_its_fence_refuses_a_mismatch_in_time(self, wired: Wire) -> None:
        calls = wired(OTHER)

        with pytest.raises(EknError):
            await kubeapply.kubeapply(Instance(file="."), kubeapply.Options(pause_engine=True))

        assert calls == ["fence"]
