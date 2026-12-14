"""`ekn.stdio`: a standard stream a child made non-blocking (#1909)."""

from __future__ import annotations

import fcntl
import os
import threading
import time

import pytest

from ekn.stdio import waiting

PAYLOAD = "keeping owned object kind=EndpointSlice\n" * 50_000


def _nonblocking_full_pipe() -> tuple[int, int]:
    """A pipe whose write end has O_NONBLOCK, as ssh leaves it, and no room left."""
    r, w = os.pipe()
    fcntl.fcntl(w, fcntl.F_SETFL, fcntl.fcntl(w, fcntl.F_GETFL) | os.O_NONBLOCK)
    try:
        while True:
            os.write(w, b"x" * 4096)
    except BlockingIOError:
        pass
    return r, w


def _slow_reader(r: int, received: list[int]) -> threading.Thread:
    def drain() -> None:
        time.sleep(0.2)
        with os.fdopen(r, "rb") as f:
            received.append(len(f.read()))

    thread = threading.Thread(target=drain)
    thread.start()
    return thread


def test_a_plain_write_raises_on_a_full_nonblocking_pipe() -> None:
    r, w = _nonblocking_full_pipe()
    received: list[int] = []
    reader = _slow_reader(r, received)
    with pytest.raises(BlockingIOError):
        os.write(w, PAYLOAD.encode())
    os.close(w)
    reader.join()


def test_a_waiting_stream_writes_everything() -> None:
    r, w = _nonblocking_full_pipe()
    received: list[int] = []
    reader = _slow_reader(r, received)
    stream = waiting(os.fdopen(w, "w", encoding="utf-8", closefd=False))
    stream.write(PAYLOAD)
    stream.flush()
    os.close(w)
    reader.join()
    full = len(PAYLOAD.encode())
    assert received[0] >= full
