"""Write an instance's manifests to its GitOps branches: the library half of `ekn diff`, `commit`, `deploy` and `rollback`.

Every function here works on the git repository at *repo*, the current
directory by default. None moves a ref until every check before it passed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import anyio
import pygit2
import structlog

from ekn import cachepush, schemagate, storecheck
from ekn.errors import EknError
from ekn.eval import evaluate_deploy_config, evaluate_gitops_manifests, timed_stage
from ekn.git import (
    ConcurrentDeployError,
    commit_manifests,
    diff_manifests,
    finalize_branches,
    prepare_deploy_and_source_commits,
    rollback_branches,
)
from ekn.gitops import GitOpsTargetError, branches as gitops_branches, file_groups as gitops_file_groups
from ekn.packageplaceholders import evaluation_mode as package_placeholder_evaluation
from ekn.tofu import TofuError, file_groups as tofu_file_groups
from ekn.validation import validate, validate_instance

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ekn.eval import GitOpsManifestsResult, Instance
    from ekn.git import PreparedCommits

_log = structlog.get_logger()


class ReleaseError(EknError):
    """A GitOps branch cannot move: nothing routes, a path is not fetchable, git refused."""


@dataclass(frozen=True, slots=True)
class GitOpsFiles:
    """What one release writes: the branch pair and the files, from one evaluation."""

    deploy_branch: str
    #: The paired source branch, or None when the instance has none.
    source_branch: str | None
    #: `(path, content)` pairs: the routed objects, and each `tf` unit's configuration.
    files: list[tuple[str, str]]
    #: `ekn.assertCached`: the substituters a node carries. Empty is off.
    assert_cached: list[str]
    #: `ekn.assertCachedKeys`: the public keys a node trusts. Empty checks no signature.
    assert_cached_keys: list[str] = field(default_factory=list)


def gitops_files(result: GitOpsManifestsResult, *, skip_crds: bool = False) -> GitOpsFiles:
    """The files and branches *result* routes. Raises `ReleaseError` when nothing routes."""
    try:
        files = gitops_file_groups(result, skip_crds=skip_crds)
        # Each `tf` unit's `config.tf.json`, beside the manifests and on the
        # same branch, so an infrastructure change is reviewable as a diff.
        files += tofu_file_groups(result.config.git_ops.tofu_units)
    except (GitOpsTargetError, TofuError, TypeError) as exc:
        raise ReleaseError(f"GitOps routing failed: {exc}") from exc
    if not files:
        # Here rather than in either renderer: a `tf`-only instance routes no
        # Kubernetes object and still has something to commit.
        raise ReleaseError("nothing to commit: no routed Kubernetes objects and no tf units")
    deploy_branch, source_branch = gitops_branches(result)
    ekn = result.config.ekn
    return GitOpsFiles(deploy_branch, source_branch, files, ekn.assert_cached, ekn.assert_cached_keys)


async def resolve(instance: Instance, *, skip_crds: bool = False) -> GitOpsFiles:
    """Evaluate *instance*'s GitOps routing, and `gitops_files` of it."""
    return gitops_files(await evaluate_gitops_manifests(instance), skip_crds=skip_crds)


async def assert_committed_fetchable(
    files: list[tuple[str, str]],
    substituters: list[str],
    trusted_keys: Sequence[str] = (),
    *,
    resign: storecheck.Resign | None = None,
) -> None:
    """Refuse to move a branch naming a store path no node can fetch, or accept.

    **The render being deployed, not the one CI built.** CI proves its own
    render is fetchable; nothing proved this one was, and the two differ the
    moment a pin moves. Reached by hand on nixlab2 one minute before a
    deploy that would have taken pynixd down. Issue #19.

    Over the committed text, so it asks about exactly what a GitOps engine
    will read from the branch -- including a `tf` unit's rendered
    configuration, and excluding a seeded object `ekn commit` withholds.

    The substituters come from the render (`ekn.assertCached`), never from
    this machine: a workstation holding the path in its own store would pass
    a check the cluster still fails. Empty is off. *trusted_keys*
    (`ekn.assertCachedKeys`) also refuses a held path that none of them
    signed. *resign* gets those paths signed first, which writes to the
    cache; without it, this only reads.
    """
    if not substituters:
        return
    paths: set[str] = set()
    for _path, content in files:
        paths |= storecheck.store_paths_in_text(content)
    if not paths:
        return
    with timed_stage("commit: assert every committed store path is fetchable"):
        try:
            await storecheck.assert_fetchable(
                paths, substituters=substituters, trusted_keys=trusted_keys, resign=resign
            )
        except (storecheck.StorePathsUnavailableError, storecheck.NoSubstitutersError) as exc:
            raise ReleaseError(str(exc)) from exc


