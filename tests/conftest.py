from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from huggorm.testing.environment import pytest_sessionfinish as pytest_sessionfinish

from ekn.nix import evaluator


@pytest.fixture
def test_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    os.environ["EKN_REPO"] = str(repo)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@test"],
        cwd=repo,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "test"],
        cwd=repo,
        check=True,
    )
    subprocess.run(
        ["git", "commit", "--allow-empty", "-q", "-m", "root"],
        cwd=repo,
        check=True,
    )
    return repo


@pytest.fixture(autouse=True)
def _clean_env() -> Iterator[None]:
    yield
    os.environ.pop("EKN_REPO", None)


EASYKUBENIX = Path(__file__).resolve().parent.parent


@pytest.fixture
async def example_flake() -> str:
    """The example flake as a flake URI over a clean store copy of this tree.

    Its easykubenix input is `path:../../../.`, which Nix resolves inside the
    flake's source tree. A plain directory outside a git checkout (a jj
    workspace without `.git`, an unpacked tarball) makes that tree the flake's
    own directory, and the input fails with "path '/flake.nix' does not
    exist" (nixidae#823). `?dir=` over a copy of the whole tree works in every
    layout; the filter keeps the dot-directories out, `.pytest-agent` above
    all, which this run writes to.
    """
    nix = f"""
      builtins.path {{
        name = "easykubenix-source";
        path = {str(EASYKUBENIX)!s};
        filter = path: type:
          let base = baseNameOf path; in
          !(builtins.substring 0 1 base == "." || base == "result" || builtins.substring 0 7 base == "result-" || base == "__pycache__");
      }}
    """
    async with evaluator() as eval_:
        source = await (await eval_.expr(nix)).to_python()
    assert isinstance(source, str)
    return f"path:{source}?dir=docs/examples/example-flake"
