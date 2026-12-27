# Secrets

Do not write a secret in a Nix file. Nix copies the values to its store, and
every user of the machine can read the store. easykubenix has two ways around
that.

| Way | Use it for |
| --- | --- |
| [A variable at apply time](#read-a-variable-at-apply-time) | The first credentials of a cluster, which `ekn kubeapply` applies. |
| [A SOPS file](#commit-an-encrypted-file) | Secrets on a GitOps branch. |

With [`EKN_TRACEBACK_LOCALS=1`](../command.md#debug-a-crash), the traceback of a
crash can show the secrets that `ekn` holds in memory.

(read-a-variable-at-apply-time)=
## Read a variable at apply time

`ekn.envSeed` puts the name of an environment variable in a `Secret`. `ekn`
fills in the value when it applies the object. The reference goes in
`stringData`. Any other field, or any other kind, is refused:

```{literalinclude} secrets.nix
:language: nix
```

`ekn.envSeeded` marks the object, and is necessary.

```console
$ ekn --file deployment.nix secrets
VARIABLE              OBJECT                    FIELD                SET  IN CLUSTER
ARGOCD_REPO_PASSWORD  argocd/Secret/repository  stringData.password  no   no
$ ARGOCD_REPO_PASSWORD=... ekn --file deployment.nix kubeapply
```

`ekn secrets` lists what an apply expects. The apply stops before it changes
anything when the cluster has no such object and the variable is not set or is
empty. When the cluster has the object, you do not need the variable again: the
apply keeps the live value.

To change a credential, set its variable and apply again. When the object has more
than one, the others keep their live values. The apply stops before it changes
anything when it cannot read such a value, for example because someone removed the
key from the Secret. Set the variable of that one too.

Only `ekn` can fill in the value, so `ekn commit` never writes such an object to
the branch. The evaluation fails when `ekn.deploymentUnit` routes one to a
unit. Put it in a unit with `modules`, or in no unit.

(commit-an-encrypted-file)=
## Commit an encrypted file

[SOPS](https://getsops.io) encrypts the values of a file. Encrypt a complete
manifest:

```console
$ sops encrypt --age age1... --encrypted-regex '^(data|stringData)$' \
    database.json > database.sops.json
```

`kubernetes.rawFiles` keeps the file out of the module system:

```{literalinclude} sops.nix
:language: nix
```

SOPS checks a code over all the values, in their order. An object from a normal
module gets sorted keys, and the check then fails. `ekn commit` writes a raw
file with its keys in order, and adds a generator for
[ksops](https://github.com/viaduct-ai/kustomize-sops), with which ArgoCD
decrypts it. `ekn kubeapply` decrypts the file itself, with the key that `sops`
finds on your machine.

The engine needs its own key before it can sync. `kubernetes.sopsAgeIdentities`
names the Secret for it. The next `ekn kubeapply` makes the key when the
cluster has none. With `sopsConfigFile` and `sopsFiles` it also adds the public
key to your `.sops.yaml` and runs `sops updatekeys` on the files.
