"""`ekn.render`: `ekn render` as a library call, and the errors it raises instead of exiting."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from ekn import render
from ekn.errors import EknError
from ekn.eval import Instance

if TYPE_CHECKING:
    from huggorm.jsonprimop import JsonValue

OBJECTS: list[JsonValue] = [
    {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "demo"}},
    {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "settings", "namespace": "demo"}},
]


def _evaluating(result: JsonValue) -> object:
    async def evaluate(*_args: object, **_kwargs: object) -> tuple[JsonValue, None]:
        return result, None

    return evaluate


async def test_render_returns_documents_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(render, "evaluate_generated_with_spec", _evaluating(OBJECTS))
    documents = await render.render(Instance(file="."))
    assert [path for path, _ in documents] == ["none/Namespace/demo.yaml", "demo/ConfigMap/settings.yaml"]
    assert capsys.readouterr().out == ""
    stream = render.yaml_stream(documents)
    assert stream.count("---\n") == len(OBJECTS)
    assert "kind: ConfigMap" in stream


async def test_render_of_a_non_list_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(render, "evaluate_generated_with_spec", _evaluating({"kind": "Namespace"}))
    with pytest.raises(render.RenderError, match="expected a list result, got dict"):
        await render.render(Instance(file="."))


async def test_render_turns_an_unknown_target_into_its_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def evaluate(*_args: object, **_kwargs: object) -> tuple[JsonValue, None]:
        raise ValueError("no deployment unit named nope")

    monkeypatch.setattr(render, "evaluate_generated_with_spec", evaluate)
    with pytest.raises(EknError, match="no deployment unit named nope"):
        await render.render(Instance(file="."), render.RenderOptions(targets=("nope",)))
