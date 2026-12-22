# Getting started

easykubenix writes Kubernetes objects as NixOS-style modules. The function
is `lib.easykubenix`, and the command-line tool is `packages.ekn`.

## Write a deployment

Put this in `deployment.nix`. Pass your own `pkgs`, so that easykubenix uses
your package set:

```{literalinclude} getting-started/deployment.nix
:language: nix
```

`kubernetes.objects` takes the namespace, then the kind, then the name. An
object under the namespace `none` gets no namespace. Use it for a kind that has
none, such as `Namespace`.

## Render and check it

Get `ekn`, then render the objects as YAML:

```console
$ nix shell --file https://github.com/nixidae/easykubenix/archive/main.tar.gz packages.ekn
$ ekn --file deployment.nix render
```

The first `nix shell` compiles what `ekn` depends on, and that takes a while. The
[binary cache](https://nixidae.org/repo/cache.html) has the largest part,
huggorm. Your machine builds the rest.

Check each object against the schemas of the pinned Kubernetes version. The
check reaches no cluster and no network:

```console
$ ekn --file deployment.nix schema-check --offline
```

## Apply it

`ekn` applies only to a cluster that the deployment names. Add an environment
to the module, then run the apply:

```nix
ekn.environment = "dev";
```

```console
$ ekn --file deployment.nix kubeapply
```

The first run refuses, and prints the `ekn.clusterUid` line for the cluster
that the kubeconfig selects. Add that line to the module and run the apply
again.

## Next steps

- {doc}`guides/apply`: delete what you removed, and apply one part.
- {doc}`guides/helm`: use a chart and change what it produces.
- {doc}`guides/gitops`: write the manifests to a branch for ArgoCD or Flux.
- {doc}`examples`: list helpers, generators and other modules.
- {doc}`command` and {doc}`options`: every command and option.
