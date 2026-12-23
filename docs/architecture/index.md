# Architecture

These pages explain how easykubenix works inside, for a reader who knows
Kubernetes a little and Nix a little. They follow the data: from the text that
you write to the objects in the cluster.

## What easykubenix is

You describe a cluster in Nix modules, as you describe a machine in NixOS.
easykubenix has two halves:

- **The modules** turn your configuration into Kubernetes objects. They merge
  what you write with what Helm charts and YAML files contain. This half runs
  inside Nix, and no cluster takes part.
- **`ekn`**, the command, does the rest. It reads the objects from Nix, checks
  them, and sends them to a cluster or to a Git branch.

Nothing of easykubenix runs in the cluster. The cluster holds no record of a
"release" either. A label on an object says which unit it came from. After
`ekn kubeapply`, another label says which configuration.

## The words

- **Object**: a piece of JSON that describes one thing in the cluster, such as a
  Deployment. Its kind, namespace and name identify it.
- **API server**: the program of the cluster that accepts, checks and stores the
  objects.
- **CRD** (CustomResourceDefinition): an object that teaches the cluster a new
  kind.
- **Module**: a file that gives values to options. Several modules can define one
  option, and the module system merges the definitions. The NixOS manual has
  [an introduction](https://nixos.org/manual/nixos/stable/#sec-writing-modules).
- **Evaluation**: Nix computes the values of a configuration. **Build**: Nix runs
  a program in a closed box and keeps its output in the Nix store.
- **Store path**: a directory or a file such as `/nix/store/…-hello-2.12`. It
  holds the result of one build or download, and its content never changes.
- **Closure**: a store path together with every store path that it needs to run.
- **Helm chart**: a directory of YAML templates with default settings, the
  *values*. Helm fills in the templates and gives objects.
- **Deployment unit**: a named part of the configuration with one destination: a
  folder on a Git branch, or the target of one apply. It holds objects, or an
  OpenTofu configuration.
- **GitOps engine**: a program in the cluster, such as ArgoCD, that applies what
  is on a Git branch.

## The map

```{graphviz} map.dot
```

Blue is what you write, green is easykubenix, yellow is data at rest, and purple
is another program or machine. A dashed arrow is store paths.

1. **Everything becomes definitions.** The objects of a chart and the objects
   that you write go into the same options. So you can change the fields of a
   chart's objects. [A Helm chart becomes objects](helm.md) follows one value, and
   [How the option types merge](module-types.md) explains the merge.
2. **The result is one list of objects.** It is plain data. The same input always
   gives the same list, so a change is easy to compare.
3. **You choose the way out.** `ekn kubeapply` sends the objects to the cluster
   itself. `ekn deploy` writes them to a Git branch, and an engine in the cluster
   applies them. [From modules to the cluster](to-the-cluster.md) follows both.
4. **The store paths go first.** An object can name a program in the Nix store.
   `ekn` copies it to a cache before the cluster hears of it. A node with
   [nixkube](https://nixidae.org/nixkube/architecture/index.html) then downloads it.
   You name the cache in `ekn.cacheTo`. It has no default, and without it `ekn`
   copies nothing.
5. **OpenTofu has a way of its own.** For a unit with an OpenTofu configuration, the
   result is a file for `tofu`, and `ekn` runs that program. `ekn deploy` also
   writes the file to the branch. [Run OpenTofu](../guides/opentofu.md) shows how.

## What happens when

| When | What happens | Needs a cluster |
| --- | --- | --- |
| Evaluation | Nix reads the modules, merges them, and makes the list. For a chart, it also builds: Helm runs here. | No |
| Check | `ekn` compares the objects with the schemas, or tries them on a temporary API server. | No, but a check can use yours |
| Delivery | `ekn` copies the store paths when `ekn.cacheTo` is set, then applies the objects or moves the branch. | Yes, or a Git repository |

A mistake is cheap when it stops the evaluation, and expensive when a pod finds
it. So easykubenix stops as early as it can.

## The pages

```{toctree}
:maxdepth: 1

helm
module-types
to-the-cluster
```

## Where in the code

The paths start at the top of the easykubenix repository.

| Part | File | Definition |
| --- | --- | --- |
| The entry point: which modules belong to a configuration | `eval.nix` | `mkInstance`, `baseModules` |
| The objects and their pipeline | `easykubenix/kubernetes.nix` | `generatedWithEkn` |
| Charts | `easykubenix/helm.nix` | `releases` |
| Units | `easykubenix/gitops.nix` | `deployment` |
| OpenTofu units | `easykubenix/tofu.nix` | `configFile` |
| One configuration for several clusters and hosts | `easykubenix/root.nix` | `units` |
| The commands | `ekn/src/ekn/cli.py` | `Ekn` |
| The reader of the configuration | `ekn/src/ekn/eval.py` | `evaluate_kubeapply_config` |
| The apply engine, a project of its own | [kappy](https://nixidae.org/kappy/) | |
