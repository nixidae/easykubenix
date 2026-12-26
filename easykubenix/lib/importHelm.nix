# A producer in front of `importYaml`, and nothing more. Every argument that
# is not about rendering is passed straight through, so the two paths cannot
# grow different downstreams.
/**
  Render a Helm chart to configuration, to put into a module with
  `lib.mkMerge`.

  `helm.releases` does the same through options. Use this function when a
  module makes a release from its own arguments.

  # Inputs

  `chart`
  : The chart, as a derivation or a path. `pkgs.fetchHelm` downloads one from
    a repository.

  `name`
  : The name of the release, `.Release.Name` in the templates.

  `namespace` (default: none)
  : `.Release.Namespace` in the templates. The result also has this
    Namespace as an object. An object whose template sets no namespace does
    not get this one: easykubenix handles it as an object with no namespace.
    Set it in `transformers`.

  `values` (default `{ }`)
  : The values of the chart.

  `kubeVersion` (default: the version that Helm assumes)
  : The Kubernetes version to render for.

  `apiVersions` (default: none)
  : The API versions that `.Capabilities.APIVersions.Has` finds, as a list.

  `includeCRDs` (default `false`)
  : Render the `crds/` directory of the chart too.

  `noHooks` (default `false`)
  : Leave the Helm hooks out.

  `transformers` and `crdSplit`
  : The same as for `ekn.lib.importYaml`.

  `helmPackage` (default: Helm of the package set)
  : The Helm that renders the chart.

  # Example

  ```nix
  config = lib.mkMerge [
    (ekn.lib.importHelm {
      chart = pkgs.fetchHelm {
        repo = "https://argoproj.github.io/argo-helm";
        chart = "argo-cd";
        version = "9.0.0";
        sha256 = lib.fakeHash;
      };
      name = "argo-cd";
      namespace = "argocd";
    })
  ];
  ```
*/
{
  lib,
  pkgs,
  importYaml,
}:
{
  # The chart itself: a derivation or path. Use `pkgs.fetchHelm` for one from
  # a repository.
  chart,
  # Helm release name. `.Release.Name` in the templates.
  name,
  # `.Release.Namespace` in the templates, and `--namespace`.
  #
  # This does NOT put a namespace on an object whose template omits one --
  # `helm install` does not rewrite the manifest either, it lets the API
  # server default it. easykubenix groups by `metadata.namespace` instead, so
  # such an object is treated as cluster-scoped. Pass a `transformers` entry
  # to default it; the namespace is in scope at the call site because you
  # supplied it here.
  namespace ? null,
  values ? { },
  kubeVersion ? null,
  includeCRDs ? false,
  noHooks ? false,
  apiVersions ? null,
  # Passed through untouched. See importYaml.nix.
  transformers ? [ ],
  crdSplit ? true,
  # The Helm binary that renders the chart. Null takes the one in the package
  # set; `helm.releases` passes `helm.package` so that option keeps working.
  helmPackage ? null,
}:
let
  chart2yaml =
    if helmPackage == null then
      pkgs.chart2yaml
    else
      pkgs.chart2yaml.override { kubernetes-helm = helmPackage; };

  rendered = chart2yaml {
    inherit
      chart
      name
      namespace
      values
      kubeVersion
      includeCRDs
      noHooks
      apiVersions
      ;
  };

  # The release's own namespace, created alongside its objects. `helm install
  # --create-namespace` does this; a rendered template never contains it.
  #
  # Appended as a trailing transformer rather than merged into the result, for
  # two reasons. It keeps this function's return a plain config fragment,
  # identical in shape to `importYaml`'s, so a caller can read
  # `.kubernetes.resources` off either. And it puts the Namespace through the
  # same grouping as everything else, which is what files it under `none` --
  # a Namespace has no `metadata.namespace` of its own.
  #
  # Trailing, so a caller's own transformers do not see it. It is this
  # function's bookkeeping, not part of what the chart rendered.
  appendNamespace =
    objects:
    objects
    ++ [
      {
        apiVersion = "v1";
        kind = "Namespace";
        metadata.name = namespace;
      }
    ];

  imported = importYaml {
    src = rendered;
    inherit crdSplit;
    transformers = transformers ++ lib.optional (namespace != null) appendNamespace;
  };
in
imported
