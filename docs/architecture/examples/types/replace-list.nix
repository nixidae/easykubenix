[
  {
    kubernetes.objects.default.Pod.web.spec.containers = [
      {
        name = "app";
        args = [
          "--metrics-addr=0.0.0.0:8443"
          "--leader-elect"
        ];
      }
    ];
  }
  (
    { lib, ... }:
    {
      kubernetes.objects.default.Pod.web.spec.containers = lib.mkNamedList {
        app.args = lib.mkReplaceList {
          "--metrics-addr=" = "--metrics-addr=:9000";
        };
      };
    }
  )
]
