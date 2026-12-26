"""`ekn deploy` refuses to move a branch naming an unfetchable store path.

Issue #19. CI proves the render *it* built is fetchable; nothing proved the
render about to be deployed is, and the two differ the moment a pin moves.
Reached by hand on nixlab2 one minute before a deploy that would have taken
pynixd down -- a nixkube bump moved one leg of the cache package, and the
decision to stop rested on one person running one `curl` against a hostname
they typed from memory.

`storecheck.assert_fetchable` does the walk, and `tests/test_storecheck.py`
covers it. These cover the wiring on the commit path: which paths get asked
about, which substituters get used, and what happens when the answer is no.
"""

from __future__ import annotations

from typing import Any, Protocol

import pytest

from ekn import cachepush, release, storecheck
from ekn.eval import CacheConfigResult, DeployEvaluation, GitOpsManifestsResult, Instance
from ekn.release import ReleaseError, assert_committed_fetchable

_FILES = [
    ("app/default/ConfigMap/c.yaml", "data:\n  env: /nix/store/" + "a" * 32 + "-nodeEnv\n"),
    ("app/kustomization.yaml", "resources:\n  - default/ConfigMap/c.yaml\n"),
]

_NODE_ENV = "/nix/store/" + "a" * 32 + "-nodeEnv"


class _Recorder:
    """Stands in for `assert_fetchable`, and records how it was called."""

    def __init__(self, raises: Exception | None = None) -> None:
        self.calls: list[tuple[set[str], list[str]]] = []
        self.trusted_keys: list[list[str]] = []
        self.resigns: list[object] = []
        self.raises = raises

    async def __call__(
        self, roots: set[str], *, substituters: Any, trusted_keys: Any = (), resign: object = None
    ) -> None:
        self.calls.append((roots, list(substituters)))
        self.trusted_keys.append(list(trusted_keys))
        self.resigns.append(resign)
        if self.raises is not None:
            raise self.raises


class InstallRecorder(Protocol):
    def __call__(self, raises: Exception | None = ...) -> _Recorder: ...


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> InstallRecorder:
    def install(raises: Exception | None = None) -> _Recorder:
        rec = _Recorder(raises)
        monkeypatch.setattr("ekn.storecheck.assert_fetchable", rec)
        return rec

    return install


class TestWhatItAsksAbout:
    async def test_the_paths_come_from_the_committed_text(self, recorder: InstallRecorder) -> None:
        """The committed bytes, not the object tree. That is what a GitOps
        engine reads from the branch, and it covers a `tf` unit's rendered
        configuration, which is committed beside the manifests and is not a
        Kubernetes object at all."""
        rec = recorder()

        await assert_committed_fetchable(_FILES, ["https://nixkube.cachix.org"])

        assert len(rec.calls) == 1
        roots, substituters = rec.calls[0]
        assert roots == {_NODE_ENV.removeprefix("/nix/store/")}
        assert substituters == ["https://nixkube.cachix.org"]

    async def test_a_tf_units_rendered_config_is_covered(self, recorder: InstallRecorder) -> None:
        rec = recorder()
        tf_path = "/nix/store/" + "b" * 32 + "-provider"
        files = [("infra/config.tf.json", f'{{"x": "{tf_path}"}}\n')]

        await assert_committed_fetchable(files, ["https://cache.example"])

        assert rec.calls[0][0] == {tf_path.removeprefix("/nix/store/")}


