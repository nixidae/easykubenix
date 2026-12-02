{
  lib,
  runCommand,
  eknDevEnv,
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
}
