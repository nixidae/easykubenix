[
  {
    kubernetes.objects.default.Pod.web.spec.containers = [
      {
        name = "app";
        image = "app:1";
      }
    ];
  }
  {
    kubernetes.objects.default.Pod.web.spec.containers = [
      {
        name = "app";
        image = "app:2";
      }
    ];
  }
]
