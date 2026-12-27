# Check and compare a change

Each command here reads the configuration and changes nothing in a cluster.

| Command | Answers |
| --- | --- |
| `ekn render` | Which objects does the configuration produce? |
| `ekn schema-check` | Does each object fit its schema, the CEL rules of its CRD and the admission policies? |
| `ekn validate` | Does a real API server accept the objects? |
| `ekn diff` | What changes on the GitOps branch? |
| `ekn clusterdiff` | What changes in the live cluster? With `--prune`: what does a prune delete? |

`ekn schema-check` finds a wrong name or type in a second.
[Schema check](../schema-check.md) says what it covers. `ekn validate` starts
a temporary etcd and kube-apiserver on this machine and applies everything to
them. It also finds what only the server knows.

## Leave the CRDs out

CustomResourceDefinitions are long. `--skip-crds` leaves them out of the output
of `ekn render`, `ekn diff` and `ekn clusterdiff`. The objects that use them
stay. `ekn render --validate --skip-crds` still checks every object, and
`ekn clusterdiff --prune --skip-crds` still lists a CRD that a prune would delete.

## Compare without building the packages

A configuration that names Nix packages must evaluate them, and a new package
changes each path. `ekn render --package-placeholders` and
`ekn diff --package-placeholders` use a short fake path for each package that
the configuration marks. [Package references](../package-references.md) shows
how to mark one. `ekn diff --package-placeholders` also ignores the hash in
every other store path.

Do not deploy the output of `ekn render --package-placeholders`: its paths do
not exist.
