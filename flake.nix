{
  description = "Software of nix-darwin hosts as data: one JSON file per host for Homebrew casks and formulae, Mac App Store apps and nixpkgs, a Homebrew policy with pinned taps, a tool to search and edit the file, and a switch that never zaps unasked";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-26.05-darwin";
    # Only for the checks (darwinSystem); the modules themselves do not use it.
    nix-darwin.url = "github:nix-darwin/nix-darwin/nix-darwin-26.05";
    nix-darwin.inputs.nixpkgs.follows = "nixpkgs";
  };

  outputs =
    { nixpkgs, nix-darwin, ... }:
    let
      inherit (nixpkgs) lib;
      systems = [ "aarch64-darwin" ];
      forSystems = f: lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
      packagesFor = pkgs: rec {
        darwin-rebuild-guard = pkgs.callPackage ./rebuild/package.nix { };
        darwin-apps = pkgs.callPackage ./tool/package.nix { inherit darwin-rebuild-guard; };
        default = darwin-apps;
      };
    in
    {
      darwinModules = {
        # darwinApps.file: the host's apps file.
        apps = ./modules/apps.nix;
        # darwinApps.homebrew: the Homebrew policy (needs nix-homebrew).
        homebrew = ./modules/homebrew.nix;
        default = {
          imports = [
            ./modules/apps.nix
            ./modules/homebrew.nix
          ];
        };
      };

      packages = forSystems packagesFor;

      checks = forSystems (
        pkgs:
        let
          own = packagesFor pkgs;
        in
        {
          # Building them runs the tool's unit tests and shellcheck.
          inherit (own) darwin-apps darwin-rebuild-guard;
          modules = import ./tests/modules.nix { inherit pkgs nix-darwin; };
          schema = import ./tests/schema.nix { inherit pkgs; };
          rebuild = import ./tests/rebuild.nix {
            inherit pkgs;
            inherit (own) darwin-rebuild-guard;
          };
        }
      );

      formatter = forSystems (pkgs: pkgs.nixfmt-tree);
    };
}
