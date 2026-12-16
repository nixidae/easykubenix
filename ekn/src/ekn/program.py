"""The start of a program that runs ekn's library: `ekn` itself, or one that imports it."""

from __future__ import annotations

import contextlib
import logging
import sys
from typing import TYPE_CHECKING

import structlog

from ekn import stdio, storecheck, tracing

if TYPE_CHECKING:
    from collections.abc import Iterator


def configure_logging(level: int = logging.INFO) -> None:
    """Console-rendered structlog lines on stderr, from *level* up.

    stderr, not structlog's default stdout: `ekn tofu output` and `ekn render`
    write their result to stdout for a caller to redirect.
    """
    structlog.configure(
        processors=[structlog.dev.ConsoleRenderer()],
        logger_factory=structlog.PrintLoggerFactory(sys.stderr),
        wrapper_class=structlog.make_filtering_bound_logger(level),
        cache_logger_on_first_use=True,
    )


@contextlib.contextmanager
def program(service_name: str) -> Iterator[None]:
    """Set up the process for ekn's library, and export its spans as *service_name* until the block ends.

    Enter it once, in `main`, before the event loop starts: huggorm refuses to
    resize a pool that runs, and the ssh of an ssh-ng:// build store shares
    this process's stderr (nixidae/nixidae#1909).
    """
    stdio.wait_on_nonblocking()
    configure_logging()
    storecheck.size_store_pool()
    with tracing.exporting(service_name):
        yield


__all__ = ["configure_logging", "program"]
