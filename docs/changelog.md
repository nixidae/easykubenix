# Changelog

Changes that need a change in your configuration.

## `ekn.envSeed` works only in the `stringData` of a `Secret`

A reference in another field or another kind stops the evaluation, the apply and
the diff. Move the value to the `stringData` of a `Secret`, and read it from there.
A reference in `data` moves to the same key of `stringData`, and its variable
then holds the plain value, not base64.

## `pkgs.renderChart` takes no `deploymentUnit`

Set the unit in a transformer:

```nix
ekn.lib.importHelm {
  # ...
  transformers = [ (map (object: object // { ekn.deploymentUnit = "shop"; })) ];
}
```

Make this change in the same commit that updates easykubenix:

- With a new easykubenix, the old argument fails with
  `called with unexpected argument 'deploymentUnit'`.
- With an old easykubenix, a call without the argument does not fail. The
  objects are then in no unit, and `ekn commit` leaves them out.
