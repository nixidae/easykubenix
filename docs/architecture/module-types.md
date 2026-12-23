# How the option types merge Kubernetes objects

A Helm chart gives you a Deployment, and you want another image in one of its
containers. You write that one change in a module, and easykubenix renders one
Deployment with both. This page shows how the two become one, and which helper
to use when a plain definition is not enough.

## What an option type does

You know this if you wrote a NixOS option: an **option** has a name, a **type**
and definitions. A **definition** is a value that a module gives to the option.
Several modules can define the same option.

The type has two jobs. It *checks* each definition, and it *merges* all of them
into one value. `lib.types.int` accepts numbers and stops when two definitions
differ. `lib.types.listOf` joins the lists. So the type decides what "two
modules set the same thing" means.

The NixOS manual explains
[option declarations](https://nixos.org/manual/nixos/stable/#sec-option-declarations)
and [option definitions](https://nixos.org/manual/nixos/stable/#sec-option-definitions).
The Nixpkgs manual lists
[all the types](https://nixos.org/manual/nixpkgs/stable/#sec-functions-library-types).

## The words

- **Object**: a piece of JSON that describes one thing in the cluster, such as a
  Deployment. Its kind, namespace and name identify it.
- **Manifest**: the list of all the objects, which easykubenix renders.
- **Attribute set**: Nix's name for a set of keys with values, a JSON object.
- **Priority**: a number that says which definition wins. `lib.mkForce` is
  stronger than a normal definition, and `lib.mkDefault` is weaker. The manual
  has [the details](https://nixos.org/manual/nixos/stable/#sec-option-definitions-setting-priorities).
- **Marker**: an attribute set with a special key, `_type`. It says how to use
  the value inside. `lib.mkForce` makes one that the module system understands.
  easykubenix adds more, and only its own types understand those.
- **CRD** (CustomResourceDefinition): an object that teaches the cluster a new
  kind.

## Which one to use

| You want to | Use |
| --- | --- |
| Set or add a field | A plain definition |
| Replace a value that another module set | `lib.mkForce` |
| Change or add one entry of a list, where entries have a `name` | [`lib.mkNamedList`](#a-list-by-name-mknamedlist) |
| Change an entry at a position that you know | [`lib.mkNumberedList`](#a-list-by-position-mknumberedlist) |
| Change a flag in `args` | [`lib.mkReplaceList`](#a-list-by-content-mkreplacelist-and-mkreplacewhere) |
| Change an entry that has no `name` | [`lib.mkReplaceWhere`](#a-list-by-content-mkreplacelist-and-mkreplacewhere) |
| Change an object only while the chart still has it | [`lib.mkIfExists`](#only-if-it-exists-mkifexists) |
| Carry a large value that nobody changes | [`lib.mkUntyped`](#a-value-carried-whole-mkuntyped) |
| Name a secret and keep it out of the Nix store | [`ekn.envSeed`](#helpers-that-are-not-types) |
| Name a package and keep a preview fast | [`ekn.lib.packageRef`](#helpers-that-are-not-types) |

## From definitions to one object

```{graphviz} one-object.dot
```

Blue boxes are what modules define, green boxes are easykubenix, and yellow is
the result.

1. **Each definition goes to a place.** The place is
   `kubernetes.objects.<namespace>.<kind>.<name>`. The objects of a chart arrive
   there too, so a chart and your module have equal rights.
   `kubernetes.resources` is another name for the same option.
2. **The place gives defaults.** The kind, the name and the namespace come from
   the three keys, so you do not repeat them. An object without a namespace goes
   under `none`, which is no real namespace. The `apiVersion` comes from the kind.
3. **Known fields go to their options.** `apiVersion`, `kind` and `metadata` have
   options of their own. A number or a boolean in the labels or annotations of
   the object becomes text, because Kubernetes accepts only text there. The labels
   deeper in the object, such as those of a pod template, stay as you write them.
4. **All other fields go to one type.** Fields such as `spec` have no option. The
   module system calls the type for such fields a
   [freeform type](https://nixos.org/manual/nixos/stable/#sec-freeform-modules).
   Here it is the Kubernetes value type, which the next section explains. It
   accepts any field name. [The schema check](../schema-check.md) finds a wrong one.
5. **Functions run on the merged objects.** Generators, transformers and filters
   see plain values. No type runs after them.
6. **The objects become the manifest.** [To the cluster](to-the-cluster.md)
   continues from there.

CRDs from a chart skip the types, because they are large and nobody merges them.

These two modules define one Deployment:

```{literalinclude} examples/types/one-object.nix
:language: nix
```

The result, without the hash that easykubenix adds to each object:

```{literalinclude} examples/types/one-object.json
:language: json
```

Without `lib.mkForce`, the evaluation stops with "conflicting definition values"
and names both files.

## Priorities first, markers second

```{graphviz} type-merge.dot
```

Purple is the module system of Nixpkgs, and red is a failure. The dashed arrows
mean that the work starts again, for each key of an attribute set and for each
entry of a list.

1. **The module system drops and selects definitions.** It removes what is in a
   false `lib.mkIf`. Then it keeps only the definitions with the strongest
   priority. It does this for each field, before it asks the type.
2. **The type looks at what is left.** It takes the first shape that fits *all*
   the definitions: text, list, attribute set, number and so on.
3. **The shape decides the merge.** Equal text and equal numbers agree, and
   different ones conflict. Attribute sets merge key by key. Lists are joined.
4. **A marker changes how a list or a key merges.** The marker is gone from the
   result.

**The order has a consequence.** An easykubenix marker meets only definitions of
its own priority. A normal marker beside a `lib.mkDefault` list never sees the
list, because the module system already removed it. Most surprises on this page
come from this. For example, the second module adds a field to a container of the first:

```{literalinclude} examples/types/named-list-default.nix
:language: nix
```

The image is lost, and there is no error (nixidae/nixidae#2117):

```{literalinclude} examples/types/named-list-default.json
:language: json
```

## The Kubernetes value type

**The problem.** `spec` can hold any JSON, and several modules must be able to
change parts of it. The JSON type of Nixpkgs can merge attribute sets, but it can
only join lists. These two modules both mean the container `app`:

```{literalinclude} examples/types/plain-lists.nix
:language: nix
```

The result has two containers with one name, and Kubernetes refuses it:

```{literalinclude} examples/types/plain-lists.json
:language: json
```

**What it does.** `ekn.lib.kubeValueType` accepts JSON values, and the markers of
the next sections. Without a marker, two plain lists are joined. The type never
guesses that a list has names, because in some Kubernetes lists two entries can
have the same one. You ask for it with a marker. The values of a Helm release
have this type too.

**The trap.** An attribute set is not a short form of a list. When one module
writes `containers = [ … ]` and another writes `containers.app.image = …`, the
evaluation stops: no shape fits both.

(a-list-by-name-mknamedlist)=
## A list by name: `mkNamedList`

**The problem.** You want to change one container and keep the others.

```{literalinclude} examples/types/named-list.nix
:language: nix
```

```{literalinclude} examples/types/named-list.json
:language: json
```

**What it does.** The type turns the plain list into an attribute set with the
names as keys, and merges it with yours. Then it makes a list again. Old entries
keep their place, and a new name goes to the end.

**The traps.**

- Inside an entry the normal rules apply. `app.image` needs `lib.mkForce`,
  because the chart set it too. A field that the chart did not set needs nothing.
- Every entry of the plain list needs a `name`. When a plain list has two entries
  with the same name, only the first stays, with no error
  (nixidae/nixidae#2116).
- It cannot remove an entry. For that, replace the whole list with `lib.mkForce`.

(a-list-by-position-mknumberedlist)=
## A list by position: `mkNumberedList`

**The problem.** The entries are plain text, so they have no name.

```{literalinclude} examples/types/numbered-list.nix
:language: nix
```

```{literalinclude} examples/types/numbered-list.json
:language: json
```

**What it does.** The key is the position, and the first position is `"0"`. The
example uses one marker inside another: the outer one finds the container.

**The traps.**

- A position is not an identity. When the next version of the chart puts a new
  entry in front, your change moves to the wrong entry, with no error. Prefer the
  next two markers for a list that you do not own.
- A position after the end adds an entry, with no error.
- Two plain lists are not joined beside this marker. Their entries at the same
  position conflict.

(a-list-by-content-mkreplacelist-and-mkreplacewhere)=
## A list by content: `mkReplaceList` and `mkReplaceWhere`

**The problem.** You want to change one flag, wherever it is in the list.

```{literalinclude} examples/types/replace-list.nix
:language: nix
```

```{literalinclude} examples/types/replace-list.json
:language: json
```

**What it does.** The key is the start of the entry, and the value takes its
place. It needs no `lib.mkForce`. Exactly one entry must match. When none does,
or two do, the evaluation stops and prints the list. So a chart update cannot
disable your change in silence.

`mkReplaceWhere` does the same for entries that are not text. A function selects
the entry:

```{literalinclude} examples/types/replace-where.nix
:language: nix
```

```{literalinclude} examples/types/replace-where.json
:language: json
```

**The traps.**

- `value` changes the fields that it names and keeps the others. With
  `value = lib.mkForce { … }`, the others are lost.
- A list inside `value` replaces the old list, also when you write it with
  `lib.mkNamedList`. It is not merged with it.

(only-if-it-exists-mkifexists)=
## Only if it exists: `mkIfExists`

**The problem.** A definition creates its place. When a chart stops shipping an
object, your change to it stays, and makes a broken object with only your fields.

```{literalinclude} examples/types/if-exists.nix
:language: nix
```

`cache` does not exist, so nothing makes it:

```{literalinclude} examples/types/if-exists.json
:language: json
```

**What it does.** The type of `kubernetes.objects` divides the definitions of a
key into plain ones and marked ones. A key with only marked ones is left out.
`lib.mkIfExistsAtPath "default.Deployment.web" { … }` puts the marker on each of
the three keys.

**The traps.**

- Put `lib.mkForce` inside the marker. Around it, the evaluation stops with an
  explanation.
- The marker protects only the key that it is on. Put it on the object, not on
  `spec`. A marker on `spec` alone still creates the object.
- A wrong name gives no error. The change does nothing.
- It does not work on `metadata`, on labels and annotations, or on an entry of a
  named list. The evaluation stops, and the message does not name the cause
  (nixidae/nixidae#2118). Put the marker on the object, or on a field inside the
  entry.
- **A default value on the same key is lost.** One module writes
  `replicas = lib.mkDefault 1`, another writes `replicas = lib.mkIfExists 3`:

  ```{literalinclude} examples/types/if-exists-default.nix
  :language: nix
  ```

  The marker has the normal priority, so the module system removes the default
  first. Then no plain definition is left, and the field disappears:

  ```{literalinclude} examples/types/if-exists-default.json
  :language: json
  ```

  On an object, the whole object disappears (nixidae/nixidae#2113). Put the
  marker one level higher, for example on `spec`, and the result has
  `replicas = 3`.

(a-value-carried-whole-mkuntyped)=
## A value carried whole: `mkUntyped`

**The problem.** The type visits every key of a value. A Grafana dashboard has
thousands, and nobody merges it.

```{literalinclude} examples/types/untyped.nix
:language: nix
```

```{literalinclude} examples/types/untyped.json
:language: json
```

**What it does.** The type takes the value as it is and does not look inside.

**The traps.** There is no merge. Two definitions stop the evaluation, also when
they are equal. `lib.mkForce` around the marker replaces the whole value. A marker
or a `lib.mkForce` inside it reaches the manifest as it is, with its `_type` key.
To change such a value, `ekn.lib.nixTransform` runs a function on it in a build.

(helpers-that-are-not-types)=
## Helpers that are not types

Two helpers give a plain value, and every type accepts it.

**`ekn.envSeed`** is for the first secrets of a cluster. Nix must not see a
secret, because every user of the machine can read the Nix store. So the object
holds the name of a variable, and `ekn` puts the value in when it applies the
object.

```{literalinclude} examples/types/env-seed.nix
:language: nix
```

```{literalinclude} examples/types/env-seed.json
:language: json
```

The value is text, so the types and the schema check accept it. `ekn.envSeeded`
adds the annotation by which `ekn` finds the object. Always use both.
`lib.mkIf` goes around `ekn.envSeeded`, not inside it. [Secrets](../guides/secrets.md)
shows the complete task.

**`ekn.lib.packageRef`** gives the package that you name. In the faster preview of
`ekn render --package-placeholders`, it gives a false path instead, so Nix does
not evaluate the package.
[Package references](../package-references.md) has an example.

## Where no type looks

A marker works only where an easykubenix type merges it.

| Where you write it | What happens |
| --- | --- |
| `kubernetes.objects`, also from a chart | Every marker works. |
| The values of a Helm release | Every marker works, between the modules that set values. The defaults of the chart are not there to change. |
| The transformers of a Helm release | They come before the merge, but a marker there *replaces* what the chart wrote. The next table shows the result. |
| `kubernetes.transformers`, `kubernetes.generators` | They come after the merge. Only `mkNamedList` and `mkNumberedList` become lists. Any other marker, `lib.mkForce` included, reaches the manifest with its `_type` key and no error (nixidae/nixidae#2114). |
| `kubernetes.crds` | A list marker or `mkIfExists` stops the evaluation. `mkUntyped` and `lib.mkForce` reach the manifest (nixidae/nixidae#2115). |

A transformer of a release gets the objects of the chart and returns new ones. When
it puts a marker on a field, the old value of that field is gone. This is the
result when no module defines the field too:

| The transformer writes | The field in the result |
| --- | --- |
| `lib.mkNamedList`, `lib.mkNumberedList` | Only your entries. The entries of the chart are lost, with no error. |
| `lib.mkReplaceList`, `lib.mkReplaceWhere` | None: the evaluation stops, because there is no list to change. |
| `lib.mkIfExists` | The field is removed, with no error. |
| `lib.mkUntyped` | Your value. |
| `lib.mkForce` | Your value, and it wins over a plain definition in a module. |

So change plain values with plain Nix in a transformer, and use the markers in a
module.

## Where in the code

The files are in the `easykubenix` directory of the project.

| What | File | Definition |
| --- | --- | --- |
| The place of an object, its defaults and options | `kubernetes.nix` | `options.kubernetes.objects` |
| Labels and annotations become text | `kubernetes.nix` | `labelsAnnotationsType` |
| Generators, transformers, filters | `kubernetes.nix` | `generatedWithEkn` |
| The check of the CRDs | `kubernetes.nix` | `checkedCrds` |
| The Kubernetes value type | `lib/kubeValueType.nix` | `valueType` |
| The merge of a list, with each marker | `lib/kubeValueType.nix` | `namedListOf` |
| The list markers and `mkUntyped` | `lib/default.nix` | `mkNamedList`, `mkNumberedList`, `mkReplaceList`, `mkReplaceWhere`, `mkUntyped` |
| Markers back to lists after a transformer | `lib/default.nix` | `kubeAttrsToLists` |
| `mkIfExists` and the type that reads it | `lib/conditionalAttrsOf.nix` | `mkIfExists`, `conditionalAttrsWith` |
| References to variables | `lib/envSeed.nix` | `envSeed`, `envSeeded` |
| Package references | `lib/packageRef.nix` | |
| A function on an untyped value | `lib/nixTransform.nix` | `transform` |
