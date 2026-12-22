/**
  An overlay with cel-python from nixidae/cel-python `octopus-good`: upstream
  `main` plus one branch per fix, each meant as an upstream pull request.
  `git log main..octopus` in that repository lists them.

  # Inputs

  `src`
  : The fork's source tree
*/
{ src }:
_final: prev: {
  pythonPackagesExtensions = prev.pythonPackagesExtensions ++ [
    (_pyFinal: pyPrev: {
      cel-python = pyPrev.cel-python.overridePythonAttrs (old: {
        version = "0.5.2";
        inherit src;
        # Upstream pins one exact release, newer than nixpkgs has.
        pythonRelaxDeps = [ "pyyaml" ];
        # nixpkgs' changelog link reads the tag of its own source.
        meta = removeAttrs old.meta [ "changelog" ];
      });
    })
  ];
}
