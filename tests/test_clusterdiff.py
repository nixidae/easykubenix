from __future__ import annotations

import base64
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, cast

import httpx
import kr8s
import pytest
from json_at import at

from ekn import clusterdiff, seeds
from ekn.clusterdiff import _normalize, cluster_diff, hidden_whole

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from huggorm.jsonprimop import JsonValue
    from kappy.apply import Manifest
    from kr8s.asyncio import Api


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


class _FakeResponse:
    # kr8s reads `Warning` off the headers of every apply response and logs
    # each one, so a fake with no `headers` raises rather than applying.
    def __init__(self, data: dict[str, Any], headers: dict[str, str] | None = None) -> None:
        self._data = data
        self.headers = headers or {}

    def json(self) -> dict[str, Any]:
        return self._data


class FakeApi:
    """Stands in for kr8s's real Api: answers GET (live lookup) and PATCH
    (dry-run apply) calls from a canned script instead of a live cluster.
    """

    namespace = "default"

    def as_api(self) -> Api:
        """This fake, typed as the client it stands in for."""
        return cast("Api", self)

    def __init__(self, script: dict[tuple[str, str], Any]) -> None:
        self._script = script
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    @asynccontextmanager
    async def call_api(
        self,
        method: str,
        *,
        version: str | None = None,
        url: str | None = None,
        namespace: str | None = None,
        content: str | None = None,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
    ) -> AsyncIterator[_FakeResponse]:
        self.calls.append((method, url or "", params))
        result = self._script[(method, url or "")]
        if isinstance(result, Exception):
            raise result
        yield _FakeResponse(result)

    # An API server that serves nothing but the built-in core kinds. That is
    # what `kappy.apply.discover` reads, and a kind absent from it is exactly the
    # case this file is about: a CRD nobody has applied to the cluster yet.
    # `discover` then raises ValueError, which `cluster_diff` reports.
    async def async_api_resources(self) -> list[dict[str, Any]]:
        return []

    async def async_api_resources_uncached(self) -> list[dict[str, Any]]:
        return []


def _not_found() -> kr8s.ServerError:
    response = httpx.Response(404, request=httpx.Request("GET", "http://x/"))
    return kr8s.ServerError("not found", response=response)


def _missing_namespace(namespace: str) -> kr8s.ServerError:
    response = httpx.Response(
        404,
        request=httpx.Request("PATCH", "http://x/"),
        json={
            "kind": "Status",
            "status": "Failure",
            "message": f'namespaces "{namespace}" not found',
            "reason": "NotFound",
            "details": {"name": namespace, "kind": "namespaces"},
            "code": 404,
        },
    )
    return kr8s.ServerError(f'namespaces "{namespace}" not found', response=response)


def _config_map(name: str, data: dict[str, str]) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": name, "namespace": "default"},
        "data": data,
    }


def _b64(text: str) -> str:
    """A live Secret `data` value: base64 of the credential, as the API server returns it."""
    return base64.b64encode(text.encode()).decode()


