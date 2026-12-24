# What the integration test applies, as easykubenix module sets.
#
# Four evaluations of this repository's own modules, so the thing under test
# is `kubernetes.generated` -> `internal.manifestJSONFile` -> `_applyManifest`
# -> a real API server. Hand-written JSON would test the last arrow only.
#
# Three generations of one configuration, plus two sets that no prune of
# those three may touch:
#
#   gen1    everything, plus three objects the next generation drops
#   gen2    gen1 without them, so the apply has to prune exactly those three
#   gen3    gen2 without its last WidgetPart, which is the documented
#           prune gap -- see `apply_and_prune`'s docstring
#   other   a second environment in a namespace of its own
#   unit    a deployment unit of the *same* environment, separated from the
#           three above only by its `ekn.dev/deployment-unit` label
#
# `WidgetPart` is deliberate. Its singular carries a hyphen, so it is the
# multus shape that `kappy.apply.discover` exists for: kr8s' own
# `async_lookup_kind` lowercases the Kind and matches that against the
# plural, the Kind, the singular and the short names, and
# `widgetpart` is none of `widget-parts`, `WidgetPart` or `widget-part`.
# kappy/tests/test_apply.py describes that against a double. This describes it
# against apiextensions.
{
  workloadImage,
}:
let
  namespace = "ekn-kubeapply";
  otherNamespace = "ekn-kubeapply-other";

  group = "ekn.example.com";
  apiVersion = "${group}/v1";

  # `kubernetes.crds` and not `kubernetes.objects`: a CRD is already a
  # complete object, and that option skips the per-leaf value checking an
  # OpenAPI schema makes expensive. See kubernetes.nix.
  widgetPartCrd = {
    apiVersion = "apiextensions.k8s.io/v1";
    kind = "CustomResourceDefinition";
    metadata.name = "widget-parts.${group}";
    spec = {
      inherit group;
      scope = "Namespaced";
      names = {
        plural = "widget-parts";
        singular = "widget-part";
        kind = "WidgetPart";
        listKind = "WidgetPartList";
      };
      versions = [
        {
          name = "v1";
          served = true;
          storage = true;
          schema.openAPIV3Schema = {
            type = "object";
            properties.spec = {
              type = "object";
              properties.size.type = "integer";
            };
          };
        }
      ];
    };
  };

  # The kind is served by the CRD above and by nothing in
  # `apiResources/v1.33.json`, so this configuration has to say what its
  # apiVersion is. That is what `apiMappings` is for.
  widgetPartMapping = {
    kubernetes.apiMappings.WidgetPart = apiVersion;
  };

  # What every generation carries: the Namespace first, the CRD before
  # anything of its kind, and the WidgetParts last at
  # DEFAULT_BARRIER_PRIORITY.
  common = {
    imports = [ widgetPartMapping ];

    ekn.environment = "kubeapply";

    kubernetes.crds = [ widgetPartCrd ];

    kubernetes.objects = {
      none.Namespace.${namespace} = { };
      none.ClusterRole.ekn-kubeapply-kept.rules = [ ];

      ${namespace} = {
        ConfigMap.settings.data.greeting = "hello";

        # A workload, so the apply is answered by a kubelet and not only by
        # etcd. `imagePullPolicy: Never` because there is no registry behind
        # `workloadImage`; modules/k8s.nix imports it into containerd at boot.
        Deployment.probe.spec = {
          replicas = 1;
          selector.matchLabels.app = "probe";
          template = {
            metadata.labels.app = "probe";
            spec.containers = [
              {
                name = "probe";
                image = workloadImage;
                imagePullPolicy = "Never";
                command = [
                  "/bin/sleep"
                  "3600"
                ];
              }
            ];
          };
        };
      };
    };
  };
  # A configuration whose objects all live in one deployment unit. Same
  # environment and same namespace as the three generations above -- only the
  # rendered `ekn.dev/deployment-unit` label separates them, which is the
  # whole point. Its objects are read from `kubernetes.deploymentUnits` (see
  # ./default.nix), because that is where the unit label is stamped.
  unitWith = objects: {
    ekn.environment = "kubeapply";
    deployment.enable = true;
    deployment.deployBranch = "deploy";
    deployment.units.bootstrap.modules = [ { kubernetes.objects.${namespace} = objects; } ];
  };

  # A MutatingAdmissionPolicy that labels each Deployment created in
  # `probeNamespace`, and a Deployment after it. The API server loads the
  # policy asynchronously, so only the binding's probe keeps the Deployment
  # from going out before the policy acts (nixidae/nixidae#1175).
  # `expected` is what the probe waits for; a value the policy never sets
  # makes a probe that never passes.
  probeNamespace = "ekn-kubeapply-probe";
  mutatedLabel = "ekn.example.com/mutated";
  deploymentIn = name: {
    apiVersion = "apps/v1";
    kind = "Deployment";
    metadata = {
      inherit name;
      namespace = probeNamespace;
    };
    spec = {
      replicas = 0;
      selector.matchLabels.app = name;
      template = {
        metadata.labels.app = name;
        spec.containers = [
          {
            name = "main";
            image = workloadImage;
            imagePullPolicy = "Never";
          }
        ];
      };
    };
  };
  probedWith = expected: {
    ekn.environment = "kubeapply-probe";
    kubernetes.apiMappings = {
      MutatingAdmissionPolicy = "admissionregistration.k8s.io/v1";
      MutatingAdmissionPolicyBinding = "admissionregistration.k8s.io/v1";
    };
    kubernetes.objects = {
      none.Namespace.${probeNamespace} = { };
      none.MutatingAdmissionPolicy.ekn-probe.spec = {
        failurePolicy = "Fail";
        reinvocationPolicy = "Never";
        matchConstraints.resourceRules = [
          {
            apiGroups = [ "apps" ];
            apiVersions = [ "v1" ];
            operations = [ "CREATE" ];
            resources = [ "deployments" ];
          }
        ];
        matchConditions = [
          {
            name = "probe-namespace";
            expression = "object.metadata.namespace == '${probeNamespace}'";
          }
        ];
        mutations = [
          {
            patchType = "ApplyConfiguration";
            applyConfiguration.expression = "Object{metadata: Object.metadata{labels: {'${mutatedLabel}': 'yes'}}}";
          }
        ];
      };
      none.MutatingAdmissionPolicyBinding.ekn-probe = {
        spec.policyName = "ekn-probe";
        ekn.probe = {
          object = deploymentIn "kappy-probe";
          matches.metadata.labels.${mutatedLabel} = expected;
        };
      };
      ${probeNamespace}.Deployment.mutated = removeAttrs (deploymentIn "mutated") [
        "apiVersion"
        "kind"
        "metadata"
      ];
    };
  };

  # Two credentials on one Secret, so an apply can rotate one and leave the
  # other unset.
  credentialsNamespace = "ekn-kubeapply-credentials";
  passwordVariable = "EKN_KUBEAPPLY_PASSWORD";
  tokenVariable = "EKN_KUBEAPPLY_TOKEN";
