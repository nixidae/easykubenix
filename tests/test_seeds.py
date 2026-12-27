from __future__ import annotations

import base64
from typing import TYPE_CHECKING, Any, cast

import pytest
from json_at import at

from ekn import seeds

if TYPE_CHECKING:
    from kappy.apply import Manifest
    from kr8s.asyncio import Api

#: The fixtures stand in for every call that would reach it.
NO_API = cast("Api", object())


def secret(*, annotations: dict[str, str] | None = None, **string_data: str) -> dict[str, Any]:
    """An ArgoCD-repository-credential-shaped Secret: mostly ordinary
    configuration, with a reference in one field."""
    metadata: dict[str, Any] = {"name": "repo-creds", "namespace": "argocd"}
    if annotations is not None:
        metadata["annotations"] = annotations
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": metadata,
        "stringData": {"type": "git", "username": "ci-token", **string_data},
    }


SEEDED = secret(
    annotations={"ekn.dev/env-0": "ARGOCD_REPO_PASSWORD"},
    password="$ekn:env:ARGOCD_REPO_PASSWORD",
)

#: Two references on one object, so an update can set one and leave the other.
TWO_SEEDED = secret(
    annotations={"ekn.dev/env-0": "ARGOCD_REPO_PASSWORD", "ekn.dev/env-1": "ESO_TOKEN"},
    password="$ekn:env:ARGOCD_REPO_PASSWORD",
    token="$ekn:env:ESO_TOKEN",
)


class FakeObject:
    """Stands in for a kr8s APIObject: either present, or not."""

    def __init__(self, raw: dict[str, Any] | None) -> None:
        self._raw = raw

    async def async_refresh(self) -> None:
        if self._raw is None:
            import kr8s

            raise kr8s.NotFoundError("absent")

    @property
    def raw(self) -> dict[str, Any]:
        assert self._raw is not None
        return self._raw


@pytest.fixture
def absent(monkeypatch: pytest.MonkeyPatch) -> None:
    async def build_object(_spec: dict[str, Any], _api: object) -> FakeObject:
        return FakeObject(None)

    monkeypatch.setattr(seeds, "build_object", build_object)


def live_with(**data: str) -> dict[str, Any]:
    return {"data": {key: base64.b64encode(value.encode()).decode() for key, value in data.items()}}


