{
  callPackage,
  # A venv with ekn, whose parser the command reference reads, and Sphinx.
  eknDocsEnv,
  # The options pages' JSON. See ../default.nix.
  optionsJson,
}:
callPackage ./shared/sphinx-site.nix { } {
  name = "easykubenix";
  root = ../.;
  pythonEnv = eknDocsEnv;
  inherit optionsJson;
}
