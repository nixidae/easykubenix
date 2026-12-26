{
  callPackage,
  cacert,
  graphviz,
  # A venv with ekn, whose parser the command reference reads, and Sphinx.
  eknDocsEnv,
  # The options pages' JSON. See ../default.nix.
  optionsJson,
}:
callPackage ./shared/sphinx-site.nix { } {
  name = "easykubenix";
  root = ../.;
  # The functions of the library page, read from their doc comments.
  files = [
    ../eval.nix
    ../easykubenix/lib
  ];
  pythonEnv = eknDocsEnv;
  # ekn imports pygit2, which refuses to start with no trust store. The
  # package's setup hook names it.
  tools = [
    cacert
    graphviz
  ];
  inherit optionsJson;
}
