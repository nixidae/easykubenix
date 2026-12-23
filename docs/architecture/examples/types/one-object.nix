[
  # One module makes the object.
  {
    kubernetes.objects.default.Deployment.web.spec = {
      replicas = 1;
      selector.matchLabels.app = "web";
    };
  }

  # Another module changes one field and adds another.
  (
    { lib, ... }:
    {
      kubernetes.objects.default.Deployment.web = {
        spec.replicas = lib.mkForce 3;
        metadata.labels.tier = "front";
      };
    }
  )
]
