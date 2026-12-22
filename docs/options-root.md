# Root options

The options of a [root](guides/roots.md), an evaluation with `class = "root"`.

```{nix-options}
:source: root
:prefixes: deployment. generators units.<name>.dependencies units.<name>.nixos units.<name>.path
```

`units.<name>.kubernetes` takes the [Kubernetes options](options.md), and
`units.<name>.tofu` the [OpenTofu options](options-tofu.md).
