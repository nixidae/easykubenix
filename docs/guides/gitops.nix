{ config, ... }:
{
  deployment = {
    enable = true;
    deployBranch = "deploy";
    units.shop.path = "clusters/production/shop";
  };

  kubernetes.objects.shop.Deployment.web = {
    ekn.deploymentUnit = "shop";
    spec = {
      replicas = 2;
      selector.matchLabels.app = "web";
      template = {
        metadata.labels.app = "web";
        spec.containers = [
          {
            name = "web";
            image = "nginx:1.29";
          }
        ];
      };
    };
  };

  # What ArgoCD syncs: the branch and the folder that `ekn commit` writes.
  kubernetes.apiMappings.Application = "argoproj.io/v1alpha1";
  kubernetes.objects.argocd.Application.shop.spec = {
    project = "default";
    source = {
      repoURL = "https://github.com/example/cluster.git";
      targetRevision = config.deployment.deployBranch;
      inherit (config.deployment.units.shop) path;
    };
    destination.server = "https://kubernetes.default.svc";
    syncPolicy.automated.prune = true;
  };
}
