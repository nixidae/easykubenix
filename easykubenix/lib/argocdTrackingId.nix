# argo-cd's util/argo/resource_tracking.go, `BuildAppInstanceValue`. ArgoCD
# records a cluster-scoped object under the destination namespace. In
# easykubenix such an object is declared under `none`, and it is the one case
# that never gets a `metadata.namespace`.
#
# ArgoCD calls constructing these by hand "not an officially supported
# feature", and recommends to let ArgoCD manage resources via GitOps. A
# bootstrap target cannot do that for the objects that make GitOps possible.
/**
  The value of the `argocd.argoproj.io/tracking-id` annotation of an object.

  ArgoCD uses this annotation to know which Application owns an object. The
  value holds the identity of the object:
  `<application>:<group>/<kind>:<namespace>/<name>`. So each object needs its
  own value, and a wrong one gives no error: ArgoCD then ignores the object.

  The result is `null` for a CustomResourceDefinition, because ArgoCD puts no
  such annotation on one.

  # Inputs

  `app`
  : The name of the ArgoCD Application that owns the object.

  `namespace`
  : The `spec.destination.namespace` of the Application. An object with no
    namespace gets this one in the value.

  # Example

  ```nix
  gitOps.targets.bootstrap.annotations."argocd.argoproj.io/tracking-id" =
    ekn.lib.argocdTrackingId {
      app = "argocd";
      namespace = "argocd";
    };
  ```
*/
{ lib }:
{
  # ArgoCD Application name that should own the object.
  app,
  # The Application's `spec.destination.namespace`.
  namespace,
}:
object:
let
  # `apiVersion` is "group/version", or bare "v1" for the core group -- whose
  # group is the empty string, which is what ArgoCD writes there too.
  parts = lib.splitString "/" object.apiVersion;
  group = if lib.length parts == 1 then "" else lib.head parts;
in
# ArgoCD never puts a tracking annotation on a CRD -- its repo-server skips
# them when it stamps rendered manifests (`!kube.IsCRD(target)` in
# reposerver/repository/repository.go), and `Normalize` skips them again on the
# live side. Stamping one ourselves would therefore be a field ArgoCD's desired
# state never contains while the live object does: a diff on every single sync,
# permanently OutOfSync, on exactly the objects a bootstrap target is most
# likely to be applying. `null` means "no entry", so this declines instead.
#
# `IsCRD` is group+kind, not kind alone, so a CRD *named* CustomResourceDefinition
# in some other group is not one.
if group == "apiextensions.k8s.io" && object.kind == "CustomResourceDefinition" then
  null
else
  "${app}:${group}/${object.kind}:${object.metadata.namespace or namespace}/${object.metadata.name}"
