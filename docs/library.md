# Library

The functions that a module of yours can call. A module gets `lib` and `ekn` as
arguments:

```nix
{ lib, ekn, pkgs, ... }:
{
  # ...
}
```

| To do this | Use |
| --- | --- |
| Change part of a value that another module sets | `lib.mkNamedList`, `lib.mkNumberedList`, `lib.mkReplaceList`, `lib.mkReplaceWhere` |
| Change an object only when it exists | `lib.mkIfExists`, `lib.mkIfExistsAtPath` |
| Carry or change a large value | `lib.mkUntyped`, `ekn.lib.nixTransform` |
| Import a chart or a YAML file in a module | `ekn.lib.importHelm`, `ekn.lib.importYaml` |
| Give the cluster its first secrets | `ekn.envSeed`, `ekn.envSeeded`: see [](guides/secrets.md) |
| Preview without the packages | `ekn.lib.packageRef`: see [](package-references.md) |
| Let ArgoCD own an object that you apply | `ekn.lib.argocdTrackingId` |
| Write OpenTofu configuration | `ekn.lib.tf`, `tofuRegistry` |
| Declare an option that holds Kubernetes data | `ekn.lib.kubeValueType`, `lib.conditionalAttrsOf` |

The markers, from `lib.mkNamedList` to `lib.mkIfExistsAtPath`, work where an
easykubenix type merges them: in `kubernetes.objects` and in the values of a Helm
release. [](architecture/module-types.md) shows each one with its result.

```{nix-functions} ../easykubenix/lib/default.nix
:names: mkNamedList mkNumberedList mkReplaceList mkReplaceWhere mkUntyped
:prefix: lib.
```

```{nix-functions} ../easykubenix/lib/conditionalAttrsOf.nix
:names: mkIfExists mkIfExistsAtPath
:prefix: lib.
```

```{nix-functions} ../eval.nix
:names: mkDefaults
:prefix: ekn.
```

```{nix-functions} ../easykubenix/lib/importHelm.nix
:function: ekn.lib.importHelm
```

```{nix-functions} ../easykubenix/lib/importYaml.nix
:function: ekn.lib.importYaml
```

```{nix-functions} ../easykubenix/lib/parseYamlStream.nix
:function: ekn.lib.parseYAMLStream
```

```{nix-functions} ../easykubenix/lib/serialiseYaml.nix
:function: ekn.lib.toYAML
```

```{nix-functions} ../easykubenix/lib/nixTransform.nix
:function: ekn.lib.nixTransform
```

```{nix-functions} ../easykubenix/lib/default.nix
:names: walkWithPath hashAttrs
:prefix: lib.
```

```{nix-functions} ../easykubenix/lib/envSeed.nix
:names: envSeed envSeeded
:prefix: ekn.
```

```{nix-functions} ../easykubenix/lib/packageRef.nix
:function: ekn.lib.packageRef
```

```{nix-functions} ../easykubenix/lib/argocdTrackingId.nix
:function: ekn.lib.argocdTrackingId
```

```{nix-functions} ../eval.nix
:names: ref escape unitsAnnotation
:prefix: ekn.lib.tf.
```

```{nix-functions} ../easykubenix/lib/tofuRegistry.nix
:function: tofuRegistry
```

```{nix-functions} ../easykubenix/lib/kubeValueType.nix
:function: ekn.lib.kubeValueType
```

```{nix-functions} ../easykubenix/lib/conditionalAttrsOf.nix
:names: conditionalAttrsOf
:prefix: lib.
```
