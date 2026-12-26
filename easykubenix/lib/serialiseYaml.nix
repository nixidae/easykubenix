# `ekn` registers the primop (`register_yaml_primops` in
# ekn/src/ekn/nixyaml.py). Without it, this runs ekn's hidden `_jsonToYAML`
# command, which calls the same `ekn.nixyaml.to_yaml`, so both paths give the
# same bytes.
#
# On the fallback path the value round-trips through `builtins.toJSON`, so it
# must be JSON-representable, and any string context is materialised into the
# derivation's input file rather than carried through to the returned string.
/**
  Write a value as YAML text, as `builtins.toYAML` does.

  `builtins.toYAML` exists only when `ekn` evaluates. This function works
  with each Nix.
*/
{
  lib,
  pkgs,
  eknPackage,
}:
value:
if builtins ? toYAML then
  builtins.toYAML value
else
  builtins.readFile (
    pkgs.runCommand "toYAML"
      {
        nativeBuildInputs = [ eknPackage ];
        json = builtins.toJSON value;
        # Keep large documents out of the process environment.
        passAsFile = [ "json" ];
      } # bash
      ''
        ekn _jsonToYAML < "$jsonPath" > $out
      ''
  )
