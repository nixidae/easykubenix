"""Downstream placeholders in an evaluated manifest."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ekn.storeplaceholders import has_placeholders

if TYPE_CHECKING:
    from huggorm.jsonprimop import JsonValue

SERVE = "/" + "1" * 52
WORKER = "/" + "2" * 52
SERVE_PATH = "/nix/store/" + "a" * 32 + "-dynatron-serve"
WORKER_PATH = "/nix/store/" + "b" * 32 + "-textarion-pandoc-worker"


def deployment(serve: str, worker: str) -> JsonValue:
    """The shapes a real one carried: a command, an annotation listing two
    closures, and a JSON list inside an environment value."""
    return {
        "kind": "Deployment",
        "metadata": {"annotations": {"nixkube/pod": f"{serve} {worker}"}},
        "spec": {
            "containers": [
                {
                    "command": [f"{serve}/bin/dynatron-serve"],
                    "env": [{"name": "PANDOC_COMMAND", "value": f'["{worker}/bin/worker"]'}],
                    "replicas": 1,
                }
            ]
        },
    }


class TestTheDetection:
    def test_a_placeholder_is_found(self) -> None:
        assert has_placeholders([deployment(SERVE, WORKER_PATH)])

    def test_a_store_path_hash_is_never_taken_for_a_placeholder(self) -> None:
        """32 characters, not 52, and the rest of the name follows."""
        assert not has_placeholders(deployment(SERVE_PATH, WORKER_PATH))
