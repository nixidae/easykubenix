# The v2 merge protocol asks a type for its own head error instead of
# throwing from inside `merge`. This is nixpkgs' own shape, copied because
# `lib.types` does not export it.
{ lib }:
check: definitions:
if lib.all (definition: check definition.value) definitions then
  null
else
  {
    message = "Definition values: ${
      lib.options.showDefs (lib.filter (definition: !check definition.value) definitions)
    }";
  }
