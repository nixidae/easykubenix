"""stdout and stderr that wait instead of raising when a child makes them non-blocking.

A child that inherits a standard stream shares its open file description, and
the O_NONBLOCK flag lives on the description. The `ssh` that a build store
`ssh-ng://...` starts sets O_NONBLOCK on its stdio while it runs (#1909). A
write from this process then raises `BlockingIOError` as soon as the reader
of the pipe falls behind, and a log line aborted `ekn kubeapply` between apply
groups. Clearing the flag again cannot work: ssh sets it while it runs. So the
writer waits for the fd to be writable instead, the way a blocking write
would.
"""

from __future__ import annotations

import io
import os
import select
import sys
from typing import TYPE_CHECKING, override

if TYPE_CHECKING:
    from collections.abc import Buffer
    from typing import TextIO


class WaitingWriter(io.RawIOBase):
    """A raw writer over *fd* that polls for POLLOUT on EAGAIN. Closing it leaves *fd* open."""

    def __init__(self, fd: int) -> None:
        super().__init__()
        self._fd = fd

    @override
    def fileno(self) -> int:
        return self._fd

    @override
    def writable(self) -> bool:
        return True

    @override
    def isatty(self) -> bool:
        return os.isatty(self._fd)

    @override
    def write(self, b: Buffer, /) -> int:
        while True:
            try:
                return os.write(self._fd, b)
            except BlockingIOError:
                poller = select.poll()
                poller.register(self._fd, select.POLLOUT)
                poller.poll()


def waiting(stream: TextIO) -> TextIO:
    """*stream* again, with its encoding, errors and line buffering, over a `WaitingWriter`."""
    stream.flush()
    return io.TextIOWrapper(
        io.BufferedWriter(WaitingWriter(stream.fileno())),
        encoding=stream.encoding,
        errors=stream.errors,
        line_buffering=bool(stream.line_buffering),
        write_through=True,
    )


def wait_on_nonblocking() -> None:
    """Replace `sys.stdout` and `sys.stderr` with writers that wait out O_NONBLOCK. Call it once, in `main`."""
    sys.stdout = waiting(sys.stdout)
    sys.stderr = waiting(sys.stderr)
