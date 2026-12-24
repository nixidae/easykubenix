# The `ekn` command

`--file` names a Nix file, and `--attr` an attribute in it.

```{argparse} ekn.cli:ekn_parser
:prog: ekn
```

(debug-a-crash)=
## Debug a crash

An error that `ekn` does not expect prints a traceback on stderr. Set
`EKN_TRACEBACK_LOCALS=1` to add the local variables of each frame:

```console
$ EKN_TRACEBACK_LOCALS=1 ekn --file deployment.nix kubeapply
```

```{warning}
The variables can hold decrypted credentials. Do not set this in CI, where stderr
goes to the job log, and read the output before you share it.
```
