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
    steps = [
      { uses = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"; } # v7.0.1
      # cachix/install-nix-action, which installs a daemon, and not
      # nixbuild/nix-quick-install-action, which does not.
      #
      # A daemon builds in a sandbox whose build directory is `/build`. A
      # single-user nix builds under the runner's TMPDIR, so a derivation
      # that names `/build` cannot create it and has no way to ask for
      # root. `nix/tofu` sets `HOME = "/build/home"` because tofu writes its
      # plugin cache there, so `checks.tofu-render` failed every run with
      #
      #     mkdir: cannot create directory '/build': Permission denied
      #
      # and took `checks.all` with it. Same class as nixkube's issue #23,
      # and the same fix.
      #
      # The substituters come with it. This job built every dependency from
      # source before, because nothing gave it a cache to read; a daemon
      # ignores substituters a user it does not trust asks for, which is
      # what `trusted-users` is for.
      #
      # The features are `ekn.nix.EXPERIMENTAL_FEATURES`. ekn enables them in
      # its own process, but an evaluation writes each `.drv` through this
      # daemon, which checks its own list: without `ca-derivations`,
      # `test_a_content_addressed_path_arrives_as_its_built_path` failed with
      # "experimental Nix feature 'ca-derivations' is disabled" (#1793).
      {
        uses = "cachix/install-nix-action@6318fe6cd5deb648d66c8525c509e1bf68284989"; # master
        "with".extra_nix_config = ''
          access-tokens = github.com=''${{ github.token }}
          experimental-features = nix-command flakes ca-derivations dynamic-derivations recursive-nix
          trusted-users = root runner
          trusted-public-keys = cache.nixos.org-1:6NCHdD59X431o0gWypbMrAURkbJ16ZPMQFGspcDShjY= nixidae.cachix.org-1:uCaVnitr9gF6HEQsBCFO7nAFaTpKMq9kiIFFvmh1tuA= lillecarl.cachix.org-1:NN/LLMg7mbyvZCu32Qlo8LpSHqNw7Rr3VBCEYQvRpT0=
          substituters = https://cache.nixos.org?priority=1 https://nixidae.cachix.org?priority=2 https://lillecarl.cachix.org?priority=3
        '';
      }
      # Pushes what the job builds, for the readers of the getting-started page.
      {
        uses = "cachix/cachix-action@db925c3132f7fabf33e4c53b1da69595cfb2405a"; # master
        "with" = {
          authToken = "\${{ secrets.CACHIX_AUTH_TOKEN }}";
          name = "nixidae";
          extraPullNames = "lillecarl";
          useDaemon = false;
        };
      }
      # A test builds in a chroot store as the runner's user, so Nix unshares
      # a user namespace for the sandbox, and Ubuntu's AppArmor restricts an
      # unprivileged one. Without this step that build failed with "builder
      # failed with exit code 1" (#1793). The unshare proves the sysctls took.
      {
        name = "Allow an unprivileged user namespace";
        timeout-minutes = 5;
        run = "sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0; sudo sysctl -w kernel.unprivileged_userns_clone=1; unshare --user --map-root-user --mount --pid --fork --mount-proc true";
      }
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
