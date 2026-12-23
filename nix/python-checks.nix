{
  lib,
  runCommand,
  eknDevEnv,
  ekn-celoracle,
  # The conformance tests of the CEL specification: cel-python's `features/`.
  celConformance,
  ruff,
  zuban,
}:
let
  src = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ../mypy.ini
      ../ruff.toml
      ../ruff-strict.toml
      ./shared/ruff.toml
      ./shared/ruff-anyio.toml
      ./shared/ruff-strict.toml
      ../ekn/pyproject.toml
      # Every Python file, as `ruff check` in the tree reads them.
      (lib.fileset.fileFilter (file: file.hasExt "py") ../.)
    ];
  };

  check =
    name: script:
    runCommand "easykubenix-check-${name}"
      {
        nativeBuildInputs = [
          eknDevEnv
          ruff
          zuban
        ];
      }
      ''
        cp -r ${src}/. .
        chmod -R u+w .
        export HOME=$TMPDIR
        ${script}
        touch $out
      '';
in
{
  lint = check "lint" "ruff check --no-cache --config ruff-strict.toml";
  format = check "format" "ruff format --check --no-cache";
  types = check "types" "zuban mypy";

  # ekn's CEL against Kubernetes' own, on the ekn that `eknDevEnv` installs.
  cel-oracle =
    runCommand "easykubenix-check-cel-oracle"
      {
        nativeBuildInputs = [ eknDevEnv ];
        EKN_CELORACLE = lib.getExe ekn-celoracle;
        EKN_CEL_CONFORMANCE = celConformance;
        src = lib.fileset.toSource {
          root = ../.;
          fileset = lib.fileset.unions [
            ../pytest.ini
            ../tests/cel
            ../tests/celexpressions.py
            ../tests/celoracle.py
            ../tests/test_celfuzz.py
            ../tests/test_celoracle.py
          ];
        };
      }
      ''
        cp -r $src/. .
        chmod -R u+w .
        export HOME=$TMPDIR
        python3 -m pytest tests/test_celoracle.py tests/test_celfuzz.py
        touch $out
      '';
}
