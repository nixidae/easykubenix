# Use a Helm chart

`helm.releases.<name>` renders a chart and adds its objects to your
configuration. You can then change every field, also one that the chart has no
value for:

```{literalinclude} helm.nix
:language: nix
```

A release with a `namespace` also creates that Namespace. Where a template sets no
namespace, `helm install` uses the one of the release. easykubenix does not: the
object gets none. Set its `metadata.namespace` with an entry in `transformers`.

`fetchHelm` downloads the chart with a fixed hash. A chart in a Git repository
works too: `chart` takes any directory. The evaluation runs `helm template` in a
build and reads the result, so it needs a Nix that can build during an
evaluation (import from derivation). [](../architecture/helm.md) follows a
chart through these steps.

## Change what the chart produces

- Set a field that the chart leaves out, as above.
- Use `lib.mkForce` to replace a field that the chart sets.
- A list of containers or environment variables merges by name with
  `lib.mkNamedList`. [Examples](../examples.md#named-lists) shows the helpers
  for other lists.
- `helm.releases.<name>.transformers` changes the whole list of the chart's
  objects.
- `lib.mkIfExists` changes an object only when the chart still has it.

## Charts with CRDs

Set `includeCRDs = true` to add the CRDs in the chart's `crds` directory. The
objects of such a kind need an `apiVersion`, which
`kubernetes.apiMappings` gives. A CRD from a chart or from `importyaml` sets
its own mapping.

## Hooks

There is no Helm release, so nothing runs a hook at its event.
`kubernetes.helmHooks` handles hook objects like this:

- It drops a hook that has no install or upgrade event, such as a test.
- It adds a hash of the spec to the name of a hook Job. A chart upgrade that
  changes the Job then makes a new Job, and `--prune` deletes the old one.
  The example has two: `ingress-nginx-admission-create-731158a3` is one.

Two differences from Helm stay:

- A `pre-install` hook runs at the same time as the workloads, not before
  them. Weights and delete policies have no effect.
- A hook Job runs again only when its spec changes. A Job with
  `ttlSecondsAfterFinished` runs again on the first apply after Kubernetes
  deletes it.

Set `helm.releases.<name>.noHooks = true` to leave out every hook. ArgoCD runs
the hooks itself, in its sync phases.
