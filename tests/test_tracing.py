# SPDX-License-Identifier: Apache-2.0
"""ekn's spans (nixidae/nixidae#1714): one per stage, nested under the command, sent only when asked."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import kr8s.asyncio
import pytest
from huggorm_generated import _runtime
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from ekn import cachepush, kubeapply, tracing
from ekn.eval import CacheConfigResult, Instance, KubeApplyConfigResult, timed_stage

if TYPE_CHECKING:
    from collections.abc import Iterator

    from opentelemetry.sdk.trace import ReadableSpan

SOURCE = str(Path(__file__).parent.parent / "ekn" / "src")


@pytest.fixture(scope="session")
def _exporter() -> Iterator[InMemorySpanExporter]:
    # One per process: OpenTelemetry installs a provider once.
    exporter = InMemorySpanExporter()
    with tracing.exporting("ekn-test", exporter=exporter):
        yield exporter


@pytest.fixture
def spans(_exporter: InMemorySpanExporter) -> InMemorySpanExporter:
    _exporter.clear()
    return _exporter


def _python(code: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    # sys.path, not PYTHONPATH: the variable would reach every process the
    # child starts (nix/pythonpath.nix).
    return subprocess.run(
        [sys.executable, "-c", f"import sys; sys.path.insert(0, {SOURCE!r})\n{code}"],
        env={"PATH": os.environ.get("PATH", ""), **env},
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )


def _finished(spans: InMemorySpanExporter) -> dict[str, ReadableSpan]:
    """The spans that ended, by name, once the batch processor has handed them on."""
    provider = trace.get_tracer_provider()
    assert isinstance(provider, TracerProvider)
    provider.force_flush()
    return {span.name: span for span in spans.get_finished_spans()}


def test_a_stage_inside_a_stage_is_its_child(spans: InMemorySpanExporter) -> None:
    with pytest.raises(ValueError, match="boom"), timed_stage("outer"), timed_stage("inner", objects=3):
        raise ValueError("boom")
    named = _finished(spans)
    inner, outer = named["inner"], named["outer"]
    assert inner.parent is not None
    assert outer.context is not None
    assert inner.parent.span_id == outer.context.span_id
    assert inner.attributes == {"objects": 3}
    assert inner.status.status_code is StatusCode.ERROR


def test_a_provider_already_installed_keeps_the_spans(spans: InMemorySpanExporter) -> None:
    other = InMemorySpanExporter()
    with tracing.exporting("someone-else", exporter=other), timed_stage("stage"):
        pass
    assert list(_finished(spans)) == ["stage"]
    assert other.get_finished_spans() == ()


@pytest.mark.usefixtures("spans")
def test_a_daemon_operation_carries_the_current_span() -> None:
    # What huggorm asks as each call starts. `huggorm/tests/test_traceparent.py` proves it reaches the daemon.
    source = _runtime._TRACEPARENT
    assert source is not None
    with timed_stage("build"):
        current = trace.get_current_span().get_span_context()
        assert source() == f"00-{current.trace_id:032x}-{current.span_id:016x}-{current.trace_flags:02x}"
    assert source() == ""


class StopError(Exception):
    pass


async def test_kubeapply_nests_its_stages_under_one_span(
    spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = CacheConfigResult(cache_to=["ssh-ng://cache"], cache_paths=["/nix/store/" + "a" * 32 + "-source"])

    async def evaluate(*_args: Any, **_kwargs: Any) -> KubeApplyConfigResult:
        return KubeApplyConfigResult.model_validate(
            {
                "groups": [{"unit": None, "field_manager": "ekn", "objects": []}],
                "environment": "test",
                "resource_priority": {},
                "sops_age_identities": [],
                "handAppliedUnits": [],
                "cache": cache,
            }
        )

    async def nothing(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def api(*_args: Any, **_kwargs: Any) -> object:
        raise StopError

    monkeypatch.setattr(kubeapply, "evaluate_kubeapply_config", evaluate)
    monkeypatch.setattr(kubeapply, "run_pre_apply", nothing)
    monkeypatch.setattr(cachepush, "push_cache_config", nothing)
    monkeypatch.setattr(kr8s.asyncio, "api", api)

    with pytest.raises(StopError):
        await kubeapply.kubeapply(Instance(file="unused"), kubeapply.Options(skip_schema_check=True))

    named = _finished(spans)
    root = named["kubeapply"]
    assert root.context is not None
    assert root.parent is None
    assert root.status.status_code is StatusCode.ERROR
    for stage in ("kubeapply: evaluate", "kubeapply: cache-push (total, incl. network copy)"):
        parent = named[stage].parent
        assert parent is not None
        assert parent.span_id == root.context.span_id


def test_without_an_endpoint_nothing_loads_the_sdk() -> None:
    done = _python(
        "import sys\n"
        "import ekn.cli\n"
        "from ekn import tracing\n"
        "from opentelemetry import trace\n"
        "with tracing.exporting('ekn'):\n"
        "    with tracing.tracer.start_as_current_span('stage'):\n"
        "        pass\n"
        "print(isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider), 'opentelemetry.sdk' in sys.modules)\n",
        {},
    )
    assert done.stdout.split() == ["True", "False"]


def test_an_endpoint_that_does_not_answer_holds_the_exit_for_a_bounded_time() -> None:
    started = time.monotonic()
    done = _python(
        "from ekn import tracing\n"
        "with tracing.exporting('ekn'):\n"
        "    with tracing.tracer.start_as_current_span('stage'):\n"
        "        pass\n"
        "print('exited')\n",
        # Port 9 (discard) refuses on a host that runs nothing there, and the exporter retries with backoff.
        {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9"},
    )
    # structlog's default writes to stdout; `ekn`'s `main` sends it to stderr.
    assert done.stdout.splitlines()[-1] == "exited"
    assert "the last spans were not sent" in done.stdout
    assert time.monotonic() - started < tracing.SHUTDOWN_SECONDS + 10
