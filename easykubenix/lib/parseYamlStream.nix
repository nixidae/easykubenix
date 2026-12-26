# **One reader, and it is go-yaml.** `ekn-yaml2json` (tools/yaml2json) reads
# the stream through `sigs.k8s.io/yaml`, which is the parser Helm renders
# through and the API server decodes with. Kubernetes YAML is that parser and
# not a YAML version: YAML 1.2 reads `0644` as 644, and YAML 1.1 reads
# `1e+06` as a string.
#
# `ekn`'s deprecated `fromYAML11Stream` primop (ekn/src/ekn/nixyaml.py)
# describes the same dialect in PyYAML. It parses in-process, which is
# faster, and it is wrong in six classes -- an unquoted `1:30` comes back as
# 90, an unquoted `n` as the string "n" where Kubernetes reads false, and an
# unquoted date stops the whole stream.
# tools/yaml2json/fuzz.py found them by generating YAML for both readers, and
# nanopynix #307 carries the table.
#
# The cost is a derivation per stream rather than an in-process call. The
# store caches it, and the conversion itself is 16 ms against the 1431 ms the
# Python reader spent starting up.
/**
  Read the YAML documents of a file as a list of values. It leaves out empty
  documents.

  It reads YAML the way Kubernetes does: `0644` is 420, and `1e+06` is a
  number.

  # Inputs

  `src`
  : The file, as a derivation or a path.
*/
{
  lib,
  pkgs,
  yaml2json,
}:
{
  # Derivation, store path, or any value string interpolation accepts,
  # holding the YAML document stream.
  src,
}:
lib.importJSON (
  pkgs.runCommand "yaml2json" { nativeBuildInputs = [ yaml2json ]; } # bash
    ''
      ekn-yaml2json --shape list < ${src} > $out
    ''
)
