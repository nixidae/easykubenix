"""`ekn.kubeclient`: a request to an apiserver that went silent ends (#535)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import anyio
import anyio.abc
import kr8s.asyncio
import pytest
from kr8s._exceptions import APITimeoutError

from ekn import kubeclient

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from anyio.abc import SocketStream


@pytest.fixture
async def silent_apiserver(tmp_path: Path) -> AsyncIterator[str]:
    """A kubeconfig whose server accepts the connection and never answers: a dead VIP behind a live socket."""

    async def hold(stream: SocketStream) -> None:
        async with stream:
            await anyio.sleep_forever()

    listener = await anyio.create_tcp_listener(local_host="127.0.0.1")
    port = listener.extra(anyio.abc.SocketAttribute.local_port)
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.write_text(
        "apiVersion: v1\nkind: Config\ncurrent-context: c\n"
        f"clusters: [{{name: c, cluster: {{server: 'http://127.0.0.1:{port}'}}}}]\n"
        "users: [{name: u, user: {token: t}}]\n"
        "contexts: [{name: c, context: {cluster: c, user: u}}]\n"
    )
    async with anyio.create_task_group() as tg:
        tg.start_soon(listener.serve, hold, None)
        yield str(kubeconfig)
        tg.cancel_scope.cancel()


async def test_kr8s_alone_waits_for_ever(silent_apiserver: str) -> None:
    with anyio.move_on_after(2) as scope:
        api = await kr8s.asyncio.api(kubeconfig=silent_apiserver)
        await api.version()
    assert scope.cancelled_caught


async def test_the_ekn_client_times_out(silent_apiserver: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kubeclient, "REQUEST_TIMEOUT", 0.5)
    # The factory's own `/version` request is the first to time out.
    with anyio.fail_after(5), pytest.raises(APITimeoutError):
        await kubeclient.api(kubeconfig=silent_apiserver)
