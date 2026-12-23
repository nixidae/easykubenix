# easykubenix's outputs, in the schema of nixidae/nixidae#1103. The evaluation
# of a configuration is `lib.easykubenix`, in ./eval.nix.
{
  sources ? import ./nix/sources.nix,
  system ? builtins.currentSystem,
  pkgs ? import sources.nixpkgs {
    inherit system;
    config.allowUnfree = true;
    overlays = [ (import ./nix/shared/nix-master.nix sources.nix-master) ];
  },
  nixLane ? "latest",
}:
let
  easykubenix =
    args:
    import ./eval.nix (
      {
        inherit
          sources
          system
          pkgs
          nixLane
          ;
      }
      // args
    );
  demo = easykubenix { };

  # The options of an empty configuration, every module easykubenix declares,
  # for the options page.
  optionsJson =
    pkgs.lib.mapAttrs
      (
        _: class:
        import ./nix/shared/options-json.nix { inherit pkgs sources; } {
          source = "easykubenix";
          options = ''(self.lib.easykubenix { class = "${class}"; modules = [ ]; }).options'';
          inherit system;
        }
      )
      {
        default = "kubernetes";
        tofu = "tf";
        root = "root";
      };
  outputs = import ./nix { inherit sources system pkgs; };
in
{
  packages = {
    inherit (demo.passthru) ekn;
    default = demo.passthru.ekn;
  };
  lib = {
    inherit easykubenix;
    # `ekn.lib.packageRef`, with `enabled` chosen by the caller.
    packageRef = import ./easykubenix/lib/packageRef.nix;
  };
  nixosModules = { };
  easykubenixModules = { };
  inherit (outputs) checks shell;
  docs.default = pkgs.python3Packages.callPackage ./nix/docs.nix {
    inherit (demo.passthru) eknDocsEnv;
    inherit optionsJson;
    # The program: `graphviz` in this scope is the Python library.
    inherit (pkgs) graphviz;
  };
  ciTestWorkflows.tests = import ./ci/workflows/tests.nix;

  # Not public: the names may change without notice.
  internal = outputs // {
    inherit (demo.passthru)
      lanes
      eknDevEnv
      nixvenv
      huggorm-bindings
      ;
  };
}
