[
  (
    { lib, ... }:
    {
      kubernetes.objects.default.Deployment.web.spec = {
        paused = false;
        replicas = lib.mkDefault 1;
      };
    }
  )
  (
    { lib, ... }:
    {
      kubernetes.objects.default.Deployment.web.spec.replicas = lib.mkIfExists 3;
    }
  )
]
