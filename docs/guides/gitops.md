# Deploy with GitOps

A GitOps engine such as ArgoCD or Flux applies what is on a Git branch. `ekn`
writes the rendered manifests to that branch.

## Send objects to the branch

A *deployment unit* is a folder on the branch. `ekn.deploymentUnit` puts an
object in one:

```{literalinclude} gitops.nix
:language: nix
```

The `Application` reads the branch and the folder from the configuration, so
the two always agree. The engine must be in the cluster already;
[below](#install-the-engine-with-ekn) is one way.

```console
$ ekn --file deployment.nix diff
$ ekn --file deployment.nix commit --message "Deploy shop"
$ git ls-tree -r --name-only deploy
clusters/production/shop/kustomization.yaml
clusters/production/shop/shop/Deployment/web.yaml
```

`ekn commit` does not touch your working copy. Add `--push` to push the branch.
Each commit holds the output of the whole configuration: it
removes a folder that no unit fills.

An object with no unit is not on the branch. Only `ekn kubeapply` applies it.

`ekn deploy` does the whole release: it validates the manifests, pushes their
store paths to `ekn.cacheTo`, and commits. The store paths go first, because
the engine can sync as soon as the branch moves.

`ekn commit` copies no store paths. When `ekn.assertCached` names caches, which
`ekn.cacheTo` does by default, both commands ask them for each path in the
files. They stop when a cache does not have one, or when no key in
`ekn.assertCachedKeys` signed it. `ekn deploy` first
[asks the cache to sign such a path](apply.md#push-the-store-paths).

Set `deployment.sourceBranch` to also save the source tree of each deploy on a
second branch.

## Go back

```console
$ ekn rollback --deploy-branch deploy --push
$ git log --oneline deploy
92eaba3 rollback: replay f34f1ee onto deploy
c6ae7f2 Deploy shop with a new image
f34f1ee Deploy shop
```

`ekn rollback` commits the older state again. `--steps-back` or `--to` selects
another commit. The command does not evaluate Nix with `--deploy-branch`, so it
also works when the configuration does not evaluate.

(install-the-engine-with-ekn)=
## Install the engine with ekn

The engine cannot install itself. Its CRDs, its own workloads and the first
`Application` must be in the cluster before it can sync anything.

A unit with `modules` is a separate configuration for this. Its objects go to
the unit's folder only. A plain `ekn kubeapply` and `ekn validate` do not see
them:

```console
$ ekn --file deployment.nix kubeapply --target bootstrap
```

The [bootstrap example](../examples.md#bootstrapping-gitops) is complete. The
modules of the unit get the outer configuration as `parent`. Read its settings,
such as `parent.deployment.deployBranch`. Do not read this unit's own objects
in `parent.kubernetes.deploymentUnits`: the evaluation fails with infinite
recursion.

### Hand the objects over

After the bootstrap, the engine takes over the same objects. Two settings of
the unit make that work with ArgoCD:

```nix
deployment.units.bootstrap = {
  path = "bootstrap";
  modules = [ ./bootstrap/argocd.nix ];
  fieldManager = "argocd-controller";
  annotations."argocd.argoproj.io/tracking-id" = ekn.lib.argocdTrackingId {
    app = "argocd";
    namespace = "argocd";
  };
};
```

- **`fieldManager`** is the owner of the *fields*. Server-side apply removes a
  field only when its owner stops setting it. With the name of ArgoCD's
  controller, ArgoCD can remove what the bootstrap set. A second bootstrap
  apply then overwrites ArgoCD's fields and reports no conflict.
- **The annotation** is the owner of the *object*. ArgoCD ignores an object
  with no tracking ID, or with a wrong one, and never deletes it.
  `argocdTrackingId` makes the right value for each object.

`labels` and `annotations` of a unit replace those that the object has. Many
charts set `app.kubernetes.io/instance`, which an engine can also use.

### Give the bootstrap its credentials

Put the credentials in a unit of their own, and make the bootstrap depend on
it:

```nix
deployment.units.bootstrap.dependencies = [ "bootstrap-secrets" ];
```

`--target bootstrap` then applies both. `--target bootstrap-secrets` alone
changes a credential later. `--prune` covers only the unit that you name.
[Secrets](secrets.md) shows how to write the credentials.

## Apply by hand next to an engine

A manual apply and an engine write the same objects, and the last one wins.
`ekn kubeapply --pause-engine` scales the engine to zero, applies, and starts
the engine again. `deployment.engine.pause` names its workloads.

Each object of a unit has the label `ekn.dev/deployment-unit`:

```console
$ kubectl get all --all-namespaces --selector ekn.dev/deployment-unit=shop
```
