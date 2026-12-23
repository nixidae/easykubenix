# One configuration for clusters, hosts and OpenTofu

An environment is often more than one cluster: machines, OpenTofu, and the
objects in the cluster. A *root* holds all of them, so that they can read each
other's values. Evaluate it with `class = "root"`:

```nix
easykubenix {
  class = "root";
  modules = [ ./root.nix ];
}
```

This is `root.nix`:

```{literalinclude} root.nix
:language: nix
```

Each unit is one configuration of one kind:

| Unit | Holds | Applied by |
| --- | --- | --- |
| `units.<name>.kubernetes` | easykubenix modules | `ekn kubeapply` |
| `units.<name>.tofu` | [OpenTofu](opentofu.md) modules | `ekn tofu apply --target <name>` |
| `units.<name>.nixos` | a NixOS system | your own tools |

The modules of a unit get the whole environment as the `root` argument.

```console
$ ekn --file environment.nix render
$ ekn --file environment.nix tofu plan --target names
$ nix build --file environment.nix config.deployment.nixosUnits.node1.toplevel
```

The Kubernetes commands take the root's one Kubernetes unit. With several,
name one with `--attr config.units.<name>.kubernetes`.

## Generators

`generators.<name>` is a function that something else calls. `nixosGenerator`
makes one from NixOS modules. It takes `{ name, labels, system }` and returns
the NixOS system for that node. The modules get `node` and `root`.

A nixkube
[NixOSRollout](https://nixidae.org/nixkube/) calls such a function for each
node of a cluster: `deployment.toplevels.<name>` is the attribute that it
reads.

The [root options](../options-root.md) list every setting.
