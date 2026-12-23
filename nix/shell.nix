{
  lib,
  mkShell,
  python,
  sphinx,
  myst-parser,
  furo,
  ruff,
  zuban,
  nixfmt,
  sops,
  age,
  jujutsu,
  # This repository's own venv -- see `eknDevEnv` in ../default.nix. One
  # environment holding `ekn`'s whole dependency closure (huggorm, kr8s,
  # argcomplete, pygit2, pydantic, structlog, rich, pyyaml, anyio) together
  # with its own `test` extra, which is what brings pytest.
  #
  # `ekn`'s *source* lives in ../ekn, and pytest reads it from there via
  # `pythonpath` in ../pytest.ini rather than from this venv. What the venv
  # supplies is the dependency closure around it, which a hand-written
  # `python.withPackages` list could not: nixpkgs' Python environments keep
  # only importable modules and so drop an application together with
  # everything it propagates.
  eknDevEnv,
  nixvenv,
  # The `vivarium` CLI, for the `kubeapply` guest test: `ctl`, `monitor`, `run`.
  vivarium,
  # Kubernetes' own CEL, which tests/test_celoracle.py compares ekn with.
  ekn-celoracle,
  # The conformance tests of the CEL specification, for tests/test_celfuzz.py.
  celConformance,
}:
let
  # Sphinx is only a command-line tool here. The docs are hand-written Markdown
  # with no autodoc, so `sphinx-build` does not import `ekn` or anything else
  # from this repository -- it needs no overlap with `eknDevEnv`.
  docsEnv = nixvenv {
    inherit python;
    packages = _: [
      sphinx
      myst-parser
      furo
    ];
    executables = [ "sphinx-build" ];
  };
in
mkShell {
  EKN_CELORACLE = lib.getExe ekn-celoracle;
  EKN_CEL_CONFORMANCE = celConformance;

  # `docsEnv` gives `sphinx-build` alone, so `python3` and pytest come
  # from `eknDevEnv`, which holds `ekn` and huggorm.
  packages = [
    eknDevEnv
    docsEnv
    ruff
    zuban
    # Same version the `nixfmt` gate in ./default.nix runs, because both come
    # from this repository's nixpkgs pin. A formatter that disagrees with its
    # own gate is worse than none, and nixfmt's output does move between
    # releases.
    nixfmt
    # For local key management/testing (age-keygen etc) and manual sops
    # inspection. ../ekn/src/ekn/sops.py shells out to the real `sops` CLI, so
    # the tests that exercise it need one on PATH.
    sops
    age
    # ../ekn/src/ekn/worktree.py runs `jj util snapshot`; its test drives a
    # real colocated repository.
    jujutsu
    vivarium
  ];
}
