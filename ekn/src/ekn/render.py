"""Render an instance's Kubernetes objects to YAML documents: the library half of `ekn render`."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TextIO, cast

from ekn import schemagate
from ekn.errors import EknError
from ekn.eval import evaluate_generated_with_spec
from ekn.gitops import flatten_manifests
from ekn.packageplaceholders import evaluation_mode as package_placeholder_evaluation, warn_unwrapped_packages

if TYPE_CHECKING:
    from collections.abc import Iterable

    from ekn.eval import Instance


class RenderError(EknError):
    """The evaluation did not produce a list of objects, or named an unknown deployment unit."""


@dataclass(frozen=True, slots=True)
class RenderOptions:
    """What `ekn render`'s flags choose. See `ekn render --help`."""

    targets: tuple[str, ...] = ()
    validate: bool = False
    skip_crds: bool = False
    package_placeholders: bool = False


async def render(
    instance: Instance,
    options: RenderOptions = RenderOptions(),  # noqa: B008 -- frozen, so one shared default is safe
    *,
    violations: TextIO = sys.stderr,
) -> list[tuple[str, str]]:
    """The instance's objects as `(namespace/kind/name.yaml, YAML)` pairs, in render order.

    With `options.validate`, every object is checked against its schema first, with no cluster
    and no network; a violation goes to *violations* and raises `schemagate.SchemaCheckError`.
    """
    try:
        with package_placeholder_evaluation(enabled=options.package_placeholders):
            manifests, spec_dir = await evaluate_generated_with_spec(
                instance, with_spec=options.validate, targets=options.targets
            )
    except ValueError as exc:
        raise RenderError(str(exc)) from exc
    if not isinstance(manifests, list):
        raise RenderError(f"expected a list result, got {type(manifests).__name__}")
    if spec_dir is not None:
        await schemagate.check_schemas(
            cast("list[dict[str, Any]]", manifests),
            lambda catalog: schemagate.load_spec(catalog, spec_dir),
            stream=violations,
        )
    if options.package_placeholders:
        warn_unwrapped_packages(
            [
                obj
                for obj in manifests
                if not (options.skip_crds and isinstance(obj, dict) and obj.get("kind") == "CustomResourceDefinition")
            ]
        )
    return flatten_manifests(manifests, skip_crds=options.skip_crds)


def yaml_stream(documents: Iterable[tuple[str, str]]) -> str:
    """*documents* as one YAML stream, each after a `---` line: what `ekn render` prints."""
    return "".join(f"---\n{content}" for _, content in documents)


__all__ = ["RenderError", "RenderOptions", "render", "yaml_stream"]
