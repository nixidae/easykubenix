# easykubenix

[![Documentation](https://img.shields.io/badge/docs-nixidae.org-blue)](https://nixidae.org/easykubenix/)

Kubernetes objects as NixOS-style modules. `kubernetes.objects` takes the
namespace, then the kind, then the name:

```nix
{
  kubernetes.objects.default.ConfigMap.my-app = {
    data."config.json" = builtins.toJSON { key = "value"; };
  };

  kubernetes.objects.default.Deployment.my-app.spec = {
    replicas = 3;
    selector.matchLabels.app = "my-app";
    template = {
      metadata.labels.app = "my-app";
      spec.containers = [ { name = "my-app"; image = "nginx:1.29"; } ];
    };
  };
}
```

- **Quick to evaluate.** No Nix types for the whole Kubernetes API. The API
  server and its schemas check the objects instead.
- **Helm charts** become objects that your modules can change.
- **`ekn`**, the command, renders, checks and applies the objects. It can also
  write them to a Git branch for ArgoCD or Flux, and run OpenTofu.

```console
$ ekn --file deployment.nix render
$ ekn --file deployment.nix validate
$ ekn --file deployment.nix kubeapply
```

[Documentation](https://nixidae.org/easykubenix/) ·
[Getting started](https://nixidae.org/easykubenix/getting-started.html)

---

*This project is made possible by*

[![Dynamist](.assets/dynamist-logo.png)](https://dynamist.se/)
