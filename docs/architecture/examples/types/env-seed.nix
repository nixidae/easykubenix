[
  (
    { ekn, ... }:
    {
      kubernetes.objects.argocd.Secret.repository = ekn.envSeeded {
        stringData.password = ekn.envSeed "REPO_PASSWORD";
      };
    }
  )
]
