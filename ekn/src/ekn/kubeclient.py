"""The kr8s client every ekn command talks to a cluster through, with a request timeout.

`kr8s.asyncio.api()` with no `timeout` builds its httpx client with
`timeout=None`, which turns off the connect, read, write and pool timeouts. A
connection that died silently -- a VIP move, an apiserver restart, a host
firewall dropping the path -- then left `ekn kubeapply` waiting for ever: two
hours in one prune, twenty minutes in one converge sweep (#535).

A watch is unaffected: kr8s passes `timeout=None` on each watch request, which
overrides the client's default for that request only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import kr8s.asyncio

if TYPE_CHECKING:
    from kr8s.asyncio import Api

REQUEST_TIMEOUT: Final = 60.0
"""Seconds: twice an admission webhook's 30 s ceiling, so a slow apiserver that
is still answering never trips it."""


async def api(kubeconfig: str | None = None) -> Api:
    """`kr8s.asyncio.api(kubeconfig=...)` with `REQUEST_TIMEOUT`, which its first `/version` request uses too."""
    return await kr8s.asyncio.api(kubeconfig=kubeconfig, timeout=REQUEST_TIMEOUT)
