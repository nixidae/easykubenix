{ lib, pkgs, ... }:
{
  helm.releases.ingress-nginx = {
    chart = pkgs.fetchHelm {
      repo = "https://kubernetes.github.io/ingress-nginx";
      chart = "ingress-nginx";
      version = "4.12.1";
      sha256 = "sha256-GEzgtcwJ+lZ9ymCDey54bD7BZkCpXoDcIQU0MjzAxcA=";
    };
    namespace = "ingress-nginx";
    values.controller.replicaCount = 2;
  };

  kubernetes.objects.none.Namespace.ingress-nginx = { };

  # The chart has no value for this field.
  kubernetes.objects.ingress-nginx.Deployment.ingress-nginx-controller = {
    spec.template.spec.containers = lib.mkNamedList {
      controller.terminationMessagePolicy = "FallbackToLogsOnError";
    };
  };
}
