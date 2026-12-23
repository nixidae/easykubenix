[
  {
    kubernetes.objects.default.Pod.web.spec.tolerations = [
      {
        key = "dedicated";
        operator = "Exists";
      }
      {
        key = "spot";
        operator = "Exists";
        effect = "NoSchedule";
      }
    ];
  }
  (
    { lib, ... }:
    {
      kubernetes.objects.default.Pod.web.spec.tolerations = lib.mkReplaceWhere {
        # The label. Error messages use it.
        spot-nodes = {
          where = toleration: toleration.key == "spot";
          value.effect = "NoExecute";
        };
      };
    }
  )
]
