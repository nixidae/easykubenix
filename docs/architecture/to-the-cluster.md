# From modules to the cluster

You change a module, and you want the change in the cluster. Nix makes one list
of objects from all your modules. Then `ekn` checks the list and delivers it: to
the cluster with `ekn kubeapply`, or to a Git branch with `ekn deploy`. This page
follows both ways, and says where each one can stop.
[Apply to a cluster](../guides/apply.md) and
[Deploy with GitOps](../guides/gitops.md) show how to use them.

Two settings change what happens, and both are empty by default:

- **`ekn.cacheTo`** names the caches that get your store paths. Without it, `ekn`
  copies nothing, and does not check that a node can download the paths. The
  command succeeds, but a pod whose path is in no cache does not start.
- **`ekn.clusterUid`** names the cluster. Without it, `ekn kubeapply` refuses to
  run, and prints the line to add.

## The words

- **Object**: a piece of JSON that describes one thing in the cluster, such as a
  Deployment. Its kind, namespace and name identify it.
- **API server**: the program of the cluster that accepts, checks and stores the
  objects.
- **Evaluation**: Nix computes the values of a configuration. **Build**: Nix runs
  a program in a closed box and keeps its output in the Nix store.
- **Store path**: a directory or a file such as `/nix/store/…-hello-2.12`. It
  holds the result of one build or download, and its content never changes.
- **Closure**: a store path together with every store path that it needs to run.
- **Cache**: a server with store paths that are already built.
- **Deployment unit**: a named part of the configuration with one destination: a
  folder on a Git branch, or the target of one apply.
- **GitOps engine**: a program in the cluster, such as ArgoCD, that applies what
  is on a Git branch.
- **Server-side apply**: `ekn` sends the fields that it wants, and the API server
  merges them into the object. The server records the name of the sender, the
  *field manager*, as the owner of these fields.

## From the modules to the list

This part runs in Nix. It is the same for every command.

This module defines one object. Its command is a program from Nix:

```{literalinclude} examples/cluster/greeting.nix
:language: nix
```

It becomes this object:

```{literalinclude} examples/cluster/greeting.json
:language: json
```

Before Nix gives the list, it runs the checks of the configuration. easykubenix
and your modules can state conditions, such as "this unit exists". A false one
stops the evaluation.

1. **The modules merge.** Your definitions and the objects of
   [charts](helm.md) become one value for each object.
   [How the option types merge](module-types.md) explains this step.
2. **The functions of the configuration run**, in this order: generators add
   objects, transformers change objects, and filters remove objects. Then the
   hooks of charts are removed or get a new name. The CRDs of a chart join the
   list after this step.
3. **The object gets the label of its unit.** `ekn.deploymentUnit` is only for
   easykubenix. It becomes the label `ekn.dev/deployment-unit`, and the field
   `ekn` is removed.
4. **Each object gets a hash of its content**, in an annotation. With it,
   `ekn kubeapply --assume-unchanged` can skip an object that the cluster already
   has. An object that is encrypted, or that has a variable for a secret, gets no
   hash, because a hash helps somebody to guess the secret.

The result is text. The path of `hello` is in it, but nothing has built `hello`
yet. Nix only knows how to build it.

A unit can have `modules` of its own. It is then a complete second configuration,
for example for the GitOps engine itself. `ekn kubeapply` sees its objects only with
`--target`. `ekn validate` and `ekn schema-check` never see them.

## `ekn kubeapply`: straight to the cluster

```{graphviz} apply.dot
```

Blue is you, green is `ekn`, yellow is data at rest, purple is another program,
and red is a check that refuses. A dashed arrow is data that a step reads or
writes. A build or a copy that fails also stops `ekn`.

1. **Evaluate and build.** `ekn` contains Nix and evaluates the file itself. With
   `--target`, it takes the objects of the named units and of the units that they
   depend on. It then builds every store path that the objects name.
2. **Copy the store paths.** `ekn` searches the text of the objects for store paths.
   It copies each one with its closure to the caches in `ekn.cacheTo`. This is
   first because a node cannot build a path that a pod names. It can only download it.
3. **Is this the right cluster?** `ekn` reads the identity of the cluster that your
   kubeconfig selects, and compares it with `ekn.clusterUid`. No flag can override
   a wrong cluster.