def default_message(attr: str | None, repo: str = ".") -> str:
    """`ekn: render manifests from ATTR @ HEAD`, with HEAD's short hash or `unknown`."""
    try:
        head_sha = str(pygit2.Repository(repo).head.target)[:7]
    except Exception:
        head_sha = "unknown"
    return f"ekn: render manifests from {attr or 'root'} @ {head_sha}"


async def git_push(remote: str, deploy_branch: str, source_branch: str | None, repo: str = ".") -> None:
    """Push the branch pair to *remote* atomically, so the two never update apart."""
    branches = [deploy_branch] if source_branch is None else [deploy_branch, source_branch]
    _log.info(f"pushing {', '.join(branches)} to {remote}")
    # git's progress belongs on this terminal, and `run_process` pipes both streams unless told otherwise.
    completed = await anyio.run_process(
        ["git", "push", "--atomic", remote, *branches], cwd=repo, stdout=None, stderr=None, check=False
    )
    if completed.returncode != 0:
        msg = f"git push --atomic {remote} {' '.join(branches)} failed (rc={completed.returncode})"
        raise ReleaseError(msg)


async def finalize(  # noqa: PLR0913 -- the release, the message, and the git choices `ekn commit` exposes as flags
    release: GitOpsFiles,
    message: str,
    prepared: PreparedCommits | None = None,
    *,
    push: bool = False,
    remote: str = "origin",
    repo: str = ".",
) -> None:
    """Move the deploy branch (and the source branch, if any) to the release, then push if asked.

    *prepared* comes from `prepare_deploy_and_source_commits`, built before
    the checks that must pass first; without it, prepare and move happen
    back to back.
    """
    try:
        if release.source_branch is None:
            commit_id = commit_manifests(repo, release.deploy_branch, release.files, message)
            _log.info("committed to %s @ %s", release.deploy_branch, commit_id)
        else:
            if prepared is None:
                prepared = prepare_deploy_and_source_commits(
                    repo, release.deploy_branch, release.source_branch, release.files, message
                )
            finalize_branches(repo, release.deploy_branch, release.source_branch, prepared)
            _log.info(
                "committed to %s @ %s (source %s @ %s)",
                release.deploy_branch,
                prepared.deploy_oid,
                release.source_branch,
                prepared.source_oid,
            )
    except ConcurrentDeployError as exc:
        raise ReleaseError(str(exc)) from exc
    except Exception as exc:
        raise ReleaseError(f"commit failed: {exc}") from exc
    if push:
        await git_push(remote, release.deploy_branch, release.source_branch, repo)


async def diff(
    instance: Instance, *, skip_crds: bool = False, package_placeholders: bool = False, repo: str = "."
) -> str | None:
    """What a commit of *instance* would change on its deploy branch, as a diff; None when nothing would."""
    with package_placeholder_evaluation(enabled=package_placeholders):
        release = await resolve(instance, skip_crds=skip_crds)
    try:
        return diff_manifests(
            repo,
            release.deploy_branch,
            release.files,
            skip_crds=skip_crds,
            package_placeholders=package_placeholders,
        )
    except Exception as exc:
        raise ReleaseError(f"diff failed: {exc}") from exc


async def commit(
    instance: Instance, *, message: str | None = None, push: bool = False, remote: str = "origin", repo: str = "."
) -> None:
    """Write *instance*'s manifests to its GitOps branches, once every committed store path is fetchable."""
    release = await resolve(instance)
    await assert_committed_fetchable(release.files, release.assert_cached, release.assert_cached_keys)
    await finalize(release, message or default_message(instance.attr_path, repo), push=push, remote=remote, repo=repo)


