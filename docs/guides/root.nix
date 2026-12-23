{ config, nixosGenerator, ... }:
{
  # A function from a node to its NixOS system.
  generators.worker = nixosGenerator {
    modules = [
      (
        { node, ... }:
        {
          networking.hostName = node.name;
          boot.isContainer = true;
          system.stateVersion = "26.05";
        }
      )
    ];
  };

  units = {
    names.tofu =
      { ekn, ... }:
      {
        tofu.providers = plugins: [ plugins.hashicorp_random ];
        tofu.resource.random_pet.cluster.length = 2;
        tofu.output.cluster.value = ekn.lib.tf.ref "random_pet.cluster.id";
      };

    cluster.kubernetes =
      { root, ... }:
      {
        ekn.environment = "production";
        kubernetes.objects.default.ConfigMap.nodes.data.units = toString (builtins.attrNames root.units);
      };

    node1.nixos = config.generators.worker { name = "node1"; };
  };
}
