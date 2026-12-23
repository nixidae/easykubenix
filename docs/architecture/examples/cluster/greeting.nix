{ lib, pkgs, ... }:
{
  ekn.environment = "production";
  deployment.deployBranch = "deploy";
  deployment.units.shop.path = "clusters/production/shop";

  kubernetes.objects.shop.CronJob.greeting = {
    ekn.deploymentUnit = "shop";
    spec.schedule = "0 8 * * *";
    spec.jobTemplate.spec.template.spec = {
      restartPolicy = "Never";
      containers = [
        {
          name = "hello";
          image = "ghcr.io/example/scratch:1";
          command = [ (lib.getExe pkgs.hello) ];
        }
      ];
    };
  };
}