@dataclass(frozen=True, slots=True)
class DeployOptions:
    """What `ekn deploy`'s flags choose. See `ekn deploy --help`."""

    verify: bool = True
    cache_push: bool = True
    cache_allow_failure: bool = False
    message: str | None = None
    push: bool = False
    remote: str = "origin"


async def deploy(
    instance: Instance,
    options: DeployOptions = DeployOptions(),  # noqa: B008 -- frozen, so one shared default is safe
    *,
    repo: str = ".",
) -> None:
    """Validate, push the cache, check fetchability, and commit -- from one evaluation (#1130).

    The cache push runs *before* the branch moves: an engine may sync the
    instant it does, and a CSI-mounted store path must already be
    substitutable then. Nothing moves a ref until every step passed.
    """
    evaluation = await evaluate_deploy_config(instance, validate=options.verify, cache=options.cache_push)
    release = gitops_files(evaluation.gitops)
    message = options.message or default_message(instance.attr_path, repo)

    # Prepared before validation: pygit2 only builds loose objects here, so a
    # failed check leaves no trace, and the ref moves in `finalize`.
    prepared: PreparedCommits | None = None
    if release.source_branch is not None:
        with timed_stage("deploy: prepare commits"):
            try:
                prepared = prepare_deploy_and_source_commits(
                    repo, release.deploy_branch, release.source_branch, release.files, message
                )
            except Exception as exc:
                raise ReleaseError(f"commit failed: {exc}") from exc

    if evaluation.validation is not None:
        with timed_stage("deploy: validate (total)"):
            await validate(evaluation.validation)
    if evaluation.tofu_units is not None:
        with timed_stage("deploy: tofu schema check"):
            await schemagate.check_tofu_units(evaluation.tofu_units)
    if not options.cache_push:
        _log.info("--no-cache-push: not pushing to ekn.cacheTo")
    elif evaluation.cache is not None:
        with timed_stage("deploy: cache-push (total, incl. network copy)"):
            await cachepush.push_cache_config(evaluation.cache, allow_failure=options.cache_allow_failure)
    # Getting a path signed writes to the cache, so only a deploy that pushes there does it.
    pushes = options.cache_push and evaluation.cache is not None and evaluation.cache.pushes
    # After the push, so a path this run just published counts.
    await assert_committed_fetchable(
        release.files,
        release.assert_cached,
        release.assert_cached_keys,
        resign=storecheck.resend_unsigned if pushes else None,
    )
    with timed_stage("deploy: commit (total, incl. git push)"):
        await finalize(release, message, prepared, push=options.push, remote=options.remote, repo=repo)


async def rollback(  # noqa: PLR0913 -- one keyword for each thing `ekn rollback` exposes as a flag
    *,
    deploy_branch: str,
    source_branch: str | None = None,
    steps_back: int = 1,
    to: str | None = None,
    push: bool = False,
    remote: str = "origin",
    verify: Instance | None = None,
    repo: str = ".",
) -> PreparedCommits:
    """Replay an older deploy-branch tree as a new commit; never reset or force-push.

    Forward-only. With *verify*, that instance is validated before any ref moves.
    """
    try:
        prepared = rollback_branches(repo, deploy_branch, source_branch, steps_back=steps_back, to=to)
    except (ValueError, TypeError, KeyError) as exc:
        # `revparse_single` raises KeyError, not ValueError, for a spec it cannot resolve.
        raise ReleaseError(f"rollback failed: {exc}") from exc
    if verify is not None:
        await validate_instance(verify)
    try:
        finalize_branches(repo, deploy_branch, source_branch, prepared)
    except ConcurrentDeployError as exc:
        raise ReleaseError(str(exc)) from exc
    _log.info("rolled back %s @ %s", deploy_branch, prepared.deploy_oid)
    if push:
        await git_push(remote, deploy_branch, source_branch, repo)
    return prepared


__all__ = [
    "DeployOptions",
    "GitOpsFiles",
    "ReleaseError",
    "assert_committed_fetchable",
    "commit",
    "default_message",
    "deploy",
    "diff",
    "finalize",
    "git_push",
    "gitops_files",
    "resolve",
    "rollback",
]
