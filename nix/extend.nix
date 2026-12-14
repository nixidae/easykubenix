# `extend` (../eval.nix): an instance with more modules is a whole
# instance again, and extends again.
{ pkgs, root }:
let
  inherit (pkgs) lib;
  configMap = name: {
    kubernetes.resources.demo.ConfigMap.${name}.data.from = name;
  };
  once = root.extend { modules = [ (configMap "extend-once") ]; };
  twice = once.extend { modules = [ (configMap "extend-twice") ]; };
  resources = instance: instance.config.kubernetes.resources.demo.ConfigMap or { };
  names =
    instance:
    map (object: object.metadata.name) (
      lib.filter (o: o.kind == "ConfigMap") instance.config.kubernetes.generated
    );
  tests = {
    baselineUnchanged = !(resources root ? extend-once);
    extendAdds = (resources once).extend-once.data.from == "extend-once";
    extendStacks = resources twice ? extend-once && resources twice ? extend-twice;
    extendRenders = lib.elem "extend-twice" (names twice) && !(lib.elem "extend-twice" (names once));
    # What `ekn kubeapply --attr` and a test node read off an instance.
    wholeInstance = lib.all (attr: twice ? ${attr}) [
      "manifestJSONFile"
      "manifestYAMLDir"
      "config"
      "options"
      "passthru"
      "extend"
    ];
    sameCli = twice.passthru.ekn.outPath == root.passthru.ekn.outPath;
  };
in
assert lib.all (result: result) (builtins.attrValues tests);
pkgs.runCommand "easykubenix-check-extend" { results = builtins.toJSON tests; } ''
  printf '%s\n' "$results" > "$out"
''
