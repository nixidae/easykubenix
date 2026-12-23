{ lib, ... }:
{
  kubernetes.objects.ingress-nginx.Deployment.ingress-nginx-controller = {
    spec.replicas = lib.mkForce 3;
  };
}
