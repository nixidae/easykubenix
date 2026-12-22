{
  deployment.units.names = {
    class = "tf";
    path = "names";
    modules = [
      (
        { ekn, ... }:
        {
          tofu = {
            providers = plugins: [ plugins.hashicorp_random ];
            resource.random_pet.cluster.length = 2;
            output.cluster.value = ekn.lib.tf.ref "random_pet.cluster.id";
          };
        }
      )
    ];
  };
}
