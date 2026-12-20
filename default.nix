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
  # for the options page. nix/shared/options-expr.nix.
  optionsExpr = import ./nix/shared/options-expr.nix { inherit pkgs sources; } {
    source = "easykubenix";
    options = "(self.lib.easykubenix { modules = [ ]; }).options";
    inherit system;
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
    inherit (demo.passthru) nixvenv;
    inherit optionsExpr;
    # huggorm, which evaluates `optionsExpr`, from the lane `ekn` runs on.
    packages = [
      demo.passthru.huggorm-bindings
      demo.passthru.huggorm-generated
      demo.passthru.huggorm
    ];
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
