# SPDX-License-Identifier: Apache-2.0
"""OpenTelemetry spans for ekn's stages, sent over OTLP/HTTP when an endpoint is set. nixidae/nixidae#1714.

Library code starts spans on `tracer`, from the API alone. With no SDK provider installed, each span is a no-op.
An entry point (`ekn`, or a program that calls ekn as a library) wraps its run in `exporting`, which installs the
SDK only when the standard OTLP endpoint variable is set. The exporter reads the rest of its settings
(`OTEL_EXPORTER_OTLP_HEADERS`, `OTEL_SERVICE_NAME`) from the environment itself.

A span's parent is the current one through `contextvars`: ekn's stages nest in one task, and a task group's child
starts with a copy of its parent's context. While spans are sent, huggorm sends the current span's `traceparent` with
each operation to a daemon that names `open-telemetry`, so pynixd's spans join the trace (nixidae/nixidae#1664).
"""

from __future__ import annotations

import contextlib
import os
import threading
from typing import TYPE_CHECKING, Final

import huggorm
import structlog
from opentelemetry import trace
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from opentelemetry.sdk.trace.export import SpanExporter

_log = structlog.get_logger()

ENDPOINT_VARIABLES: Final = ("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT")
SHUTDOWN_SECONDS: Final = 5.0
"""How long an exit waits for the last spans. The SDK's own shutdown waits up to 30 s on an endpoint that does not
answer."""

tracer: Final = trace.get_tracer("ekn")
_PROPAGATOR: Final = TraceContextTextMapPropagator()


def wanted(environ: Mapping[str, str]) -> bool:
    """Whether *environ* names an OTLP endpoint for traces."""
    return any(environ.get(name) for name in ENDPOINT_VARIABLES)


def traceparent() -> str:
    """The W3C `traceparent` of the current span, or empty."""
    carrier: dict[str, str] = {}
    _PROPAGATOR.inject(carrier)
    return carrier.get("traceparent", "")


@contextlib.contextmanager
def _propagating() -> Iterator[None]:
    previous = huggorm.set_traceparent_source(traceparent)
    try:
        yield
    finally:
        huggorm.set_traceparent_source(previous)


@contextlib.contextmanager
def exporting(
    service_name: str,
    *,
    exporter: SpanExporter | None = None,
    environ: Mapping[str, str] = os.environ,
) -> Iterator[None]:
    """Send the spans that end inside the block to *exporter*, or to the endpoint *environ* names.

    Installs nothing without either, or when a provider is installed already: a caller that set up its own keeps it.
    While any provider is installed, Nix daemon operations carry the current span. On exit it waits
    `SHUTDOWN_SECONDS` at most for the last spans.
    """
    if not isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
        with _propagating():
            yield
        return
    if exporter is None and not wanted(environ):
        yield
        return
    # Imported here, not at the top: the SDK and the exporter add about 90 ms to a start that sends nothing
    # (`-X importtime`, 2026-11-30; the API alone is about 28 ms).
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": service_name}), shutdown_on_exit=False)
    provider.add_span_processor(BatchSpanProcessor(exporter or OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    try:
        with _propagating():
            yield
    finally:
        # A daemon thread, so a dead endpoint cannot hold the exit longer than `SHUTDOWN_SECONDS`.
        shutdown = threading.Thread(target=provider.shutdown, name="ekn-tracing-shutdown", daemon=True)
        shutdown.start()
        shutdown.join(SHUTDOWN_SECONDS)
        if shutdown.is_alive():
            _log.warning("tracing: the last spans were not sent", seconds=SHUTDOWN_SECONDS)
