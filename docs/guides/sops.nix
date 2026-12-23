{
  deployment.units.shop.path = "clusters/production/shop";

  kubernetes.rawFiles = [
    {
      path = ./database.sops.json;
      deploymentUnit = "shop";
    }
  ];
}