class TestTheKeysTheNodesTrust:
    """`ekn.assertCachedKeys` reaches the check from the evaluation, as `ekn.assertCached` does."""

    _KEY = "nix-cache-1:7gm/+1Uow9GYSpeBl7MLooPKdWVbuciAaWgsHUgAXoQ="

    def _evaluated(self) -> GitOpsManifestsResult:
        config_map = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "c", "namespace": "default"},
            "data": {"env": _NODE_ENV},
        }
        return GitOpsManifestsResult.model_validate(
            {
                "config": {
                    "kubernetes": {"deploymentUnits": {"app": {"target": {"path": "app"}, "objects": [config_map]}}},
                    "deployment": {"deployBranch": "deploy"},
                    "ekn": {"assertCached": ["https://cache.example"], "assertCachedKeys": [self._KEY]},
                }
            }
        )

    async def test_commit_refuses_an_unsigned_path(
        self, recorder: InstallRecorder, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rec = recorder(storecheck.StorePathsUnsignedError("no signature"))

        async def evaluate(_instance: Instance) -> GitOpsManifestsResult:
            return self._evaluated()

        monkeypatch.setattr(release, "evaluate_gitops_manifests", evaluate)

        with pytest.raises(ReleaseError, match="no signature"):
            await release.commit(Instance(file="."), message="test")
        assert rec.trusted_keys == [[self._KEY]]
        assert rec.resigns == [None], "ekn commit writes to no cache"

    async def _deploy_refused(
        self, rec: _Recorder, monkeypatch: pytest.MonkeyPatch, cache: CacheConfigResult, *, cache_push: bool
    ) -> None:
        async def evaluate(_instance: Instance, **kwargs: bool) -> DeployEvaluation:
            return DeployEvaluation(
                gitops=self._evaluated(), validation=None, tofu_units=None, cache=cache if kwargs["cache"] else None
            )

        async def push(_cfg: CacheConfigResult, **_kwargs: bool) -> None:
            assert rec.calls == [], "the check came before the push"

        monkeypatch.setattr(release, "evaluate_deploy_config", evaluate)
        monkeypatch.setattr(cachepush, "push_cache_config", push)

        options = release.DeployOptions(verify=False, cache_push=cache_push, message="test")
        with pytest.raises(ReleaseError, match="no signature"):
            await release.deploy(Instance(file="."), options)
        assert rec.trusted_keys == [[self._KEY]]

    async def test_deploy_gets_an_unsigned_path_signed(
        self, recorder: InstallRecorder, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rec = recorder(storecheck.StorePathsUnsignedError("no signature"))
        cache = CacheConfigResult(cache_to=["ssh-ng://cache.example"], cache_paths=[_NODE_ENV])

        await self._deploy_refused(rec, monkeypatch, cache, cache_push=True)

        assert rec.resigns == [storecheck.resend_unsigned]

    @pytest.mark.parametrize(
        ("cache", "cache_push"),
        [
            pytest.param(CacheConfigResult(cache_paths=[_NODE_ENV]), True, id="no-cacheTo"),
            pytest.param(CacheConfigResult(cache_to=["ssh-ng://cache.example"]), True, id="no-paths"),
            pytest.param(
                CacheConfigResult(cache_to=["ssh-ng://cache.example"], cache_paths=[_NODE_ENV]),
                False,
                id="no-cache-push",
            ),
        ],
    )
    async def test_a_deploy_that_pushes_nothing_only_refuses(
        self, recorder: InstallRecorder, monkeypatch: pytest.MonkeyPatch, cache: CacheConfigResult, cache_push: bool
    ) -> None:
        """Getting a path signed writes to the cache."""
        rec = recorder(storecheck.StorePathsUnsignedError("no signature"))

        await self._deploy_refused(rec, monkeypatch, cache, cache_push=cache_push)

        assert rec.resigns == [None]


class TestWhenItDoesNothing:
    async def test_no_substituters_is_off(self, recorder: InstallRecorder) -> None:
        """Empty means off, which is right for an instance with no
        CSI-backed store: it has nothing to assert and should not pay for
        it."""
        rec = recorder()

        await assert_committed_fetchable(_FILES, [])

        assert rec.calls == []

    async def test_no_store_paths_asks_nothing(self, recorder: InstallRecorder) -> None:
        """A `tf`-only instance, or a render that names no store path, has
        nothing to ask about -- and asking with an empty set would trip
        `assert_fetchable`'s own "no substituters would pass everything"
        guard for the wrong reason."""
        rec = recorder()

        await assert_committed_fetchable(
            [("app/default/ConfigMap/c.yaml", "data:\n  key: value\n")],
            ["https://nixkube.cachix.org"],
        )

        assert rec.calls == []


class TestWhenTheAnswerIsNo:
    async def test_an_unfetchable_path_stops_the_deploy(self, recorder: InstallRecorder) -> None:
        """Refuses rather than warns. A path on no substituter is a mount
        that fails on a node, minutes later and well away from the deploy
        that caused it."""
        recorder(storecheck.StorePathsUnavailableError("nothing can serve /nix/store/...-nodeEnv"))

        with pytest.raises(ReleaseError) as exc:
            await assert_committed_fetchable(_FILES, ["https://nixkube.cachix.org"])

        assert "nodeEnv" in str(exc.value)

    async def test_a_substituter_that_cannot_answer_also_stops_it(self, recorder: InstallRecorder) -> None:
        """A cache that is down and a path that was never pushed need
        different fixes, and `assert_fetchable` keeps them apart. Neither is
        a reason to move the branch."""
        recorder(storecheck.NoSubstitutersError("no substituter was named"))

        with pytest.raises(ReleaseError):
            await assert_committed_fetchable(_FILES, ["https://nixkube.cachix.org"])
