"""Push the store paths a manifest names to each `ekn.cacheTo` destination."""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog
from huggorm.errors import NixError

from ekn.errors import EknError
from ekn.eval import UnrealisedPathsError, push_closure_to_store, realise_attr, ssh_failure_hint

if TYPE_CHECKING:
    from os import PathLike

    from ekn.eval import CacheConfigResult

_log = structlog.get_logger()


class CachePushError(EknError):
    """A path the apply needs did not reach an `ekn.cacheTo` destination."""


async def push_cache_config(cfg: CacheConfigResult, *, allow_failure: bool) -> None:
    """Push `cfg.cache_paths` to every `ekn.cacheTo` destination."""
    if not cfg.cache_to:
        _log.info("ekn.cacheTo is null -- skipping the cache push")
        return
    if not cfg.cache_paths:
        _log.info("the manifests name no store paths -- skipping the cache push")
        return
    _log.info(f"the manifests name {len(cfg.cache_paths)} store path(s)")

    # Every destination, because a path that reached only some of the stores
    # that need it is the case `ekn.cacheTo` accepts a list to avoid.
    for cache_to in cfg.cache_to:
        await _push_one_cache(
            cfg.cache_paths,
            cache_to,
            timeout_sec=cfg.cache_timeout_sec,
            allow_failure=allow_failure,
            accept_new_host_keys=cfg.cache_accept_new_host_keys,
        )


async def push_attr(  # noqa: PLR0913 -- each argument is a separate input of the push
    attr: str,
    to: str,
    *,
    file: str | PathLike[str] | None = None,
    flake: str | None = None,
    substitute_on_destination: bool = True,
    check_sigs: bool = False,
) -> str:
    """Build *attr* of *file* or *flake*, copy its closure to the store *to*, and return its path."""
    path = await realise_attr(file, flake, attr)
    await push_closure_to_store([path], to, substitute_on_destination=substitute_on_destination, check_sigs=check_sigs)
    return path


def _with_ssh_hint(message: str, hint: str | None) -> str:
    return message if hint is None else f"{message}\n{hint}"


async def _push_one_cache(
    cache_paths: list[str],
    cache_to: str,
    *,
    timeout_sec: float | None,
    allow_failure: bool,
    accept_new_host_keys: bool = True,
) -> None:
    """One destination of `ekn.cacheTo`. See `push_cache_config`."""
    if timeout_sec is not None:
        _log.info(f"pushing {len(cache_paths)} path(s) to {cache_to} (up to {timeout_sec:g}s)")

    try:
        await push_closure_to_store(
            cache_paths,
            cache_to,
            timeout_sec=timeout_sec,
            accept_new_host_keys=accept_new_host_keys,
        )
    except UnrealisedPathsError as exc:
        # Not covered by `--cache-allow-failure`. That flag decides what to
        # do about a destination this machine could not reach; this is a
        # configuration that cannot push what the apply needs, and
        # continuing would put the failure on a node an hour later.
        _log.error(str(exc))
        raise CachePushError(str(exc), logged=True) from exc
    except NixError as exc:
        # Before the report, not after: `_report_nix_error` exits, and Nix's
        # own `failed to start SSH connection to '<host>'` is the message
        # this exists to explain. Issue #18.
        detail = _with_ssh_hint(str(exc), await ssh_failure_hint(cache_to))
        if allow_failure:
            _log.warning(f"cache push to {cache_to} failed, continuing anyway (--cache-allow-failure)\n{detail}")
            return
        _log.error(detail)
        raise CachePushError(detail, logged=True) from exc
    except TimeoutError:
        # A timeout is a failure of the push like any other, so
        # `--cache-allow-failure` covers it too. Said with the setting's
        # name, because the reason a deploy stopped here is a number
        # somebody chose and can change.
        reason = _with_ssh_hint(
            f"cache push to {cache_to} did not finish within "
            f"ekn.cacheTimeoutSec ({timeout_sec:g}s). The host may be "
            f"routed but not listening, which ssh waits out in silence.",
            await ssh_failure_hint(cache_to),
        )
        if allow_failure:
            _log.warning(f"{reason} Continuing anyway (--cache-allow-failure).")
            return
        _log.error(reason)
        raise CachePushError(reason, logged=True) from None
    _log.info(f"pushed {len(cache_paths)} path(s) to {cache_to}")
