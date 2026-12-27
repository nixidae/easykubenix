# Apply to a cluster

`ekn kubeapply` sends the objects to a cluster with server-side apply. It
needs two settings:

```{literalinclude} apply.nix
:language: nix
```

```console
$ ekn --file deployment.nix clusterdiff
$ ekn --file deployment.nix kubeapply
```

`ekn clusterdiff` shows what the apply would change, and changes nothing. For an
object of the kind `Secret` it hides the values of `data` and `stringData`:
`<redacted: changed>` marks a key whose value would change. For another kind from a
[SOPS file](secrets.md#commit-an-encrypted-file) it shows one line, which says whether
the object would be created or change. When no variable of an object with
[`ekn.envSeed`](secrets.md#read-a-variable-at-apply-time) is set, `clusterdiff` does not
compare the object, and one line names the variables. When a change touches a field that
cannot change, such as a Job's `spec.template`, one line names the field and says whether the
apply would delete the object and create it again, or fail.

`ekn clusterdiff --prune` also lists each object that
[`ekn kubeapply --prune`](#delete-what-you-removed) would delete, with the same
`--target`. A deleted CRD or namespace also takes the objects in it. The list
does not name those.

## Name the cluster

`ekn.clusterUid` is the `uid` of the `kube-system` namespace. `ekn kubeapply`,
`clusterdiff`, `schema-check`, `secrets` and `reclaim` refuse to run against
another cluster.
Your kubeconfig can select the wrong cluster, and an apply there would
succeed.

Without the setting, the commands stop with `refusing to act`, and print the line to add:

```text
refusing to act: environment 'demo' does not say which cluster it is for, and the
kubeconfig points at 2f6c1f0e-....

Add this to the configuration:

    ekn.clusterUid = "2f6c1f0e-...";
```

A cluster that you build again has a new `uid`, so change the setting then.
`--i-dont-know-which-cluster-this-is` runs without the setting. It does not
override a wrong one.

## Delete what you removed

`ekn kubeapply` gives each object the label `ekn.dev/environment` with the
value of `ekn.environment`. With `--prune` it then deletes the objects that
have the label and are not in the configuration.

`--prune` keeps an object in these cases:

- The configuration has it.
- Another object owns it (`ownerReferences`).
- It has the annotation `kappy.dev/no-prune`.
- Neither `ekn` nor the `fieldManager` of its unit ever applied it.
  Controllers copy labels from a Service or a Certificate to the objects that
  they make.

Give each configuration its own `ekn.environment`. Two that share a value on
one cluster delete each other's objects. A new value for a deployed
configuration leaves its old objects in the cluster.

## Apply one part

A *deployment unit* is a named group of objects. `--target` selects one or
more, and `--exclude` leaves one or more out:

```console
$ ekn --file deployment.nix kubeapply --target shop --prune
```

`--prune` then covers the named unit only. [GitOps](gitops.md) shows how to
declare units.

## The order

Objects go out in groups, and each group waits for the one before it.
`ekn.resourcePriority` gives each kind a number. The defaults follow Helm:
namespaces, then Secrets and ConfigMaps, then CRDs, then workloads. `ekn` waits
until a CRD is established. A kind that the setting does not name, such as a
custom resource, has the number 1000. Only `APIService` and the admission
webhook configurations go after it.

An operator can install a CRD while the apply runs, and a strict order then
fails. `--converge` applies all objects from one queue and tries again those
that the cluster is not ready for. Two settings on an object help it:

- `ekn.after` names objects that must exist first. Only `--converge` reads it.
- `ekn.probe` describes a dry run that shows when an admission policy is
  active. Later groups wait for it.

## Change a field that cannot change

Kubernetes refuses a change of some fields, such as the `spec.template` of a Job or the
`clusterIP` of a Service. The object must go, and come back with the new value. `ekn` does
that only with your permission, because a delete can lose data:

- `ekn kubeapply --converge --allow-recreate` permits it for every object of the apply.
- The annotation `kappy.dev/recreate: "true"` permits it for one object, and
  `kappy.dev/no-recreate` forbids it for one.

Both need `--converge`: without it, the apply fails at such a change. `ekn` never
does this to a PersistentVolumeClaim, a Secret, a Namespace or a CRD.

(push-the-store-paths)=
## Push the store paths

A pod can mount a Nix store path, for example through
[nixkube](https://nixidae.org/nixkube/). A node cannot build such a path. It
must get it from a cache. Set `ekn.cacheTo` to the cache that the nodes use:

```nix
ekn.cacheTo = "ssh-ng://nix@cache.example.com";
```

`ekn kubeapply` and `ekn deploy` push each store path that a manifest names,
and then ask the cache for the whole closure. They stop when a path is
missing.

A node also needs a signature that it trusts on each path. Set
`ekn.assertCachedKeys` to the `trusted-public-keys` of the nodes. `ekn kubeapply`,
`ekn commit` and `ekn deploy` then refuse a path that none of these keys signed.
Before they refuse, `ekn kubeapply` and `ekn deploy` send the path to the cache
again, and a pynixd with `sign_added_paths` signs what a trusted user sends.
`ekn commit` never sends a path. `ekn deploy` sends none when it pushes none, for
example with `--no-cache-push`.
A pynixd that nixkube installs does not sign by default
(nixidae/nixidae#2098).
[The parts in the cluster](https://nixidae.org/nixkube/architecture/cluster.html)
shows the settings.
