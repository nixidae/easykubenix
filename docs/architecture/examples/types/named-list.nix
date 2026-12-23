[
  # A chart gives a plain list.
  {
    kubernetes.objects.default.Pod.web.spec.containers = [
      {
        name = "proxy";
        image = "proxy:1";
      }
      {
        name = "app";
        image = "app:1";
      }
    ];
  }

  # Your module changes one container and adds one.
  (
    { lib, ... }:
    {
      kubernetes.objects.default.Pod.web.spec.containers = lib.mkNamedList {
        app.image = lib.mkForce "app:2";
        logger.image = "logger:1";
      };
    }
  )
]
