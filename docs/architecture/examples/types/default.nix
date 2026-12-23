# The examples of ../../module-types.md, each held to the result that the page
# shows. `nix eval --json --file . examples` returns `{ value, expected }` for
# each one, and throws when the two differ.
#
# `<name>.nix` is the list of modules, `<name>.json` the result.
{
  sources ? import ../../../../nix/sources.nix,
  system ? builtins.currentSystem,
  pkgs ? import sources.nixpkgs {
    inherit system;
    config.allowUnfree = true;
  },
  easykubenix ? (import ../../../../default.nix { inherit sources system pkgs; }).lib.easykubenix,
}:
let
  inherit (pkgs) lib;

  # The part of the manifest that the page shows, below the namespace.
  shown = {
    env-seed = [
      "argocd"
      "Secret"
      "repository"
    ];
    if-exists = [
      "default"
      "Deployment"
    ];
    if-exists-default = [
      "default"
      "Deployment"
      "web"
      "spec"
    ];
    named-list = containers;
    named-list-default = containers;
    numbered-list = containers;
    one-object = [
      "default"
      "Deployment"
      "web"
    ];
    plain-lists = containers;
    replace-list = containers;
    replace-where = [
      "default"
      "Pod"
      "web"
      "spec"
      "tolerations"
    ];
    untyped = [
      "default"
      "GrafanaDashboard"
      "traffic"
      "spec"
    ];
  };
  containers = [
    "default"
    "Pod"
    "web"
    "spec"
    "containers"
  ];

  # The page explains no hash, and each change of an example gives a new one.
  withoutHash =
    object:
    let
      annotations = removeAttrs (object.metadata.annotations or { }) [ "ekn.dev/manifest-hash" ];
    in
    object
    // {
      metadata =
        removeAttrs object.metadata [ "annotations" ]
        // lib.optionalAttrs (annotations != { }) { inherit annotations; };
    };

  # From the manifest and not from `generatedByPath`: that option resolves a
  # `mkForce` which the manifest still holds.
  # `internal.manifestJSON` holds the seeded objects too.
  objects =
    name:
    let
      manifest =
        builtins.fromJSON
          (easykubenix {
            inherit pkgs sources;
            modules = import (./. + "/${name}.nix");
          }).config.internal.manifestJSON;
    in
    lib.foldl' (
      tree: object:
      lib.recursiveUpdate tree {
        ${object.metadata.namespace}.${object.kind}.${object.metadata.name} = withoutHash object;
      }
    ) { } manifest.items;

  example =
    name: path:
    let
      value = lib.attrByPath path null (objects name);
      expected = lib.importJSON (./. + "/${name}.json");
    in
    if value == expected then
      { inherit value expected; }
    else
      throw ''
        The example ${name} of docs/architecture/module-types.md gives another result.
        expected: ${builtins.toJSON expected}
        value:    ${builtins.toJSON value}
      '';
in
{
  examples = lib.mapAttrs example shown;
}