def _secret(
    name: str,
    *,
    data: dict[str, str] | None = None,
    string_data: dict[str, str] | None = None,
    annotations: dict[str, str] | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {"name": name, "namespace": "default"}
    if annotations is not None:
        metadata["annotations"] = annotations
    obj: dict[str, Any] = {"apiVersion": "v1", "kind": "Secret", "metadata": metadata}
    if data is not None:
        obj["data"] = data
    if string_data is not None:
        obj["stringData"] = string_data
    return obj


class _CrdApi(FakeApi):
    async def async_api_resources(self) -> list[dict[str, Any]]:
        return [
            {
                "kind": "CustomResourceDefinition",
                "version": "apiextensions.k8s.io/v1",
                "name": "customresourcedefinitions",
                "namespaced": False,
            }
        ]


class TestNormalize:
    def test_strips_noisy_metadata_and_status(self) -> None:
        obj: Manifest = {
            "kind": "ConfigMap",
            "metadata": {
                "name": "cfg",
                "resourceVersion": "123",
                "managedFields": [{"manager": "kubectl"}],
                "uid": "abc-def",
                "generation": 3,
                "creationTimestamp": "2026-01-01T00:00:00Z",
                "annotations": {
                    "kubectl.kubernetes.io/last-applied-configuration": "{}",
                    "keep-me": "yes",
                },
            },
            "data": {"key": "value"},
            "status": {"phase": "Active"},
        }

        result = _normalize(obj)

        assert "status" not in result
        metadata: JsonValue = {"name": "cfg", "annotations": {"keep-me": "yes"}}
        assert result["metadata"] == metadata
        assert result["data"] == {"key": "value"}


class TestClusterDiff:
    @pytest.mark.parametrize("skip_crds", [False, True])
    async def test_skip_crds_avoids_live_reads_and_dry_runs(self, skip_crds: bool) -> None:
        crd: Manifest = {
            "apiVersion": "apiextensions.k8s.io/v1",
            "kind": "CustomResourceDefinition",
            "metadata": {"name": "probes.example.org"},
            "spec": {"description": "new schema"},
        }
        cfg = _config_map("cfg", {"key": "updated"})
        crd_url = "customresourcedefinitions/probes.example.org"
        api = _CrdApi(
            {
                ("GET", crd_url): {**crd, "spec": {"description": "old schema"}},
                ("PATCH", crd_url): crd,
                ("GET", "configmaps/cfg"): _config_map("cfg", {"key": "old"}),
                ("PATCH", "configmaps/cfg"): cfg,
            }
        )
        result = await cluster_diff([crd, cfg], api=api.as_api(), field_manager="ekn", skip_crds=skip_crds)
        assert "+  key: updated" in result
        assert ("CustomResourceDefinition" in result) is (not skip_crds)
        crd_calls = [(method, url) for method, url, _ in api.calls if url == crd_url]
        assert crd_calls == ([] if skip_crds else [("GET", crd_url), ("PATCH", crd_url)])
        assert all(
            params is not None and params.get("dryRun") == "All" for method, _, params in api.calls if method == "PATCH"
        )

    async def test_skip_crd_only_diff_needs_no_object_api_calls(self) -> None:
        crd: Manifest = {
            "apiVersion": "apiextensions.k8s.io/v1",
            "kind": "CustomResourceDefinition",
            "metadata": {"name": "probes.example.org"},
        }
        api = FakeApi({})
        assert await cluster_diff([crd], api=api.as_api(), field_manager="ekn", skip_crds=True) == ""
        assert api.calls == []

    async def test_no_diff_when_live_matches_predicted(self) -> None:
        spec = _config_map("cfg", {"key": "value"})
        api = FakeApi(
            {
                ("GET", "configmaps/cfg"): spec,
                ("PATCH", "configmaps/cfg"): spec,
            }
        )

        result = await cluster_diff([spec], api=api.as_api(), field_manager="ekn")

        assert result == ""

    async def test_asks_as_the_apply_does(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Another field manager predicts another result than the apply. nixidae#2127."""
        spec = _config_map("cfg", {"key": "value"})
        managers: list[str] = []

        async def ssa_apply(_obj: object, *, field_manager: str, dry_run: bool) -> dict[str, Any]:
            assert dry_run
            managers.append(field_manager)
            return spec

        monkeypatch.setattr(clusterdiff, "ssa_apply", ssa_apply)
        api = FakeApi({("GET", "configmaps/cfg"): spec})

        await cluster_diff([spec], api=api.as_api(), field_manager="argocd-controller")

        assert managers == ["argocd-controller"]

    async def test_diff_for_new_object(self) -> None:
        spec = _config_map("brand-new", {"key": "value"})
        api = FakeApi(
            {
                ("GET", "configmaps/brand-new"): _not_found(),
                ("PATCH", "configmaps/brand-new"): spec,
            }
        )

        result = await cluster_diff([spec], api=api.as_api(), field_manager="ekn")

        assert "live/default/ConfigMap/brand-new" in result
        assert "predicted/default/ConfigMap/brand-new" in result
        assert "+data:" in result
        assert "+  key: value" in result

    async def test_diff_shows_changed_field(self) -> None:
        spec = _config_map("cfg", {"key": "updated"})
        live = _config_map("cfg", {"key": "old"})
        api = FakeApi(
            {
                ("GET", "configmaps/cfg"): live,
                ("PATCH", "configmaps/cfg"): spec,
            }
        )

        result = await cluster_diff([spec], api=api.as_api(), field_manager="ekn")

        assert "-  key: old" in result
        assert "+  key: updated" in result

    async def test_missing_namespace_shows_as_full_addition(self) -> None:
        spec = _config_map("argocd-cm", {"key": "value"})
        spec["metadata"]["namespace"] = "argocd"
        api = FakeApi(
            {
                ("GET", "configmaps/argocd-cm"): _not_found(),
                ("PATCH", "configmaps/argocd-cm"): _missing_namespace("argocd"),
                # kr8s reads any 404 from the apply PATCH as "the object is
                # not there yet" and retries as a create. A real API server
                # answers that POST with the same missing namespace, so the
                # fake does too.
                ("POST", "configmaps"): _missing_namespace("argocd"),
            }
        )

        result = await cluster_diff([spec], api=api.as_api(), field_manager="ekn")

        assert "argocd/ConfigMap/argocd-cm" in result
        assert "+data:" in result
        assert "+  key: value" in result

    async def test_unregistered_kind_is_reported_not_crashed(self) -> None:
        application: Manifest = {
            "apiVersion": "argoproj.io/v1alpha1",
            "kind": "Application",
            "metadata": {"name": "bootstrap", "namespace": "argocd"},
            "spec": {},
        }
        cfg = _config_map("cfg", {"key": "value"})
        api = FakeApi(
            {
                ("GET", "configmaps/cfg"): cfg,
                ("PATCH", "configmaps/cfg"): cfg,
            }
        )

        result = await cluster_diff([application, cfg], api=api.as_api(), field_manager="ekn")

        assert "argocd/Application/bootstrap" in result
        assert "not yet registered" in result
        # The one resolvable object still gets a real (empty, matching) diff --
        # one bad kind doesn't abort the whole run.
        assert result.count("#") == 1


class TestSeededObjects:
    """`ekn clusterdiff` follows the same rule the apply does, keyed on the
    variable: a seed whose variable is unset is not compared, because an
    apply would neither update nor remove it."""

    def test_every_value_is_blanked_on_both_sides(self) -> None:
        # No seeded fields, yet both sides are blanked: the fix is that a
        # Secret's values never print, seeded or not. nixidae/security#61.
        live: Manifest = {"kind": "Secret", "data": {"password": "b2xk", "username": "Y2k="}}
        predicted: Manifest = {"kind": "Secret", "data": {"password": "bmV3", "username": "Y2k="}}

        redacted_live, redacted_predicted = clusterdiff._redact_secret(live, predicted, unchanged=frozenset())

        assert redacted_live is not None
        assert at(redacted_live, "data", "password") == clusterdiff._REDACTED
        assert at(redacted_live, "data", "username") == clusterdiff._REDACTED
        # Changed on the predicted side, so the diff flags the key; unchanged
        # reads the same constant on both sides, so the diff stays quiet.
        assert at(redacted_predicted, "data", "password") == clusterdiff._REDACTED_CHANGED
        assert at(redacted_predicted, "data", "username") == clusterdiff._REDACTED

    def test_an_unchanged_field_is_never_marked_changed(self) -> None:
        # An unset seeded sibling (nixidae/security#42): its literal differs
        # from the live value, but an apply leaves it alone, so it must read
        # unchanged.
        live: Manifest = {"kind": "Secret", "data": {"legacy": "a2VwdA=="}}
        predicted: Manifest = {"kind": "Secret", "data": {"legacy": "$ekn:env:VAR"}}

        _, redacted_predicted = clusterdiff._redact_secret(live, predicted, unchanged=frozenset({"legacy"}))

        assert at(redacted_predicted, "data", "legacy") == clusterdiff._REDACTED

    def test_a_new_secret_has_no_live_side(self) -> None:
        predicted: Manifest = {"kind": "Secret", "stringData": {"password": "s3cret"}}

        redacted_live, redacted_predicted = clusterdiff._redact_secret(None, predicted, unchanged=frozenset())

        assert redacted_live is None
        assert at(redacted_predicted, "stringData", "password") == clusterdiff._REDACTED


class TestSecretValuesNeverPrinted:
    """Every `data`/`stringData` value of a Secret is blanked in the diff,
    seeded or not. A plain or SOPS-decrypted Secret must not print its live or
    new credential to stdout -- in CI that is the job log. nixidae/security#61.
    """

    @pytest.fixture(scope="class")
    def anyio_backend(self) -> str:
        return "asyncio"

    async def test_changed_value_is_marked_but_never_shown(self) -> None:
        spec = _secret("creds", data={"password": _b64("new-pw"), "username": _b64("ci")})
        live = _secret("creds", data={"password": _b64("old-pw"), "username": _b64("ci")})
        api = FakeApi(
            {
                ("GET", "secrets/creds"): live,
                ("PATCH", "secrets/creds"): spec,
            }
        )

        result = await cluster_diff([spec], api=api.as_api(), field_manager="ekn")

        for leak in ("new-pw", "old-pw", "ci", _b64("new-pw"), _b64("old-pw"), _b64("ci")):
            assert leak not in result, f"{leak!r} leaked into the diff"
        assert clusterdiff._REDACTED_CHANGED in result
        changed_lines = [line for line in result.splitlines() if line.startswith(("+", "-"))]
        assert any("password" in line for line in changed_lines)
        assert not any("username" in line for line in changed_lines), "an unchanged key was flagged"

    async def test_unchanged_secret_has_no_diff(self) -> None:
        spec = _secret("creds", data={"password": _b64("pw")})
        api = FakeApi(
            {
                ("GET", "secrets/creds"): spec,
                ("PATCH", "secrets/creds"): spec,
            }
        )

        assert await cluster_diff([spec], api=api.as_api(), field_manager="ekn") == ""

    async def test_new_secret_shows_keys_not_values(self) -> None:
        # Values chosen not to be substrings of their own key names.
        spec = _secret("creds", data={"password": _b64("zzz111"), "token": _b64("qqq222")})
        api = FakeApi(
            {
                ("GET", "secrets/creds"): _not_found(),
                ("PATCH", "secrets/creds"): spec,
            }
        )

        result = await cluster_diff([spec], api=api.as_api(), field_manager="ekn")

        assert "+  password:" in result
        assert "+  token:" in result
        for leak in ("zzz111", "qqq222", _b64("zzz111"), _b64("qqq222")):
            assert leak not in result, f"{leak!r} leaked into the diff"

    async def test_string_data_is_blanked(self) -> None:
        spec = _secret("creds", string_data={"password": "new-pw"})
        live = _secret("creds", data={"password": _b64("old-pw")})
        api = FakeApi(
            {
                ("GET", "secrets/creds"): live,
                ("PATCH", "secrets/creds"): spec,
            }
        )

        result = await cluster_diff([spec], api=api.as_api(), field_manager="ekn")

        for leak in ("new-pw", "old-pw", _b64("old-pw")):
            assert leak not in result, f"{leak!r} leaked into the diff"

    async def test_missing_namespace_fallback_does_not_leak(self) -> None:
        # The one path where the predicted side is the raw spec itself, holding
        # `stringData` plaintext, and live is absent.
        spec = _secret("creds", string_data={"password": "plain-pw"})
        spec["metadata"]["namespace"] = "fresh"
        api = FakeApi(
            {
                ("GET", "secrets/creds"): _not_found(),
                ("PATCH", "secrets/creds"): _missing_namespace("fresh"),
                ("POST", "secrets"): _missing_namespace("fresh"),
            }
        )

        result = await cluster_diff([spec], api=api.as_api(), field_manager="ekn")

        assert "fresh/Secret/creds" in result
        assert "plain-pw" not in result, "plaintext leaked on the missing-namespace path"

    async def test_seeded_sibling_unset_is_not_flagged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # One variable set and changed, one unset. Only the set key shows a
        # change; the unset sibling an apply would leave alone (nixidae/security#42,
        # the display-side counterpart) must not read as changed, nor leak its
        # literal reference.
        monkeypatch.setenv("EKN_DIFF_TOKEN_SET", "new-token")
        monkeypatch.delenv("EKN_DIFF_TOKEN_UNSET", raising=False)
        spec = _secret(
            "creds",
            string_data={"token": "$ekn:env:EKN_DIFF_TOKEN_SET", "legacy": "$ekn:env:EKN_DIFF_TOKEN_UNSET"},
            annotations={"ekn.dev/env-0": "EKN_DIFF_TOKEN_SET", "ekn.dev/env-1": "EKN_DIFF_TOKEN_UNSET"},
        )
        live = _secret("creds", data={"token": _b64("old-token"), "legacy": _b64("kept")})
        predicted = _secret("creds", data={"token": _b64("new-token"), "legacy": _b64("$ekn:env:EKN_DIFF_TOKEN_UNSET")})
        api = FakeApi(
            {
                ("GET", "secrets/creds"): live,
                ("PATCH", "secrets/creds"): predicted,
            }
        )

        result = await cluster_diff([spec], api=api.as_api(), field_manager="ekn")

        for leak in ("new-token", "old-token", "kept", "$ekn:env:", _b64("new-token"), _b64("kept")):
            assert leak not in result, f"{leak!r} leaked into the diff"
        changed_lines = [line for line in result.splitlines() if line.startswith(("+", "-"))]
        assert any("token:" in line and "legacy" not in line for line in changed_lines)
        assert not any("legacy" in line for line in changed_lines), "an unset seeded sibling was flagged"


class TestEncryptedNonSecret:
    """A SOPS-decrypted object that is not a Secret must not print its values
    either. `cluster_diff` cannot tell which field was encrypted, so it hides
    every value of a flagged non-Secret and emits a one-line note instead.
    nixidae/security#68.
    """

    @pytest.fixture(scope="class")
    def anyio_backend(self) -> str:
        return "asyncio"

    async def test_changed_flagged_object_notes_without_values(self) -> None:
        spec = _config_map("app", {"api-key": "zzz111"})
        live = _config_map("app", {"api-key": "yyy000"})
        api = FakeApi(
            {
                ("GET", "configmaps/app"): live,
                ("PATCH", "configmaps/app"): spec,
            }
        )

        result = await cluster_diff(
            [spec], api=api.as_api(), field_manager="ekn", encrypted=frozenset({"default/ConfigMap/app"})
        )

        assert "default/ConfigMap/app" in result
        assert "zzz111" not in result
        assert "yyy000" not in result
        assert "+" not in result, "a flagged object emitted a diff body"

    async def test_unchanged_flagged_object_is_quiet(self) -> None:
        spec = _config_map("app", {"api-key": "same"})
        api = FakeApi(
            {
                ("GET", "configmaps/app"): spec,
                ("PATCH", "configmaps/app"): spec,
            }
        )

        result = await cluster_diff(
            [spec], api=api.as_api(), field_manager="ekn", encrypted=frozenset({"default/ConfigMap/app"})
        )

        assert result == ""

    async def test_new_flagged_object_hidden(self) -> None:
        spec = _config_map("app", {"api-key": "zzz111"})
        api = FakeApi(
            {
                ("GET", "configmaps/app"): _not_found(),
                ("PATCH", "configmaps/app"): spec,
            }
        )

        result = await cluster_diff(
            [spec], api=api.as_api(), field_manager="ekn", encrypted=frozenset({"default/ConfigMap/app"})
        )

        assert "default/ConfigMap/app" in result
        assert "zzz111" not in result

    async def test_missing_namespace_flagged_object_hidden(self) -> None:
        spec = _config_map("app", {"api-key": "zzz111"})
        spec["metadata"]["namespace"] = "fresh"
        api = FakeApi(
            {
                ("GET", "configmaps/app"): _not_found(),
                ("PATCH", "configmaps/app"): _missing_namespace("fresh"),
                ("POST", "configmaps"): _missing_namespace("fresh"),
            }
        )

        result = await cluster_diff(
            [spec], api=api.as_api(), field_manager="ekn", encrypted=frozenset({"fresh/ConfigMap/app"})
        )

        assert "fresh/ConfigMap/app" in result
        assert "zzz111" not in result

    async def test_unflagged_object_still_shows_values(self) -> None:
        # The guard against over-hiding: a plain ConfigMap not in the set
        # diffs normally.
        spec = _config_map("plain", {"key": "updated"})
        live = _config_map("plain", {"key": "old"})
        api = FakeApi(
            {
                ("GET", "configmaps/plain"): live,
                ("PATCH", "configmaps/plain"): spec,
            }
        )

        result = await cluster_diff([spec], api=api.as_api(), field_manager="ekn", encrypted=frozenset())

        assert "+  key: updated" in result


class TestEncryptedSecretOutsideItsData:
    """SOPS can encrypt an annotation of a Secret too. The diff blanks `data`
    and `stringData` only, so such a Secret is hidden whole. nixidae/security#83.
    """

    @pytest.fixture(scope="class")
    def anyio_backend(self) -> str:
        return "asyncio"

    @pytest.mark.parametrize(
        ("source", "hidden"),
        [
            ({"kind": "Secret", "data": {"a": "ENC[x]"}, "sops": {"mac": "ENC[y]"}}, False),
            ({"kind": "Secret", "stringData": {"a": "ENC[x]"}, "sops": {"mac": "ENC[y]"}}, False),
            (
                {"kind": "Secret", "metadata": {"annotations": {"a": "ENC[x]"}}, "sops": {"mac": "ENC[y]"}},
                True,
            ),
            ({"kind": "Secret", "items": [{"a": "ENC[x]"}], "sops": {}}, True),
            ({"kind": "ConfigMap", "data": {"a": "ENC[x]"}, "sops": {}}, True),
            ({"kind": "ConfigMap", "data": {"a": "ENC[not sops]"}}, False),
        ],
    )
    def test_which_objects_are_hidden_whole(self, source: Manifest, hidden: bool) -> None:
        assert hidden_whole(source) is hidden

    async def test_a_flagged_secret_prints_no_value_of_any_field(self) -> None:
        spec = _secret("creds", data={"password": _b64("same-pw")}, annotations={"note": "zzz111"})
        live = _secret("creds", data={"password": _b64("same-pw")}, annotations={"note": "yyy000"})
        api = FakeApi(
            {
                ("GET", "secrets/creds"): live,
                ("PATCH", "secrets/creds"): spec,
            }
        )

        result = await cluster_diff(
            [spec], api=api.as_api(), field_manager="ekn", encrypted=frozenset({"default/Secret/creds"})
        )

        assert result == "# default/Secret/creds: SOPS-encrypted Secret, would change (values hidden)\n"


class TestMisplacedSeed:
    async def test_a_seed_outside_a_secret_stops_the_diff(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # nixidae/security#83: the diff would print the value of the variable.
        monkeypatch.setenv("EKN_DIFF_MISPLACED", "zzz111")
        spec = _config_map("app", {"password": "$ekn:env:EKN_DIFF_MISPLACED"})
        spec["metadata"]["annotations"] = {"ekn.dev/env-0": "EKN_DIFF_MISPLACED"}
        api = FakeApi({})

        with pytest.raises(seeds.MisplacedReferenceError) as caught:
            await cluster_diff([spec], api=api.as_api(), field_manager="ekn")

        assert "default/ConfigMap/app" in str(caught.value)
        assert "zzz111" not in str(caught.value)
        assert api.calls == []


def _immutable(name: str) -> kr8s.ServerError:
    # As the server answers it. The message holds the whole new template, the cause names the field.
    message = 'Invalid value: {"env":"hunter2"}: field is immutable'
    response = httpx.Response(
        422,
        request=httpx.Request("PATCH", "http://x/"),
        json={
            "reason": "Invalid",
            "message": f'ConfigMap "{name}" is invalid: spec.template: {message}',
            "details": {"causes": [{"reason": "FieldValueInvalid", "field": "spec.template", "message": message}]},
        },
    )
    return kr8s.ServerError(f'ConfigMap "{name}" is invalid: spec.template: {message}', response=response)


@pytest.mark.parametrize(
    ("annotations", "expected"),
    [
        ({"kappy.dev/recreate": "true"}, "would be deleted and created again, changes spec.template"),
        ({}, "the apply would fail, changes spec.template (immutable; pass --allow-recreate"),
        (
            {"kappy.dev/recreate": "true", "kappy.dev/no-recreate": ""},
            "the apply would fail, changes spec.template (immutable, and this object carries kappy.dev/no-recreate",
        ),
    ],
)
async def test_an_immutable_change_is_reported_and_the_diff_goes_on(annotations: dict[str, str], expected: str) -> None:
    refused = _config_map("a", {"key": "new"})
    refused["metadata"]["annotations"] = annotations
    other = _config_map("b", {"key": "new"})
    api = FakeApi(
        {
            ("GET", "configmaps/a"): _config_map("a", {"key": "old"}),
            ("PATCH", "configmaps/a"): _immutable("a"),
            ("GET", "configmaps/b"): _config_map("b", {"key": "old"}),
            ("PATCH", "configmaps/b"): other,
        }
    )

    text = await cluster_diff([refused, other], api=api.as_api(), field_manager="ekn")

    assert f"# default/ConfigMap/a: {expected}" in text
    assert "+  key: new" in text
    assert "hunter2" not in text
