[
  # A chart ships `web`. An older version of it also had `cache`.
  { kubernetes.objects.default.Deployment.web.spec.replicas = 1; }

  (
    { lib, ... }:
    {
      kubernetes.objects.default.Deployment = {
        web = lib.mkIfExists { spec.replicas = lib.mkForce 3; };
        cache = lib.mkIfExists { spec.replicas = lib.mkForce 3; };
      };
    }
  )
]
