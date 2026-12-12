# A Homebrew policy for nix-darwin hosts, on top of nix-darwin's `homebrew`
# module and nix-homebrew (github:zhaofengli/nix-homebrew). Import
# nix-homebrew's darwin module yourself, next to this one.
#
# Opt in with `darwinApps.homebrew.enable`; it applies only while
# `homebrew.enable` is on as well. While either is off, nothing below
# applies and the system closure is the same as without this module.
#
# The policy:
#   - Homebrew itself comes from nix-homebrew, not from the curl | bash
#     installer, and so do its taps: homebrew-core, homebrew-cask
#     (coreTap, caskTap) and every third-party tap are flake inputs
#     (flake = false), mutableTaps = false. `brew update` has nothing to
#     move; which version of a cask a switch installs is decided by
#     flake.lock alone. A host adds a tap with one line,
#     `nix-homebrew.taps."<owner>/homebrew-<name>" = inputs.<input>;` -
#     homebrew.taps follows from that list automatically.
#   - A switch does exactly what the configuration says and nothing more:
#     no `brew update` (autoUpdate), no `brew upgrade` (upgrade), and
#     cleanup = "zap" - whatever is installed but not declared is removed,
#     casks including their app data (`brew uninstall --zap`). To see that
#     before it happens: `darwin-rebuild-guard diff <host>` (rebuild/).
#   - Updates are their own step: bump the tap inputs, switch, then
#     `darwin-rebuild-guard brew-upgrade`. Apps that update themselves (and
#     Mac App Store apps) keep doing so.
#   - No `brew shellenv` in any shell init - neither nix-darwin's nor
#     nix-homebrew's integration. The Homebrew prefix's bin and sbin are
#     put on the system PATH directly, after the Nix profiles: a tool from
#     Nix always wins over the same tool from Homebrew, and starting a
#     shell runs no brew at all.
#   - Every third-party tap in nix-homebrew.taps is trusted (`brew trust`),
#     nothing else: the trust store is written from that list on every
#     switch, entries made by hand are dropped.
{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.homebrew;
  policy = config.darwinApps.homebrew;

  # "owner/homebrew-tap" -> "owner/tap"; homebrew/* is trusted anyway.
  trustedTaps = map (lib.replaceStrings [ "/homebrew-" ] [ "/" ]) (
    lib.filter (t: !lib.hasPrefix "homebrew/" t) (builtins.attrNames config.nix-homebrew.taps)
  );
  # The primary user's home-manager, if there is one (an attribute set, not
  # an option, when home-manager is not imported).
  hm = config.home-manager.users.${config.system.primaryUser} or { };

  trustJson = pkgs.writeText "homebrew-trust.json" (builtins.toJSON { trustedtaps = trustedTaps; });

in
{
  options.darwinApps.homebrew = {
    enable = lib.mkEnableOption "the Homebrew policy: pinned taps, zap cleanup, no auto-update, trusted taps, PATH order (only while homebrew.enable is on)";
    coreTap = lib.mkOption {
      type = lib.types.path;
      example = lib.literalExpression "inputs.homebrew-core";
      description = "Source of homebrew/homebrew-core, e.g. a flake input with flake = false.";
    };
    caskTap = lib.mkOption {
      type = lib.types.path;
      example = lib.literalExpression "inputs.homebrew-cask";
      description = "Source of homebrew/homebrew-cask, e.g. a flake input with flake = false.";
    };
    configHome = lib.mkOption {
      type = lib.types.strMatching "[^']+";
      default = if hm.xdg.enable or false then hm.xdg.configHome else "$HOME/.config";
      defaultText = lib.literalExpression ''home-manager.users.<primaryUser>.xdg.configHome if xdg.enable there, else "$HOME/.config"'';
      description = ''
        The user's XDG_CONFIG_HOME. brew reads its settings and trust store from
        $XDG_CONFIG_HOME/homebrew when that variable is set (an interactive
        shell), else from ~/.homebrew (activation, sudo); the trust store is
        written to both. "$HOME" is expanded in the user's shell.
      '';
    };
  };

  config = lib.mkIf (policy.enable && cfg.enable) {
    nix-homebrew = {
      enable = true;
      user = config.system.primaryUser;
      mutableTaps = false;
      # Never take over a Homebrew that was installed by hand: a fresh
      # machine has none, and an old one is cleaned up on purpose, not by
      # an activation script.
      autoMigrate = false;
      taps = {
        "homebrew/homebrew-core" = policy.coreTap;
        "homebrew/homebrew-cask" = policy.caskTap;
      };
      enableBashIntegration = false;
      enableZshIntegration = false;
      enableFishIntegration = false;
    };

    homebrew = {
      # Exactly the pinned taps - with mutableTaps = false Homebrew must not
      # try to tap (clone) anything itself.
      taps = builtins.attrNames config.nix-homebrew.taps;

      onActivation = {
        cleanup = "zap";
        autoUpdate = false;
        upgrade = false;
      };

      global = {
        # Same for `brew` run by hand: no auto-update behind our back.
        autoUpdate = false;
        # HOMEBREW_BUNDLE_FILE -> the generated Brewfile, so a plain
        # `brew bundle check` / `brew bundle cleanup` compares against the
        # configuration (darwin-rebuild-guard uses it).
        brewfile = true;
      };

      enableBashIntegration = false;
      enableZshIntegration = false;
      enableFishIntegration = false;
    };

    # After the Nix profiles (order 1000) and before macOS' own directories
    # (/usr/local/bin:/usr/bin:..., order 1200): Nix wins over Homebrew,
    # Homebrew over Apple's stubs.
    environment.systemPath = lib.mkOrder 1100 [ "${cfg.prefix}/bin:${cfg.prefix}/sbin" ];

    # Before `brew bundle`, so a fresh machine can install from its taps.
    # Homebrew keeps the store in $XDG_CONFIG_HOME/homebrew if that is set
    # (an interactive shell), else in ~/.homebrew (activation, sudo): write
    # both (configHome, above). Real files, owned by the user, mode 0600 -
    # brew refuses anything else.
    system.activationScripts.homebrew.text = lib.mkBefore ''
      echo >&2 "Homebrew trust store..."
      sudo --user=${lib.escapeShellArg cfg.user} --set-home sh -c '
        for d in "$HOME/.homebrew" "${policy.configHome}/homebrew"; do
          mkdir -p -m 700 "$d" && install -m 600 ${trustJson} "$d/trust.json"
        done'
    '';
  };
}
