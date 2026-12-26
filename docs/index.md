# easykubenix

Kubernetes objects as NixOS-style modules. easykubenix renders the manifests
from Nix modules and validates them against a real kube-apiserver, and its CLI
`ekn` applies them.

```{toctree}
:maxdepth: 1
:caption: Start

getting-started
```

```{toctree}
:maxdepth: 1
:caption: Guides

guides/review
guides/apply
guides/helm
guides/gitops
guides/secrets
guides/opentofu
guides/roots
package-references
examples
```

```{toctree}
:maxdepth: 1
:caption: Reference

command
options
options-tofu
options-root
library
schema-check
changelog
```

```{toctree}
:maxdepth: 1
:caption: Explanation

architecture/index
```
