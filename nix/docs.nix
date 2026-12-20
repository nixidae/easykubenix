{
  callPackage,
  nixvenv,
  # The options page's JSON. See ../default.nix.
  optionsJson,
}:
callPackage ./shared/sphinx-site.nix { inherit nixvenv; } {
  name = "easykubenix";
  root = ../.;
  inherit optionsJson;
}
