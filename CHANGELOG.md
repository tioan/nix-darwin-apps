# Changelog

## v0.2.1 – 2026-12-12

Two fixes for the XDG Base Directory Specification.

- Homebrew trust store: the activation wrote it to a hard-coded `$HOME/.config/homebrew`. New option `darwinApps.homebrew.configHome` takes home-manager's `xdg.configHome` when `xdg` is enabled there, else `$HOME/.config`; the store is written there and to `~/.homebrew`.
- `apps`: a relative `XDG_CACHE_HOME` is ignored (treated as unset) instead of being used as given.

## v0.2.0 – 2026-12-05

`darwin-rebuild-guard` stops a switch that would downgrade a package.

- A switch from a checkout that lacks a newer pin (a beta, say) used to roll the package back silently. Now it stops like the zap guard: `[y/N]` on a terminal, otherwise not switched. `DARWIN_REBUILD_ALLOW_DOWNGRADES=1` lets it go on.

## v0.1.0 – 2026-11-30

First release.

- `darwinModules.apps`: the host's apps file (Homebrew casks and formulae, Mac App Store apps, nixpkgs packages, each with a note) becomes nix-darwin options.
- `darwinModules.homebrew`: a Homebrew policy on top of nix-homebrew (everything pinned in `flake.lock`, nothing updated behind your back, undeclared software zapped, every pinned tap trusted, Nix before Homebrew on the `PATH`).
- `apps`: searches nixpkgs, Homebrew and the App Store at once, checks a pick against the flake's pins, edits the file, switches and commits.
- `darwin-rebuild-guard`: shows what a switch would change and stops before Homebrew's zap cleanup removes anything unintended.
