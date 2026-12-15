# SPDX-License-Identifier: Apache-2.0
"""`ekn kubeapply` builds what the objects it applies name, and nothing else.

`internal.manifestJSONFile` names every object's paths, so building it for a
`--target` apply built the whole instance. On sg1 that derivation was 31.8 MB,
and its build pod realised the closure of everything the manifest names.
"""

from __future__ import annotations

import json
import os
import pathlib
import secrets
import sys
from typing import Any

import anyio
import pytest
from anyio import Path
from test_pre_apply import PROJECT_ROOT

from ekn.eval import Instance, evaluate_kubeapply_config
from ekn.storeplaceholders import has_placeholders

SOURCE = pathlib.Path(__file__).parent.parent / "ekn" / "src"


def _instance(tmp_path: pathlib.Path, token: str) -> pathlib.Path:
    f = tmp_path / "instance.nix"
    f.write_text(f"""
        let
          sources = import {PROJECT_ROOT}/nix/sources.nix;
          pkgs = import sources.nixpkgs {{ }};
        in
        (import {PROJECT_ROOT} {{ }}).lib.easykubenix {{
          inherit pkgs;
          modules = [
            ({{ pkgs, ... }}: {{
              ekn.environment = "easykubenix";
              ekn.cacheTo = "ssh-ng://cache.invalid";
              deployment.deployBranch = "deploy";
              deployment.units.applied.path = "applied";
              deployment.units.other.path = "other";
              kubernetes.objects.default.ConfigMap = {{
                applied = {{
                  ekn.deploymentUnit = "applied";
                  data.path = "${{pkgs.writeText "applied-{token}" "applied"}}";
                }};
                other = {{
                  ekn.deploymentUnit = "other";
                  data.path = "${{pkgs.writeText "other-{token}" "other"}}";
                }};
              }};
            }})
          ];
        }}
    """)
    return f


def _named(objects: list[dict[str, Any]], name: str) -> str:
    """The path the ConfigMap *name* holds."""
    (path,) = (obj["data"]["path"] for obj in objects if obj["metadata"]["name"] == name)
    assert isinstance(path, str)
    return path


async def test_a_targeted_apply_builds_its_unit_alone(tmp_path: pathlib.Path) -> None:
    # A name no store holds yet, so a path that exists was built by this run.
    token = secrets.token_hex(8)

    cfg = await evaluate_kubeapply_config(Instance(_instance(tmp_path, token)), ["applied"], cache=True)

    applied = _named(cfg.objects, "applied")
    assert await Path(applied).exists()
    assert cfg.cache is not None
    assert cfg.cache.cache_paths == [applied]
    other = await evaluate_kubeapply_config(Instance(_instance(tmp_path, token)), ["other"], cache=False)
    assert not await Path(_named(other.objects, "other")).exists()


# A content-addressed output, built by Nix itself (`builtin:buildenv`), so a
# chroot store builds it with nothing copied in. Evaluation leaves a placeholder
# for it, and only its build knows the path.
_FLOATING = """
let sources = import {project}/nix/sources.nix; pkgs = import sources.nixpkgs {{ }}; in
(import {project} {{ }}).lib.easykubenix {{
  inherit pkgs;
  modules = [ {{
    ekn.environment = "easykubenix";
    deployment.deployBranch = "deploy";
    deployment.units.applied.path = "applied";
    kubernetes.objects.default.ConfigMap.floating = {{
      ekn.deploymentUnit = "applied";
      data.path = "${{derivation {{
        name = "floating-{token}"; system = builtins.currentSystem; builder = "builtin:buildenv";
        derivations = ""; manifest = "/dev/null";
        __contentAddressed = true; outputHashMode = "recursive"; outputHashAlgo = "sha256";
      }}}}";
    }};
  }} ];
}}
"""

# A subprocess: Nix reads `NIX_CONFIG` once, at the start. The build goes to a
# chroot store, which a user builds in only without cgroups and build users,
# and without the host's `secret-key-files`: a key only root reads (dynhetz's
# /var/lib/nix-signing/secret.key) fails the build when Nix signs its output.
_READ = f"""
import asyncio, json, sys
sys.path.insert(0, {str(SOURCE)!r})
from ekn.eval import Instance, building_in, evaluate_kubeapply_config

async def main():
    with building_in(sys.argv[2]):
        cfg = await evaluate_kubeapply_config(Instance(sys.argv[1]), ["applied"], cache=sys.argv[3] == "push")
    print(json.dumps(cfg.objects))

asyncio.run(main())
"""


@pytest.mark.parametrize("push", [True, False])
async def test_a_content_addressed_path_arrives_as_its_built_path(tmp_path: pathlib.Path, *, push: bool) -> None:
    """With the push or without it: a read that did not build reads again, building."""
    token = secrets.token_hex(8)
    instance = tmp_path / "instance.nix"
    await Path(instance).write_text(_FLOATING.format(project=PROJECT_ROOT, token=token))
    store = tmp_path / "store"
    env = {
        **os.environ,
        "NIX_CONFIG": "use-cgroups = false\nbuild-users-group =\nsecret-key-files =",
    }

    done = await anyio.run_process(
        [sys.executable, "-c", _READ, str(instance), f"local://?root={store}", "push" if push else "no-push"],
        env=env,
        check=False,
    )

    assert done.returncode == 0, done.stderr.decode()
    objects = json.loads(done.stdout)
    floating = _named(objects, "floating")
    assert floating.startswith("/nix/store/")
    assert floating.endswith(f"-floating-{token}")
    assert not has_placeholders(objects)
    assert await Path(store / floating.removeprefix("/")).exists()
    # Built there and read without its output: on sg1 the copy back was
    # ~22 GB per deploy (nixidae/nixidae#1755).
    assert not await Path(floating).exists(), "the output was copied back from the build store"