@pytest.fixture
def present(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state = live_with(password="live-value")

    async def build_object(_spec: dict[str, Any], _api: object) -> FakeObject:
        return FakeObject(state)

    monkeypatch.setattr(seeds, "build_object", build_object)
    return state


class TestDiscovery:
    def test_an_object_is_seeded_by_its_annotations(self) -> None:
        # Shallow: this is what lets a caller decide without walking.
        assert seeds.is_seeded(SEEDED)
        assert seeds.annotated_variables(SEEDED) == ["ARGOCD_REPO_PASSWORD"]

    def test_an_object_holding_a_reference_but_unmarked_is_not_seeded(self) -> None:
        assert not seeds.is_seeded(secret(password="$ekn:env:ARGOCD_REPO_PASSWORD"))

    def test_an_ordinary_object_is_not_seeded(self) -> None:
        assert not seeds.is_seeded(secret(password="hunter2"))
        assert seeds.annotated_variables({"kind": "ConfigMap"}) == []

    def test_variables_come_back_in_index_order(self) -> None:
        # "10" must not sort before "2". The annotation index is a number.
        obj = secret(
            annotations={f"ekn.dev/env-{index}": f"VAR_{index}" for index in range(11)},
            password="$ekn:env:VAR_0",
        )
        assert seeds.annotated_variables(obj)[:3] == ["VAR_0", "VAR_1", "VAR_2"]
        assert seeds.annotated_variables(obj)[-1] == "VAR_10"

    def test_references_carry_the_path_they_sit_at(self) -> None:
        assert seeds.references(SEEDED) == [seeds.SeedReference(("stringData", "password"), "ARGOCD_REPO_PASSWORD")]


class TestSubstitution:
    def test_a_value_replaces_the_reference_and_nothing_else(self) -> None:
        result = seeds.substitute(SEEDED, {"ARGOCD_REPO_PASSWORD": "s3cret"})
        assert result["stringData"] == {
            "type": "git",
            "username": "ci-token",
            "password": "s3cret",
        }

    def test_substitution_does_not_mutate_the_input(self) -> None:
        seeds.substitute(SEEDED, {"ARGOCD_REPO_PASSWORD": "s3cret"})
        assert SEEDED["stringData"]["password"] == "$ekn:env:ARGOCD_REPO_PASSWORD"

    @pytest.mark.parametrize("value", ['a"quote', "a\\backslash", "a\nnewline", "£unicode"])
    def test_an_awkward_value_survives(self, value: str) -> None:
        # Structural, not textual. Splicing into rendered JSON would break on
        # every one of these.
        result = seeds.substitute(SEEDED, {"ARGOCD_REPO_PASSWORD": value})
        assert at(result, "stringData", "password") == value


class TestResolve:
    async def test_absent_and_set_creates(self, absent: None, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ARGOCD_REPO_PASSWORD", "s3cret")
        plan = await seeds.resolve([SEEDED], api=NO_API)
        assert [a.verb for a in plan.actions] == ["create"]
        assert at(plan.objects[0], "stringData", "password") == "s3cret"

    async def test_absent_and_unset_aborts_before_applying_anything(
        self, absent: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ARGOCD_REPO_PASSWORD", raising=False)
        with pytest.raises(seeds.MissingVariablesError, match="ARGOCD_REPO_PASSWORD is not set"):
            await seeds.resolve([SEEDED], api=NO_API)

    async def test_every_missing_variable_is_listed_at_once(
        self, absent: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Bootstrapping a cluster with two seeds must not be two failed
        # applies.
        monkeypatch.delenv("ARGOCD_REPO_PASSWORD", raising=False)
        monkeypatch.delenv("ESO_TOKEN", raising=False)
        other = secret(annotations={"ekn.dev/env-0": "ESO_TOKEN"}, password="$ekn:env:ESO_TOKEN")
        with pytest.raises(seeds.MissingVariablesError) as caught:
            await seeds.resolve([SEEDED, other], api=NO_API)
        assert "ARGOCD_REPO_PASSWORD is not set" in str(caught.value)
        assert "ESO_TOKEN is not set" in str(caught.value)

    async def test_present_and_unset_leaves_the_credential_alone(
        self, present: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The steady state. The rendered object must never be applied as it
        # stands: server-side apply under field manager `ekn` would overwrite
        # the live credential with the literal reference. The value already
        # in the cluster goes back into the field instead, so the apply is a
        # no-op for the credential and ordinary for every other field.
        monkeypatch.delenv("ARGOCD_REPO_PASSWORD", raising=False)
        plan = await seeds.resolve([SEEDED], api=NO_API)
        assert [a.verb for a in plan.actions] == ["skip"]
        assert at(plan.objects[0], "stringData", "password") == "live-value"
        assert seeds.REFERENCE_PREFIX not in str(plan.objects[0])

    async def test_present_and_set_to_the_same_value_is_a_no_op(
        self, present: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A variable left exported must not churn the credential. The object
        # is still applied, carrying the value the cluster already holds, so
        # any other field on it reconciles.
        monkeypatch.setenv("ARGOCD_REPO_PASSWORD", "live-value")
        plan = await seeds.resolve([SEEDED], api=NO_API)
        assert [a.verb for a in plan.actions] == ["unchanged"]
        assert at(plan.objects[0], "stringData", "password") == "live-value"

    async def test_present_and_set_to_a_different_value_updates(
        self, present: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ARGOCD_REPO_PASSWORD", "rotated")
        plan = await seeds.resolve([SEEDED], api=NO_API)
        assert [a.verb for a in plan.actions] == ["update"]
        assert at(plan.objects[0], "stringData", "password") == "rotated"

    async def test_update_keeps_an_unset_sibling_from_the_cluster(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # One variable is set and rotated, a sibling on the same object is
        # unset. The sibling must carry the value the cluster already holds,
        # never the literal reference: server-side apply under manager `ekn`
        # would otherwise write `$ekn:env:ESO_TOKEN` over the live credential
        # (nixidae/security#42).
        state = live_with(password="live-password", token="live-token")

        async def build_object(_spec: dict[str, Any], _api: object) -> FakeObject:
            return FakeObject(state)

        monkeypatch.setattr(seeds, "build_object", build_object)
        monkeypatch.setenv("ARGOCD_REPO_PASSWORD", "rotated")
        monkeypatch.delenv("ESO_TOKEN", raising=False)
        plan = await seeds.resolve([TWO_SEEDED], api=NO_API)
        assert [a.verb for a in plan.actions] == ["update"]
        assert at(plan.objects[0], "stringData", "password") == "rotated"
        assert at(plan.objects[0], "stringData", "token") == "live-token"
        assert seeds.REFERENCE_PREFIX not in str(plan.objects[0])

    async def test_unchanged_keeps_an_unset_sibling_from_the_cluster(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A is set to the value the cluster already holds (so nothing changes),
        # B is unset. `_resolve` owns this path too: A keeps its value, B takes
        # the live credential, and neither holds the literal reference.
        state = live_with(password="live-password", token="live-token")

        async def build_object(_spec: dict[str, Any], _api: object) -> FakeObject:
            return FakeObject(state)

        monkeypatch.setattr(seeds, "build_object", build_object)
        monkeypatch.setenv("ARGOCD_REPO_PASSWORD", "live-password")
        monkeypatch.delenv("ESO_TOKEN", raising=False)
        plan = await seeds.resolve([TWO_SEEDED], api=NO_API)
        assert [a.verb for a in plan.actions] == ["unchanged"]
        assert at(plan.objects[0], "stringData", "password") == "live-password"
        assert at(plan.objects[0], "stringData", "token") == "live-token"
        assert seeds.REFERENCE_PREFIX not in str(plan.objects[0])

    async def test_update_aborts_when_an_unset_sibling_cannot_be_read_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The set variable rotates, so the object must be applied, but the
        # unset sibling's live value cannot be read back -- a binary value, or
        # a key removed from the live object. Applying would write the literal
        # over that credential or drop the field, so refuse and name it
        # (nixidae/security#42).
        state = live_with(password="live-password")  # no `token` key

        async def build_object(_spec: dict[str, Any], _api: object) -> FakeObject:
            return FakeObject(state)

        monkeypatch.setattr(seeds, "build_object", build_object)
        monkeypatch.setenv("ARGOCD_REPO_PASSWORD", "rotated")
        monkeypatch.delenv("ESO_TOKEN", raising=False)
        with pytest.raises(seeds.UnresolvableSeedError, match="ESO_TOKEN"):
            await seeds.resolve([TWO_SEEDED], api=NO_API)

    async def test_a_declared_but_unreferenced_variable_still_reports(self) -> None:
        # The annotation and the reference are written together, so a
        # mismatch means something is wrong. Report it rather than hide it.
        obj = secret(
            annotations={"ekn.dev/env-0": "ARGOCD_REPO_PASSWORD", "ekn.dev/env-1": "STRAY"},
            password="$ekn:env:ARGOCD_REPO_PASSWORD",
        )
        rows = seeds.describe([obj])
        assert [(row.variable, row.field) for row in rows] == [
            ("ARGOCD_REPO_PASSWORD", "stringData.password"),
            ("STRAY", ""),
        ]

    async def test_an_unseeded_object_passes_through_untouched(self, absent: None) -> None:
        plain: Manifest = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "plain"}}
        plan = await seeds.resolve([plain], api=NO_API)
        assert plan.objects == [plain]
        assert plan.actions == []

    async def test_a_secret_with_a_reference_but_no_annotation_aborts(
        self, absent: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # nixidae/nixidae#1153: an `ekn.envSeed` outside `ekn.envSeeded`.
        # With the variable set, ekn applied the literal reference on sg1.
        monkeypatch.setenv("SOLID_TOKEN", "s3cret")
        unwrapped = secret(password="$ekn:env:SOLID_TOKEN")
        with pytest.raises(seeds.UnwrappedReferenceError) as caught:
            await seeds.resolve([SEEDED, unwrapped], api=NO_API)
        message = str(caught.value)
        assert "argocd/Secret/repo-creds" in message
        assert "stringData.password" in message
        assert "ekn.envSeeded" in message

    @pytest.mark.parametrize(
        ("kind", "field"),
        [("ConfigMap", "data"), ("ConfigMap", "stringData"), ("Secret", "data"), ("Secret", "spec")],
    )
    @pytest.mark.parametrize("supplied", [True, False])
    async def test_a_reference_outside_a_secrets_string_data_aborts(
        self, present: dict[str, Any], monkeypatch: pytest.MonkeyPatch, kind: str, field: str, supplied: bool
    ) -> None:
        # nixidae/security#83. Unset too: the apply would write the decoded
        # live value where it does not belong.
        if supplied:
            monkeypatch.setenv("SOLID_TOKEN", "s3cret")
        else:
            monkeypatch.delenv("SOLID_TOKEN", raising=False)
        obj: Manifest = {
            "apiVersion": "v1",
            "kind": kind,
            "metadata": {"name": "app", "namespace": "argocd", "annotations": {"ekn.dev/env-0": "SOLID_TOKEN"}},
            field: {"password": "$ekn:env:SOLID_TOKEN"},
        }
        with pytest.raises(seeds.MisplacedReferenceError) as caught:
            await seeds.resolve([SEEDED, obj], api=NO_API)
        message = str(caught.value)
        assert f"argocd/{kind}/app" in message
        assert f"{field}.password" in message
        assert "repo-creds" not in message
        assert "s3cret" not in message

    async def test_a_lookalike_outside_a_secret_is_a_literal(self, absent: None) -> None:
        lookalike: Manifest = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "docs"},
            "data": {"example": "$ekn:env:NOT_A_SEED"},
        }
        plan = await seeds.resolve([lookalike], api=NO_API)
        assert plan.objects == [lookalike]


class TestDescribe:
    def test_it_names_the_variable_the_object_and_the_field(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ARGOCD_REPO_PASSWORD", "s3cret")
        rows = seeds.describe([SEEDED])
        assert len(rows) == 1
        assert rows[0].variable == "ARGOCD_REPO_PASSWORD"
        assert rows[0].identity == "argocd/Secret/repo-creds"
        assert rows[0].field == "stringData.password"
        assert rows[0].is_set is True
        # No cluster consulted yet: unknown, not absent.
        assert rows[0].in_cluster is None

    def test_it_ignores_objects_that_need_nothing(self) -> None:
        assert seeds.describe([secret(password="hunter2")]) == []

    async def test_without_a_cluster_presence_stays_unknown(self) -> None:
        # "Unknown" and "absent" are different answers, and an operator
        # bringing up a new cluster has to tell them apart.
        rows = await seeds.inspect(seeds.describe([SEEDED]), api=None)
        assert rows[0].in_cluster is None

    async def test_with_a_cluster_presence_is_filled_in(self, present: dict[str, Any]) -> None:
        rows = await seeds.inspect(seeds.describe([SEEDED]), api=NO_API)
        assert rows[0].in_cluster is True

    async def test_an_absent_object_reports_absent(self, absent: None) -> None:
        rows = await seeds.inspect(seeds.describe([SEEDED]), api=NO_API)
        assert rows[0].in_cluster is False


class TestTable:
    def test_it_lines_the_columns_up(self) -> None:
        rows = [
            seeds.SeedRow("SHORT", "argocd", "Secret", "repo-creds", "stringData.password", True, False),
            seeds.SeedRow(
                "A_MUCH_LONGER_VARIABLE_NAME", "external-secrets", "Secret", "store", "stringData.token", False, None
            ),
        ]
        lines = seeds.table(rows).splitlines()
        assert lines[0].startswith("VARIABLE")
        # Every row's OBJECT column starts at the same offset.
        offsets = {line.index("argocd") for line in lines[1:2]}
        assert lines[2].index("external-secrets") in offsets

    def test_unknown_presence_is_not_reported_as_absent(self) -> None:
        row = seeds.SeedRow("V", "ns", "Secret", "n", "stringData.p", False, None)
        assert seeds.table([row]).splitlines()[1].split()[-1] == "?"
        present = row._replace(in_cluster=False)
        assert seeds.table([present]).splitlines()[1].split()[-1] == "no"


class TestEmptyIsUnset:
    """An exported-but-empty variable is not a value.

    A shell exports one from a substitution that produced nothing. Treating
    it as set is worse than treating it as missing: the apply succeeds, the
    Secret exists with a zero-length credential, and only the consumer's
    authentication failure says otherwise.
    """

    def test_empty_is_not_supplied(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ARGOCD_REPO_PASSWORD", "")
        assert seeds.is_supplied("ARGOCD_REPO_PASSWORD") is False
        monkeypatch.setenv("ARGOCD_REPO_PASSWORD", "x")
        assert seeds.is_supplied("ARGOCD_REPO_PASSWORD") is True

    async def test_absent_and_empty_aborts_instead_of_creating(
        self, absent: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ARGOCD_REPO_PASSWORD", "")
        with pytest.raises(seeds.MissingVariablesError, match="ARGOCD_REPO_PASSWORD is not set"):
            await seeds.resolve([SEEDED], api=NO_API)

    def test_describe_reports_empty_as_not_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ARGOCD_REPO_PASSWORD", "")
        assert seeds.describe([SEEDED])[0].is_set is False


class TestOtherFieldsStillReconcile:
    """Leaving the credential alone must not freeze the rest of the object.

    A seeded Secret is ordinary configuration with a credential in one
    field, so the other fields are exactly the ones somebody edits next. An
    earlier version dropped the whole object, and an unrelated `username`
    change silently failed to apply until the password itself changed.
    """

    async def test_a_skip_still_applies_the_object(
        self, present: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ARGOCD_REPO_PASSWORD", raising=False)
        edited = secret(
            annotations={"ekn.dev/env-0": "ARGOCD_REPO_PASSWORD"},
            password="$ekn:env:ARGOCD_REPO_PASSWORD",
        )
        edited["stringData"]["username"] = "oauth2"
        plan = await seeds.resolve([edited], api=NO_API)

        assert [a.verb for a in plan.actions] == ["skip"]
        assert len(plan.objects) == 1
        # The edit lands...
        assert at(plan.objects[0], "stringData", "username") == "oauth2"
        # ...and the credential is written back exactly as the cluster holds
        # it, so the apply is a no-op for that field rather than a deletion.
        assert at(plan.objects[0], "stringData", "password") == "live-value"

    async def test_an_unreadable_live_value_falls_back_to_dropping(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Nothing to reconstruct the field from, so applying would delete it.
        # Leave the object out entirely instead.
        async def build_object(_spec: dict[str, Any], _api: object) -> FakeObject:
            return FakeObject({"data": {}})

        monkeypatch.setattr(seeds, "build_object", build_object)
        monkeypatch.delenv("ARGOCD_REPO_PASSWORD", raising=False)
        plan = await seeds.resolve([SEEDED], api=NO_API)
        assert [a.verb for a in plan.actions] == ["skip"]
        assert plan.objects == []
