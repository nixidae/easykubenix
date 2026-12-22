{ ekn, ... }:
{
  kubernetes.objects.argocd.Secret.repository = ekn.envSeeded {
    metadata.labels."argocd.argoproj.io/secret-type" = "repository";
    stringData = {
      type = "git";
      url = "https://git.example.com/shop/cluster.git";
      username = "deploy";
      password = ekn.envSeed "ARGOCD_REPO_PASSWORD";
    };
  };
}
