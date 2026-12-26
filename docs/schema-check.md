# Schema check

`ekn schema-check` validates every rendered object the way the API server
would. It finds a typo, a wrong type or a failed policy before anything is
applied. The same validator checks each OpenTofu unit's `config.tf.json`; see
OpenTofu units below.

## What it checks

1. **JSON schema.** Each object is checked against its kind's schema. Field
   validation is strict: an unknown field is a violation, as with
   `kubectl apply --validate=strict`.
2. **Custom resource metadata.** A CRD types `metadata` only as `object`. The
   API server still decodes it as ObjectMeta, so the check does too.
3. **CRD CEL rules.** Each `x-kubernetes-validations` rule runs with `self`
   bound to its schema node. Schema defaults are filled first, as the API
   server fills them. See CEL below.
4. **ValidatingAdmissionPolicies.** Each binding runs its policy against the
   rendered objects it matches: `matchConstraints`, `matchResources`,
   `variables`, `matchConditions` and `validations`. `object` is the plain
   JSON object, as on the API server: a policy reads
   `object.metadata.namespace`, never `__namespace__`. A binding without
   `Deny` in its `validationActions` gives a warning, not a violation.

## How a failure reads

Each violation is one line: the object, the path in it, and what is wrong. The
command then exits 1.

```text
ConfigMap shop/settings (v1): /: Additional properties are not allowed ('stringData' was unexpected)
Widget shop/demo (example.com/v1): /spec: CEL: minReplicas must not exceed maxReplicas
Widget shop/half (example.com/v1): /spec: CEL: rule 'self.minReplicas <= self.maxReplicas' failed to evaluate: no such key: maxReplicas
ConfigMap shop/settings (v1): /: ValidatingAdmissionPolicy 'no-shop' with binding 'deny' denied: not in shop
```

The log is on stderr. A kind with no schema gives the warning
`no schema for this kind; not checked`, and does not fail the check.

## Where the schemas come from

| source | used when |
| --- | --- |
| a CRD in the render | always; it replaces every other source for its kinds |
| the cluster's `/openapi/v3` | the cluster answers |
| yannh/kubernetes-json-schema | the cluster does not answer |
| `validation.openapiSpec`, the pinned Kubernetes source tree | `--offline`, the Nix build, and the kinds yannh lacks |

A rendered CRD wins because it is what the apply installs. Server and yannh
schemas are cached under `$XDG_CACHE_HOME/ekn/schemas/<cluster>`, keyed by
the `kube-system` namespace uid.

In a live run, the check also reads the cluster's installed admission
policies, their bindings and its Namespaces. A rendered object with the same
kind and name replaces the installed one.

## Where it runs

- `ekn schema-check`: against the cluster that `ekn.clusterUid` names, with
  the yannh fallback. `--offline` reads the pinned spec and reaches no
  network.
- `ekn render --validate`: the offline check on the render. Violations go
  to stderr, and nothing is written.
- `ekn kubeapply`: the live check, after the cluster fence and before the
  first write. `--skip-schema-check` turns it off.
- `ekn validate` and `ekn deploy`: the offline check, after the temporary API
  server accepted the objects. Both commands need `ekn.environment`.
  `ekn deploy --no-verify` skips the API server and the check.
- `config.validation.schemaCheck`: a Nix build of the offline check. It
  runs in the build sandbox, so it can gate CI.

Each run logs how long it took: `load` reads the schemas, `check` runs the
schemas and CRD rules, `policies` runs the admission policies.

## What it cannot know

A render is not a request, so some CEL inputs do not exist. An expression
that needs one is skipped and counted, never guessed:

- `request` and `authorizer`.
- `params`, when a policy declares a `paramKind`.
- `oldSelf` in a CRD rule, and `oldObject` in a policy that admits only
  UPDATE. An apply is evaluated as a CREATE, with `oldObject` null. A rule
  with `optionalOldSelf: true` does run, with `oldSelf` as
  `optional.none()`.
- `namespaceObject`, for a namespace that neither the render nor the cluster
  holds.
- A function or a variable that the cluster's Kubernetes does not have.

The log lists every skip by reason, in the lines `CEL rules` and
`admission policies`. Read them when you write a rule: one with a syntax error
or a misspelled function is skipped too, as `unsupported: syntax` or
`unsupported: <name>`. The check passes, and the API server refuses the CRD.
`ekn validate` finds that, because it applies the CRD.

The check does not run these at all:

- The CEL rules of a CRD that is only in the cluster. The objects of its kind
  are checked against its schema. Put the CRD in the configuration to run its
  rules.
- Admission webhooks and `MutatingAdmissionPolicy` objects.

An expression that fails to evaluate is a violation, as it is on the API
server, unless the policy says `failurePolicy: Ignore`.

The API server also fills defaults on built-in kinds before admission, in Go
code that no schema describes. A policy expression that reads such a field
without `has()` can fail here and pass on the server.

## CEL

