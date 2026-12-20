{
  callPackage,
  nixvenv,
  # The Nix file the option page evaluates. See ../default.nix.
  optionsExpr,
  # The packages that evaluate it.
  packages,
}:
callPackage ./shared/sphinx-site.nix { inherit nixvenv; } {
  name = "easykubenix";
  root = ../.;
  inherit optionsExpr packages;
}
