# Evaluation tests of modules/apps.nix and modules/homebrew.nix: nix-darwin
# systems built from the example apps file, nothing installed. nix-homebrew
# and home-manager are stand-in options here - their own modules are not
# needed to see what these two set.
{
  pkgs,
  nix-darwin,
}:

let
  inherit (pkgs) lib;

  # Stand-ins for the options of nix-homebrew and home-manager.
  freeform = lib.mkOption {
    type = lib.types.submodule { freeformType = lib.types.attrsOf lib.types.anything; };
    default = { };
  };
  nixHomebrewStub = {
    options.nix-homebrew = freeform;
  };
  homeManagerStub = {
    options.home-manager = freeform;
  };

  tap = name: pkgs.runCommand "tap-${name}" { } "mkdir $out";

  system =
    modules:
    (nix-darwin.lib.darwinSystem {
      modules = [
        ../modules/apps.nix
        ../modules/homebrew.nix
        {
          nixpkgs.hostPlatform = pkgs.stdenv.hostPlatform.system;
          system.stateVersion = 6;
          system.primaryUser = "alice";
          networking.hostName = "mac1";
        }
      ]
      ++ modules;
    }).config;

  withHomebrew = {
    homebrew.enable = true;
    darwinApps.homebrew = {
      enable = true;
      coreTap = tap "core";
      caskTap = tap "cask";
    };
    nix-homebrew.taps."example/homebrew-tools" = tap "tools";
  };

  example = system [
    nixHomebrewStub
    homeManagerStub
    withHomebrew
    { darwinApps.file = ../examples/apps.json; }
  ];
  noHomeManager = system [
    nixHomebrewStub
    withHomebrew
    { darwinApps.file = ../examples/apps.json; }
  ];
  invalid = system [
    nixHomebrewStub
    homeManagerStub
    withHomebrew
    { darwinApps.file = ../examples/invalid.json; }
  ];
  policyOff = system [
    nixHomebrewStub
    {
      homebrew.enable = true;
      darwinApps.homebrew = {
        coreTap = tap "core";
        caskTap = tap "cask";
      };
    }
  ];
  nothing = system [ nixHomebrewStub ];
  xdgHome = system [
    nixHomebrewStub
    homeManagerStub
    withHomebrew
    {
      home-manager.users.alice.xdg = {
        enable = true;
        configHome = "/Users/alice/.xdg";
      };
    }
  ];

  names = map (p: p.pname or p.name);
  # homebrew.casks and .brews are submodules once merged.
  brewNames = map (x: x.name or x);
  evaluates = v: (builtins.tryEval (builtins.deepSeq v v)).success;

  cases = {
    "casks from the file" =
      brewNames example.homebrew.casks == [
        "example/homebrew-tools/widget"
        "firefox"
      ];
    "brews from the file" = brewNames example.homebrew.brews == [ "htop" ];
    "App Store apps by id" =
      example.homebrew.masApps == {
        Keynote = 409183694;
      };
    "system scope in systemPackages" = lib.elem "fd" (names example.environment.systemPackages);
    "font scope in fonts.packages" = lib.elem "fira-code" (names example.fonts.packages);
    "user scope in the primary user's home.packages" =
      names example.home-manager.users.alice.home.packages == [ "ripgrep" ];
    "user scope needs home-manager" = !evaluates noHomeManager.homebrew.casks;
    "an invalid file does not evaluate" = !evaluates invalid.homebrew.casks;
    "no file, no change" = nothing.homebrew.casks == [ ] && nothing.homebrew.masApps == { };

    "policy: zap, no update, no upgrade" =
      example.homebrew.onActivation.cleanup == "zap"
      && !example.homebrew.onActivation.autoUpdate
      && !example.homebrew.onActivation.upgrade
      && !example.homebrew.global.autoUpdate;
    "policy: homebrew.taps follow nix-homebrew.taps" =
      lib.sort lib.lessThan (brewNames example.homebrew.taps) == [
        "example/homebrew-tools"
        "homebrew/homebrew-cask"
        "homebrew/homebrew-core"
      ];
    "policy: immutable taps, no shell integration" =
      !example.nix-homebrew.mutableTaps
      && !example.nix-homebrew.autoMigrate
      && example.nix-homebrew.user == "alice"
      && !example.homebrew.enableZshIntegration;
    "policy: Homebrew after Nix on the PATH" =
      lib.hasInfix "/nix/var/nix/profiles/default/bin:/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin" example.environment.systemPath;
    "policy: trust store written before brew bundle" =
      lib.hasInfix "homebrew-trust.json" example.system.activationScripts.homebrew.text
      && lib.hasPrefix "echo >&2 \"Homebrew trust store...\"" example.system.activationScripts.homebrew.text;
    "policy: trust store in ~/.homebrew and the XDG config dir" =
      lib.hasInfix ''"$HOME/.homebrew" "$HOME/.config/homebrew"'' example.system.activationScripts.homebrew.text;
    "policy: XDG config dir from home-manager" =
      lib.hasInfix ''"/Users/alice/.xdg/homebrew"'' xdgHome.system.activationScripts.homebrew.text;
    "policy off: Homebrew as nix-darwin has it" =
      policyOff.homebrew.onActivation.cleanup == "none" && !(policyOff.nix-homebrew ? taps);
  };

  failures = lib.attrNames (lib.filterAttrs (_: ok: !ok) cases);
in
if failures == [ ] then
  pkgs.runCommand "darwin-apps-modules-pass" { } "touch $out"
else
  throw "darwin-apps module tests failed:\n${lib.concatMapStringsSep "\n" (f: "  - ${f}") failures}"
