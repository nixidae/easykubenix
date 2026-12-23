# A Helm chart becomes objects

You set `helm.releases.<name>` in a module. At the end, the objects of the chart
are ordinary easykubenix objects, and any module can change any field of them.
Only CRDs are an exception. This page follows one number, the count of replicas,
from a module into the chart and out again.
[Use a Helm chart](../guides/helm.md) shows how to do the common tasks.

## The words

- **Helm chart**: a directory of YAML templates with default settings, the
  *values*. Helm fills in the templates and gives objects.
- **Object**: a piece of JSON that describes one thing in the cluster, such as a
  Deployment. Its kind, namespace and name identify it.
- **Release**: one use of a chart, with a name and values. For `helm install` it is
  a record in the cluster. Here it is only an entry in your configuration.
- **CRD** (CustomResourceDefinition): an object that teaches the cluster a new
  kind.
- **Hook**: an object of a chart that Helm runs at an event, such as a Job before
  the installation.
- **Evaluation**: Nix computes the values of a configuration. **Build**: Nix runs
  a program in a closed box and keeps its output in the Nix store.
- **Import from derivation**: an evaluation reads the output of a build. The
  evaluation then waits until the build is done.

## From the chart to the objects

```{graphviz} helm.dot
```

Blue is what you write, green is easykubenix, yellow is data at rest, purple is
another machine, and red is a failure. Everything in this graph happens during
the evaluation. No step talks to a cluster.

The example has two modules. The first one uses a chart:

```{literalinclude} examples/helm/ingress.nix
:language: nix
```

1. **Nix downloads the chart.** `fetchHelm` runs in a build. Such a build has a
   network only because you give the hash of its result. When the result has
   another hash, the build fails. You can also give a directory of your own.
2. **The values become a file.** `values` is an option, so several modules can
   each set a part of it, and the module system merges the parts. The result is
   one JSON file, which Helm reads as YAML:

   ```{literalinclude} examples/helm/values.json
   :language: json
   ```

3. **Helm fills in the templates.** A second build runs `helm template` with the
   chart, the file, the name of the release and its namespace. The build has no
   network and no cluster. So a chart that asks what the cluster supports gets its
   answers from your configuration: `kubeVersion` and `apiVersions`. The default of
   `kubeVersion` is the version of `kubernetes.package`, not of your cluster. The
   number is now in a Deployment:

   ```yaml
   # Source: ingress-nginx/templates/controller-deployment.yaml
   apiVersion: apps/v1
   kind: Deployment
   metadata:
     name: ingress-nginx-controller
     namespace: ingress-nginx
   spec:
     replicas: 2
   ```

4. **The YAML comes back into Nix.** Nix cannot read YAML, so a third build makes
   JSON from it. It uses the YAML library of Kubernetes, because YAML versions do
   not agree on what `0644` or `1e+06` means. Nix reads the JSON, and here the
   evaluation waits for the three builds. The store keeps their results. The
   next evaluation with the same chart, values and Helm builds nothing.
5. **The release's transformers change the list.** The `transformers` of a release
   are functions from its list of objects to a new list. They are the only place
   that sees the output of the chart as one list. When the release has a namespace, easykubenix then adds
   the Namespace object, which a chart does not contain.
6. **Each object goes to its place.** Its namespace, kind and name become the path
   of an option. An object without a namespace goes under `none`, which is not a
   real namespace:

   ```text
   kubernetes.objects.ingress-nginx.Deployment.ingress-nginx-controller
   ```

   CRDs take a shorter way. They go to `kubernetes.crds`, a list that skips the
   merge, because they are very large. Each CRD also tells easykubenix the
   `apiVersion` of its new kind, so you can leave it out when you write such an
   object.
7. **Your module changes the field.** The definition of the chart is a normal one,
   as if you had written `spec.replicas = 2` yourself. A second module that knows
   nothing of the chart's values can replace it. `lib.mkForce` makes a definition
   stronger than the others:

   ```{literalinclude} examples/helm/production.nix
   :language: nix
   ```

   ```console
   $ nix eval --file . config.kubernetes.generatedByPath.ingress-nginx.Deployment.ingress-nginx-controller.spec.replicas
   3
   ```

   Without the second module, the answer is `2`.
8. **The functions of the whole configuration run.** They add, change and remove
   objects, wherever these come from. [From modules to the
   cluster](to-the-cluster.md) continues from there.

## Which definition wins

The chart and your modules have equal rights. The order of the modules does not
decide who wins. It decides only the order of two joined lists. `lib.mkNamedList`
and `lib.mkIfExists` are helpers of easykubenix:

