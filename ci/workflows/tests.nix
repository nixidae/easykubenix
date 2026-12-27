# The test workflow, as a value. nixidae renders it to
# `.github/workflows/easykubenix-tests.yml`, with easykubenix as the working
# directory of every step. Tests run only in nixidae; easykubenix's own
# repository runs no workflow. nixidae/nixidae#4. nixidae's own Pages
# workflow serves the docs at https://nixidae.org/easykubenix/.
{
  name = "tests";

  on = {
    pull_request = null;
    push = null;
  };

  jobs.checks = {
    runs-on = "ubuntu-24.04";
    ghanix = {
      checkout.enable = true;
      freeDiskSpace.enable = false;
      nix.install = {
        enable = true;
        # `ekn.nix.EXPERIMENTAL_FEATURES`. ekn enables them in its own process,
        # but an evaluation writes each `.drv` through the runner's daemon,
        # which checks its own list: without `ca-derivations`,
        # `test_a_content_addressed_path_arrives_as_its_built_path` failed with
        # "experimental Nix feature 'ca-derivations' is disabled" (#1793).
        experimentalFeatures = [
          "nix-command"
          "flakes"
          "ca-derivations"
          "dynamic-derivations"
          "recursive-nix"
        ];
      };
      # A test builds in a chroot store as the runner's user, so Nix unshares
      # a user namespace for the sandbox. Without this that build failed with
      # "builder failed with exit code 1" (#1793).
      userNamespaces.enable = true;
    };
    steps = [
      {
        name = "Build ekn";
        run = "nix build --file . packages.ekn --no-link --print-build-logs";
      }
      # No flake command anywhere in this job. `checks.nix` and `shell.nix` are
      # plain imports, so every gate here also runs from a checkout with no
      # flake support -- which is the point. `all` covers every example, so a
      # new one is gated the moment it joins the list in
      # docs/examples/default.nix, and it covers the repository's own gates
      # (`ekn-sandbox`, `nixfmt`) from nix/default.nix.
      {
        name = "Build checks";
        run = "nix build --file ./checks.nix all --no-link --print-build-logs";
      }
      # Not sandboxed yet: the suite evaluates Nix, runs git and fetches charts
      # (nixidae/nixidae#1776). Lint, format and types are in `all`.
      {
        name = "Run tests";
        run = "nix-shell --run 'python3 -m pytest -v --no-header'";
      }
    ];
  };
}
