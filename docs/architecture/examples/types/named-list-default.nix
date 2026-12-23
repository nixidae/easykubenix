[
  (
    { lib, ... }:
    {
      kubernetes.objects.default.Pod.web.spec.containers = lib.mkDefault [
        {
          name = "app";
          image = "app:1";
        }
      ];
    }
  )
  (
    { lib, ... }:
    {
      kubernetes.objects.default.Pod.web.spec.containers = lib.mkNamedList {
        app.tty = true;
      };
    }
  )
]
