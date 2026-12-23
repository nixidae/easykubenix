[
  (
    { lib, ... }:
    {
      kubernetes.apiMappings.GrafanaDashboard = "grafana.integreatly.org/v1beta1";
      kubernetes.objects.default.GrafanaDashboard.traffic.spec.model = lib.mkUntyped {
        title = "Traffic";
        panels = [ { id = 1; } ];
      };
    }
  )
]
