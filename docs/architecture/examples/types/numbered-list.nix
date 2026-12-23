[
  {
    kubernetes.objects.default.Pod.web.spec.containers = [
      {
        name = "app";
        command = [
          "backup"
          "--quiet"
          "/data"
        ];
      }
    ];
  }
  (
    { lib, ... }:
    {
      kubernetes.objects.default.Pod.web.spec.containers = lib.mkNamedList {
        app.command = lib.mkNumberedList {
          "1" = lib.mkForce "--verbose";
        };
      };
    }
  )
]