ekn evaluates CEL with cel-python and adds what Kubernetes adds, in
`ekn.k8scel`. Every function and macro of Kubernetes 1.34 to 1.37 works,
except those that ask the cluster's authorizer.

- **Types.** `self` gets its types from the CRD's schema. `type: number` is a
  double, `format: date-time` is a timestamp, and `format: duration` is a
  duration. A list with `x-kubernetes-list-type: set` or `map` compares and
  adds as Kubernetes defines it.
- **Names.** A property whose name is no CEL identifier has its escaped name:
  `self.a__dash__b`, `self.__namespace__`.
- **Messages.** `messageExpression` gives the message of a failed rule, and
  `fieldPath` its path.
- **Version.** A live check offers the functions of the cluster's own version.
  A check without a cluster offers those of 1.37. Only `includes` differs
  between 1.34 and 1.37. For a cluster older than 1.34, the check offers the
  functions of 1.34, so it can accept a rule that the cluster refuses.

### Where it differs from the API server

- ekn has no CEL type checker. The API server refuses a CRD or a policy whose
  expression has a type error. ekn evaluates it, and reports a violation only
  when the evaluation fails.
- ekn has no cost limit. It refuses to compute with a quantity of more than a
  million digits.
- `getHours('Local')` and the like fail. The API server uses the time zone of
  its own host.
- The remaining differences are rare values, such as a time zone of 24 hours
  or more. `DIFFERENT` in `tests/test_celoracle.py` lists each one with its
  reason.

`tools/celoracle` is a Go program on the API server's own packages.
`tests/test_celoracle.py` compares ekn with it: every function and macro, each
expression in `tests/cel/expressions.txt`, and the custom resources in
`tests/cel/objects.yaml`. A new function of Kubernetes fails the test when the
program's `k8s.io/apiserver` moves to that version. `nix build --file
./checks.nix cel-oracle` runs it in the build sandbox.

## OpenTofu units

A `tf` unit's `config.tf.json` is checked against a JSON Schema, by the same
validator as the manifests. The schema has two sources:

| source | build |
| --- | --- |
| OpenTofu's core schema: `terraform`, `variable`, `output`, the meta-arguments | opentofu-schema, the library the OpenTofu language server reads, exported by `tools/tofuschema` for `tofu.package`'s version |
| each provider's resources, data sources and configuration | `tofu providers schema -json` in the build sandbox, as `tofu.providerSchemas` |

`tofu.providerSchemas` reads only `required_providers`, so a change to a
resource does not rebuild it. `ekn.tofuschema` merges the two into
`tofu.jsonSchema` and writes the rules of HCL's JSON syntax into it: a
`${...}` template is accepted for any value, `"2"` is a number, `"1"` is a
bool, and a block is one object or an array of them.

The check refuses an unknown argument or block, a missing required argument,
a value that does not convert to its type, a read-only attribute, a resource
or data type that no required provider declares, and a provider that
`required_providers` does not name.

It runs in four places:

- `ekn tofu plan|apply|output`: before the first `tofu init`, for every
  unit in the chain. `--skip-schema-check` turns it off. `ekn tofu destroy`
  does not run it, and does not have the flag.
- `ekn kubeapply`: before the cache push and the first write, for every unit
  that an applied object names in its `ekn.dev/tofu-units` annotation.
  `--skip-schema-check` turns it off.
- `ekn deploy`: in the verify stage, for every `tf` unit.
- `tofu.schemaCheck`: a Nix build of the same check.

An object that hands a unit to something in the cluster carries the
annotation. An operator's custom resource that names the unit's `configFile`
is an example. The value is a comma-separated list of unit names, and
`ekn.lib.tf.unitsAnnotation` holds the key:

```nix
metadata.annotations.${ekn.lib.tf.unitsAnnotation} = "day2";
```

kubeapply reads only the annotation, never the rest of the object. An
evaluation that names a unit which is not of class `tf` fails, so a typo
cannot skip the check.

`nix build --file ./checks.nix tofu-schema` holds the check to
`tofu validate`, case by case. No deploy path runs `tofu validate`.

### Where it differs from `tofu validate`

It is stricter in three places:

- An unknown argument in a `provider` block. `tofu validate` does not read the
  block, and `tofu plan` refuses it.
- An unknown argument in the backend. `tofu validate` does not read it, and
  `tofu init` refuses it.
- An unknown key in a nested attribute's object. OpenTofu drops the key
  silently, so it does nothing.

It cannot know:

- A limit that a provider enforces in its own code and not in its schema.
  The `tls` provider's `subject` block, at most one, is an example.
- A module call's inputs. They come from the called module, so a `module`
  block takes any argument.
- The type of a variable's `default`.
- What a `${...}` template evaluates to.

A backend argument the schema requires must be in `config.tf.json`. `ekn
tofu` runs `tofu init` with no `-backend-config`, so nothing else can give
it, and an argument that the backend reads from the environment is refused
as missing.

opentofu-schema 0.4.3 describes OpenTofu up to 1.12. A newer `tofu.package`
gets the 1.12 core schema.
