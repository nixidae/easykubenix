# Run OpenTofu

A deployment unit can hold an OpenTofu configuration instead of Kubernetes
objects:

```{literalinclude} opentofu.nix
:language: nix
```

```console
$ ekn --file deployment.nix tofu plan --target names
$ ekn --file deployment.nix tofu apply --target names
$ ekn --file deployment.nix tofu output --target names cluster
wondrous-terrapin
```

The [OpenTofu options](../options-tofu.md) are the blocks of an OpenTofu file:
`tofu.resource`, `tofu.data`, `tofu.provider` and so on. A unit's
`dependencies` run first, each with its own state.

## Keep the state secret

**Add `.ekn/` to your `.gitignore` before the first run.** `ekn tofu` works in
`.ekn/tofu/<name>`. A unit with no backend keeps its state there. OpenTofu
state holds passwords and keys as plain text. Set a backend in
`tofu.terraform.backend` to keep the state elsewhere.

**Destroy the infrastructure before you delete the unit.** `ekn tofu destroy`
needs the unit in the configuration. When you remove the unit first, the
infrastructure stays and nothing manages it.

## Choose the providers

Nix provides the providers, so `tofu init` needs no network. `tofu.providers`
gets the providers of nixpkgs, as in the example. The `tofuRegistry` argument
has every provider and version of the OpenTofu registry:

```nix
{ lib, tofuRegistry, ... }:
{
  tofu.providers = _: [
    tofuRegistry.hashicorp.kubernetes.latest
    (tofuRegistry.keycloak.keycloak.latestWhere (v: lib.versionOlder v "6.0.0"))
    tofuRegistry.siderolabs.talos."0.12.0-beta.0"
  ];
}
```

- `latest` and `latestWhere` never select a prerelease. Name the version to
  get one.
- The first use downloads the registry index, about 580 MB unpacked.
- The index comes from the `opentofu-registry` input of easykubenix. Newer
  providers arrive when you update easykubenix.

easykubenix writes `required_providers` from this list. An entry that you write
yourself in `tofu.terraform.required_providers` replaces all of them
(nixidae/nixidae#2074), so write each provider there.

`ekn commit` writes each unit's `config.tf.json` and `providers.json` to the
branch. `providers.json` has the version that each provider resolved to. Read
its diff: `latest` can bring a new major version. A commit applies nothing, and
neither does `ekn rollback`.

## Write an expression

OpenTofu reads `${...}` in each string as an expression. Two helpers say which
one you mean:

```nix
tofu.output.name.value = ekn.lib.tf.ref "random_pet.cluster.id";
tofu.resource.local_file.script.content = ekn.lib.tf.escape script;
```

`ref` writes an expression. `escape` keeps a `${` that belongs to the text,
such as one in a shell script.

## Use an output for an apply

The configuration cannot read an output: Nix would then depend on what an
earlier apply did. `ekn` passes it at apply time. A unit that builds a cluster
can give the kubeconfig for the next step:

```console
$ ekn --file deployment.nix tofu apply --target infra
$ ekn --file deployment.nix kubeapply --target apps --kubeconfig-from-tofu infra:kubeconfig
```

This needs access to the state of the unit. Where other people own the
infrastructure, use a normal kubeconfig.
