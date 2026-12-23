{
  ekn = {
    environment = "production";
    # kubectl get namespace kube-system -o jsonpath='{.metadata.uid}'
    clusterUid = "3b2a1f0e-9d8c-4b7a-8e6f-5d4c3b2a1f0e";
  };

  kubernetes.objects.none.Namespace.shop = { };
  kubernetes.objects.shop.ConfigMap.settings.data.mode = "production";
}
