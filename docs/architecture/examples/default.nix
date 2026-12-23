# The examples of the architecture pages, each held to the result that its page
# shows. `nix eval --json --file . examples` throws when one differs. The `helm`
# example renders its chart, so it builds.
{
  sources ? import ../../../nix/sources.nix,
  system ? builtins.currentSystem,
  pkgs ? import sources.nixpkgs {
    inherit system;
    config.allowUnfree = true;
  },
  easykubenix ? (import ../../../default.nix { inherit sources system pkgs; }).lib.easykubenix,
}:
let
  inherit (pkgs) lib;

  objects =
    modules:
    (easykubenix {
      inherit pkgs sources modules;
    }).config.kubernetes.generatedByPath;

  same =
    page: value: expected:
    if value == expected then
      value
    else
      throw ''
        An example of docs/architecture/${page} gives another result.
        expected: ${builtins.toJSON expected}
        value:    ${builtins.toJSON value}
      '';

  # The store path of `hello`, and so the hash of the object, moves with
  # nixpkgs.
  pinned =
    object:
    lib.recursiveUpdate object {
      metadata.annotations."ekn.dev/manifest-hash" = null;
      spec.jobTemplate.spec.template.spec.containers = map (
        container: container // { command = map baseNameOf container.command; }
      ) object.spec.jobTemplate.spec.template.spec.containers;
    };

  replicas =
    modules: (objects modules).ingress-nginx.Deployment.ingress-nginx-controller.spec.replicas;
in
{
  examples =
    (import ./types {
      inherit
        sources
        system
        pkgs
        easykubenix
        ;
    }).examples
    // {
      cluster = same "to-the-cluster.md" (pinned
        (objects [ ./cluster/greeting.nix ]).shop.CronJob.greeting
      ) (pinned (lib.importJSON ./cluster/greeting.json));
      helm =
        same "helm.md"
          (map replicas [
            [ ./helm/ingress.nix ]
            [
              ./helm/ingress.nix
              ./helm/production.nix
            ]
          ])
          [
            2
            3
          ];
    };
}
