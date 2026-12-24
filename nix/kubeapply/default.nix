# `ekn _applyManifest` against a real Kubernetes cluster.
#
#     nix build --file ./checks.nix kubeapply
#
# The validation gate (../../easykubenix/validation.nix) applies the same
# manifests to a bare etcd and kube-apiserver, which answers whether the
# objects are well formed. It cannot answer anything else: there is no
# kubelet, no controller manager, and no apiextensions controller, so a CRD
# never becomes Established, a Deployment never gets a Pod, and a prune
# deletes objects nothing was ever going to act on.
#
# This boots a real single-node kubeadm cluster and applies into it. It runs
# under User-Mode Linux, so the guest is an ordinary process: no KVM, no root
# and no tap device, and the whole test is a derivation that passes or fails.
#
# `ekn` runs *inside* the guest. The guest's store view holds its closure
# and the paths `vivarium.lateClosure` names, so the program and the
# manifests are already there -- nothing is copied in, and nothing is
# fetched. `settings` carries their store paths, which is what makes the
# derivation depend on them.
#
# Deliberately outside `checks.all`. A control plane under UML is minutes of
# CPU, and CI builds `all` on every change; see ../default.nix.
{
  pkgs,
  lib,
  sources,
}:
let
  vivariumSet = import sources.vivarium { inherit pkgs sources; };
  vivarium = vivariumSet.lib;

  # For `workloadImage`, which is the tag the k8s module imports into
  # containerd at boot. A pod may only use it with `imagePullPolicy: Never`.
  images = vivarium.k8sImages;

  manifests = import ./manifests.nix { inherit (images) workloadImage; };

  # One easykubenix evaluation per module set. This repository's own
  # ../../default.nix, so the manifests come out of the same modules a user
  # gets, and `ekn` comes out of the same `ekn/`.
  evals = lib.mapAttrs (
    _name: module:
    (import ../../default.nix { }).lib.easykubenix {
      inherit pkgs sources;
      modules = [ module ];
    }
  ) manifests.modules;

  # `_applyManifest` is handed already-evaluated data rather than re-entering
  # Nix from a store path, so the barrier order arrives as a file. Every
  # generation here leaves `ekn.resourcePriority` at its default, so one file
  # answers for all of them.
  resourcePriorityFile = pkgs.writeText "resource-priority.json" (
    builtins.toJSON evals.gen1.config.ekn.resourcePriority
  );

  # The `unit` set has no objects of its own: they all live in a deployment
  # unit, so `kubernetes.generated` is empty and `manifestJSONFile` with it.
  # Read them where `ekn kubeapply --target` reads them, which is also the
  # only place the `ekn.dev/deployment-unit` label is stamped.
  unitManifestFiles = lib.mapAttrs (
    name: _module:
    pkgs.writeText "${name}-manifest.json" (
      builtins.toJSON evals.${name}.config.kubernetes.deploymentUnits.bootstrap.objects
    )
  ) (lib.getAttrs [ "unit" "unitReduced" ] manifests.modules);

  # What `ekn kubeapply` and `ekn clusterdiff` read of an instance, evaluated
  # here: the guest has no nixpkgs to evaluate the modules with.
  credentialsInstance = pkgs.writeText "credentials-instance.json" (
    builtins.toJSON {
      ekn = { inherit (evals.credentials.config.ekn) environment resourcePriority cacheTo; };
      deployment = { inherit (evals.credentials.config.deployment) fieldManager handAppliedUnits; };
      kubernetes = {
        inherit (evals.credentials.config.kubernetes) generated apiMappings;
        sopsAgeIdentities = [ ];
      };
    }
  );

  # A single control plane. `bring_up` unTaints a one-node cluster, because
  # there is nowhere else to put a Pod.
  #
  # More memory than the three-node test's control plane: this one also runs
  # the workload, and `ekn` itself.
  node = {
    services.vivarium-k8s = {
      enable = true;
      role = "control-plane";
    };
    vivarium = {
      memory = "3072M";
      diskSize = 2048;
      lan = {
        network = "kubeapply";
        address = "10.102.0.1/24";
      };
    };
  };
in
vivarium.mkTest {
  name = "kubeapply";
  vivarium.recipes.kubernetes.enable = true;
  phases.test = {
    script = ./test.py;
    after = [ "boot" ];
  };
  phases.credentials = {
    script = ./credentials.py;
    after = [ "test" ];
  };
  nodes.cp = node;
  defaults =
    { settings, ... }:
    {
      # `ekn` decrypts with the `sops` on PATH.
      environment.systemPackages = [
        pkgs.sops
        pkgs.age
      ];
      vivarium.lateClosure = [
        settings.ekn
        settings.resourcePriority
        settings.credentialsInstance
      ]
      ++ lib.attrValues settings.manifests;
    };
  settings = {
    ekn = lib.getExe' evals.gen1.passthru.ekn "ekn";
    resourcePriority = "${resourcePriorityFile}";
    credentialsInstance = "${credentialsInstance}";
    manifests =
      (lib.mapAttrs (_name: eval: "${eval.manifestJSONFile}") evals)
      // (lib.mapAttrs (_name: file: "${file}") unitManifestFiles);

    inherit (manifests)
      namespace
      otherNamespace
      environment
      otherEnvironment
      unit
      credentialsNamespace
      passwordVariable
      tokenVariable
      probeNamespace
      probeEnvironment
      mutatedLabel
      ;

    inherit (images) workloadImage;
    kubernetesVersion = pkgs.kubernetes.version;
  };
}