| You write | The result |
| --- | --- |
| A field that the chart does not set | The field is added. |
| Another value for a field that the chart sets | The evaluation stops. |
| The same with `lib.mkForce` | Your value. |
| A list where the chart has a list | Both lists, one after the other. For containers this is almost never what you want. |
| `lib.mkNamedList { controller = { … }; }` for that list | The entry `controller` with your fields. |
| A field of an object that the chart does not have | A new object with only that field. `lib.mkIfExists` prevents it. |

[How the option types merge](module-types.md) explains the rules and all the
helpers.

## What is different from `helm install`

The objects come from the same templates, but no Helm release exists in the
cluster. This has consequences:

| With Helm | Here |
| --- | --- |
| Helm keeps a record of the release. `helm list` shows it, and `helm rollback` uses it. | No record. Git and the labels of `ekn` have that role. |
| The objects are applied in the order of Helm. | The order in the chart is lost. `ekn` sorts by kind, and its default order follows Helm. |
| Helm asks the cluster for its version and its kinds. | Your configuration says it. A template for a kind that you did not name in `apiVersions` can give nothing, with no message. |
| An object without a namespace goes to the namespace of the release. | It gets no namespace. Add one in a transformer of the release. |
| `helm install` installs the `crds` directory of the chart. | Only with `includeCRDs = true`. |
| Hooks run at their event, by weight. | Hooks for a test, a deletion or a rollback are dropped. The others are applied with the other objects. |
| A hook Job is deleted and made again. | The Job has a hash of its `spec` in its name, such as `ingress-nginx-admission-create-731158a3`. A changed Job is a new object. The old one stays until `ekn kubeapply --prune`. |

The name of the Job changes at the end, in step 8. In your module you use the
name from the chart.

## Plain YAML

`importyaml.<name>.src` takes a YAML file, such as the installation file of a
project. The path is the same from step 4 on. Three things differ:

- There are no values and no Helm, so `transformers` and your modules make all the
  changes.
- easykubenix does not add a Namespace.
- `src` is a file in the Nix store. It is not a URL, so fetch the file with
  `pkgs.fetchurl`.

The path sorts the keys and loses the comments. For a file whose keys must keep
their order, such as an encrypted one, use `kubernetes.rawFiles`. Nix does not read
such a file. `ekn` does, and writes it again without the comments.
[Secrets](../guides/secrets.md#commit-an-encrypted-file) has an example.

## When a step fails

A failure stops the evaluation, so nothing reaches the cluster.

| What is wrong | What you see |
| --- | --- |
| The hash of the chart does not match | `hash mismatch in fixed-output derivation`, with the right hash. |
| Two modules give one field two values | `conflicting definition values`, with the name of the option and both files. For the chart, the file is one of easykubenix. |
| The chart refuses the values | The message of Helm, in the log of the build. |
| A value names a Nix package | `files created by builtins.toFile may not reference derivations` (nixidae/nixidae#2130). Set the field on the object, as in step 7. |
| The YAML contains a `kind: List` | `attribute 'metadata' missing` (nixidae/nixidae#2132). Use a transformer that replaces the list by its items. |
| An object has no name, only `generateName` | `attribute 'name' missing`. |
| An object has no `apiVersion`, and its kind is unknown | `No apiMapping for` and the kind. |

Two things do not stop the evaluation, and can surprise you:

- When a chart or a file contains one object two times, the two are merged. Their
  lists are joined, so each entry is there two times (nixidae/nixidae#2131).
- A CRD of a chart is not in `kubernetes.objects`. A change to it there makes a
  second object with the same name and only your fields (nixidae/nixidae#2128). The
  schema check refuses it when it has no `spec`. Change the CRD in a transformer of
  the release.

## Where in the code

The paths start at the top of the easykubenix repository.

| Step | File | Definition |
| --- | --- | --- |
| The options of a release | `easykubenix/helm.nix` | `releases` |
| 1 | `easykubenix/pkgs/fetchHelm.nix` | |
| 2 and 3 | `easykubenix/pkgs/chart2yaml.nix` | `valuesJsonFile` |
| 4: the build, and the read | `easykubenix/lib/parseYamlStream.nix` | |
| 4: the program | `tools/yaml2json` | `readStream` |
| 5: the Namespace | `easykubenix/lib/importHelm.nix` | `appendNamespace` |
| 5 and 6 | `easykubenix/lib/importYaml.nix` | `objects`, `crds`, `resources` |
| 7: the place of an object | `easykubenix/kubernetes.nix` | `options.kubernetes.objects` |
| 8 | `easykubenix/kubernetes.nix` | `generatedWithEkn` |
| 8: hooks | `easykubenix/kubernetes.nix` | `isKeptHook`, `renameHookJob` |
| Plain YAML | `easykubenix/importyaml.nix` | `importyaml` |