4. **Check the objects.** The API server publishes a schema for each of its kinds,
   and the CRDs in the list bring theirs. `ekn` checks the objects against them,
   against the CEL rules of these CRDs, and against the admission policies: rules of
   the cluster about what it accepts. A kind without a schema gets a warning and no check.
   [Schema check](../schema-check.md) says what this finds.
5. **Put the secrets in.** The configuration contains no secret. An object holds
   the name of a variable, or encrypted values. `ekn` reads the variable or
   decrypts the values, in memory. [Secrets](../guides/secrets.md) shows both ways.
6. **Can a node get every path?** `ekn` asks the caches in `ekn.assertCached` for
   each path and its closure. By default, these are the caches of step 2. A
   missing path would be a pod that does not start, some minutes later.
7. **Apply in groups.** `ekn` sorts the objects by kind: namespaces come early, then
   configuration, CRDs, workloads and custom resources. Admission webhooks are
   last. Each object gets the label `ekn.dev/environment`, with the name of the
   configuration from `ekn.environment`. A group starts when the API server has
   accepted the one before it. For a CRD, `ekn` waits up to 60 seconds until the
   API server knows the new kind. It does not wait for pods.
8. **Delete what is gone**, only with `--prune`. `ekn` lists the objects with its
   label, and deletes those that this apply did not send. With `--target`, it looks
   only at the named units. The cluster has no list of what `ekn` applied: the
   labels and the field manager on each object say it.
   [kappy](https://nixidae.org/kappy/how-an-apply-works.html), the engine behind
   the last two steps, has the exact rules.

Until step 5, `ekn` only reads from the cluster. In step 5 it can make the key
that decrypts the secrets, when the cluster has none.

## `ekn deploy`: through a Git branch

```{graphviz} gitops.dot
```

1. **Evaluate, and write the files.** Only what is in a unit takes this way. Each
   object becomes a file, here `clusters/production/shop/shop/CronJob/greeting.yaml`.
   Each folder also gets a list of its files, for the engine. An object with a
   variable for a secret cannot go to a unit: the evaluation stops. When the
   `modules` of a unit make such an object, `ekn` leaves it out and prints a warning.
2. **Try the objects.** `ekn` starts an API server and its database, etcd, on this
   machine, and applies the objects to them. The real API server code then says
   whether it accepts them. There are no nodes, so no pod starts. The schema check
   follows.
3. **Copy the store paths** to the caches, as `ekn kubeapply` does.
4. **Can a node get every path?** `ekn` asks the caches for the paths in the files.
   When a cache has a path that no key in `ekn.assertCachedKeys` signed, `ekn` sends
   the path again, so that the cache can sign it, and then asks again. A deploy that
   copies nothing in step 3 also sends nothing here.
5. **Move the branch.** The new commit contains the files of this evaluation and
   nothing else, so an old file disappears. Your working copy does not change. The
   branch moves last: an engine can apply it immediately.
6. **The engine applies the branch.** `ekn` has no part in it. With `--push`, `ekn`
   sent the branch to the remote repository, where the engine reads it. The
   objects have no `ekn.dev/environment` label, so a later `ekn kubeapply --prune`
   does not delete them.

`ekn commit` does steps 1, 4 and 5 only. It copies no store path, so it refuses a
commit when no cache in `ekn.assertCached` has one of them, or when one of them has no
signature that the nodes trust.

A unit with `modules` of its own is written to the branch, but steps 2 and 3 do not
include it. When only such a unit names a store path, and no cache has it, step 4
stops the deploy (nixidae/nixidae#2129). `ekn kubeapply --target` with the name of
the unit copies its paths.

## Which command reads what

| Command | Reads | Changes |
| --- | --- | --- |
| `ekn render` | the list, or a unit | nothing |
| `ekn schema-check` | the list, and the schemas of the cluster; public schemas when no cluster answers | nothing |
| `ekn validate` | the list | nothing; it uses a temporary API server |
| `ekn diff` | the units, and the branch | nothing |
| `ekn clusterdiff` | the list or a unit, and the cluster | nothing |
| `ekn kubeapply` | the list or some units | the caches, the cluster |
| `ekn commit` | the units | the branch |
| `ekn deploy` | the units and the list | the caches, the branch |
| `ekn tofu apply` | an OpenTofu unit | the infrastructure, and the state of OpenTofu |

`ekn clusterdiff` asks as the field manager that `ekn kubeapply` uses for each
unit, and with the same `ekn.dev/environment` label. With `--prune`, the code that
selects what `ekn kubeapply --prune` deletes also selects what it lists.

An OpenTofu unit has no objects and no labels. The state of OpenTofu is the memory of
what exists. [Run OpenTofu](../guides/opentofu.md) follows that way.

## When a step fails

| What is wrong | What you see | What has changed |
| --- | --- | --- |
| Two modules conflict, or a condition is false | The error of Nix | Nothing |
| A package does not build | The error of Nix, and `--print-build-logs` with `ekn deploy` | Nothing |
| A cache does not answer | The copy stops, by default after ten minutes for each cache. With `--cache-allow-failure`, `ekn` goes on to the check of the paths. That one stops when it asks the same cache and no other has them. | Perhaps some paths in a cache |
| The configuration names no cluster, or another one | `refusing to act`, with the identity of the cluster | The caches |
| An object breaks its schema | `schema check failed`, with each field | The caches |
| A variable for a new secret is not set | The missing variables of the first unit that has some | The caches |
| You change one credential of a secret, and `ekn` cannot read another one of it from the cluster | `cannot preserve a sibling credential`, with the variable to set | The caches |
| No cache has a path | `are on no substituter`, with the paths | The caches |
| The API server refuses an object | `apply failed`, with its answer | The cluster has the objects before it. With several units and `--prune`, the units before it are complete, deletions included. |
| Another deploy in this repository moved the branch | `concurrent deploy detected`, when `deployment.sourceBranch` is set | The caches |
| The remote branch has commits that yours does not | `git push --atomic` and `failed` | The caches, and your local branch |

You can run the same command again after each of these, except the last. There, bring
your local branch level with the remote one first. An apply of an object that is
already the same changes nothing. It takes back a field that somebody changed by hand.

When an operator installs CRDs during the apply, the strict order of the groups
stops the apply. `ekn kubeapply --converge` tries such objects again, and names in the
end the ones that never worked. It deletes nothing when one is left.

## Where in the code

The paths start at the top of the easykubenix repository. "Apply" is a step of
`ekn kubeapply`, and "Deploy" is a step of `ekn deploy`.

| Step | File | Definition |
| --- | --- | --- |
| The list, its functions and labels | `easykubenix/kubernetes.nix` | `generatedWithEkn`, `stampRouted`, `finalise` |
| The hash | `easykubenix/lib/manifestHash.nix` | `stampManifestHash` |
| Units, and units with modules | `easykubenix/gitops.nix` | `units` |
| The order of the kinds | `easykubenix/ekn.nix` | `helmInstallOrder` |
| Apply, all steps in order | `ekn/src/ekn/kubeapply.py` | `kubeapply`, `apply_groups` |
| Apply 1 | `ekn/src/ekn/eval.py` | `evaluate_kubeapply_config` |
| Apply 2, Deploy 3 | `ekn/src/ekn/cachepush.py` | `push_cache_config` |
| Apply 3 | `ekn/src/ekn/clusterfence.py` | `require` |
| Apply 4 | `ekn/src/ekn/schemagate.py` | `check_schemas_live` |
| Apply 5 | `ekn/src/ekn/seeds.py`, `ekn/src/ekn/sops.py` | `resolve`, `maybe_decrypt` |
| Apply 6, Deploy 4 | `ekn/src/ekn/storecheck.py` | `assert_fetchable` |
| Apply 7 and 8 | `ekn/src/ekn/engine.py`, and kappy | `apply_and_prune` |
| Deploy, all steps in order | `ekn/src/ekn/release.py` | `deploy` |
| Deploy 1 | `ekn/src/ekn/gitops.py` | `file_groups` |
| Deploy 2 | `ekn/src/ekn/validation.py` | `validate`, `EphemeralControlPlane` |
| Deploy 5 | `ekn/src/ekn/git.py` | `finalize_branches`, `commit_manifests` |
