{
  lib,
  buildGoModule,
}:
buildGoModule {
  pname = "ekn-celoracle";
  version = "0-unstable";
  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.unions [
      ./go.mod
      ./go.sum
      ./main.go
    ];
  };
  vendorHash = "sha256-M5wVWBsNtjPwlvtPdEjAZug7WJtjiYaZty++iZ9max0=";
  # Its tests are ekn's, in tests/test_celoracle.py.
  doCheck = false;
  meta.mainProgram = "ekn-celoracle";
}