in
{
  inherit
    namespace
    otherNamespace
    credentialsNamespace
    passwordVariable
    tokenVariable
    probeNamespace
    mutatedLabel
    ;
  probeEnvironment = "kubeapply-probe";

  environment = "kubeapply";
  otherEnvironment = "kubeapply-other";
  unit = "bootstrap";

  modules = {
    gen1 = {
      imports = [ common ];
      # The cluster-scoped object gen2 drops: its delete names no namespace.
      kubernetes.objects.none.ClusterRole.ekn-kubeapply-stale.rules = [ ];
      kubernetes.objects.${namespace} = {
        # The two namespaced objects gen2 drops: one builtin kind and one
        # custom kind. The custom one is the point -- pruning lists a kind
        # back through the class the apply built for it, and only a CRD gets
        # that class from `discover`.
        ConfigMap.stale.data.greeting = "goodbye";
        WidgetPart.beta.spec.size = 2;
        WidgetPart.alpha.spec.size = 1;
      };
    };

    gen2 = {
      imports = [ common ];
      kubernetes.objects.${namespace}.WidgetPart.alpha.spec.size = 1;
    };

    # No WidgetPart at all, so the prune scan never looks at that kind.
    gen3 = {
      imports = [ common ];
    };

    other = {
      imports = [ widgetPartMapping ];
      ekn.environment = "kubeapply-other";
      kubernetes.objects = {
        none.Namespace.${otherNamespace} = { };
        ${otherNamespace}.WidgetPart.gamma.spec.size = 3;
      };
      # No CRD here. The test applies gen1 first, which establishes it, and
      # a second apply of the same CRD would only move its field ownership
      # and its environment label around for no reason.
    };

    # The same environment as the three generations, and the same namespace.
    # Only the rendered `ekn.dev/deployment-unit` label separates them, which
    # is the whole point: this stands in for the bootstrap unit a whole-
    # instance prune must never reach, and whose own prune must reach nothing
    # else. Its objects are read from `kubernetes.deploymentUnits` (see
    # ./default.nix), because that is where the unit label is stamped.
    unit = unitWith {
      ConfigMap.bootstrap.data.greeting = "from-unit";
      # Dropped by `unitReduced`, so the unit's own prune has something to
      # delete inside its own scope.
      ConfigMap.bootstrap-extra.data.greeting = "also-from-unit";
    };
    unitReduced = unitWith {
      ConfigMap.bootstrap.data.greeting = "from-unit";
    };

    credentials =
      { ekn, ... }:
      {
        ekn.environment = "kubeapply-credentials";
        kubernetes.objects = {
          none.Namespace.${credentialsNamespace} = { };
          ${credentialsNamespace}.Secret.login = ekn.envSeeded {
            stringData = {
              username = "ci";
              password = ekn.envSeed passwordVariable;
              token = ekn.envSeed tokenVariable;
            };
          };
        };
      };

    probed = probedWith "yes";
    probedNever = probedWith "never-set";
  };
}
