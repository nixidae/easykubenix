{
  pkgs ? import <nixpkgs> { },
}:
let
  easykubenix =
    (import (builtins.fetchTarball "https://github.com/nixidae/easykubenix/archive/main.tar.gz") {
      inherit pkgs;
    }).lib.easykubenix;
in
easykubenix {
  modules = [
    {
      kubernetes.objects.default.ConfigMap.app-config.data.mode = "production";
    }
  ];
}
