# nix-darwin-apps

The software of a nix-darwin host as data: one JSON file per host lists its Homebrew casks and formulae, its Mac App Store apps and its nixpkgs packages, each with a note why it is there. The file is checked when the configuration is evaluated and turned into nix-darwin's options. Around it:

- a Homebrew policy on top of [nix-homebrew](https://github.com/zhaofengli/nix-homebrew): Homebrew and every tap pinned in `flake.lock`, nothing updated behind your back, whatever is not declared is zapped, every pinned tap trusted, Nix before Homebrew on the `PATH`;
- `apps`, a tool that searches nixpkgs, Homebrew and the App Store at once, checks a pick against the flake's pins, edits the file, switches and commits;
- `darwin-rebuild-guard`, a switch that shows what would change (nvd and Homebrew) and stops before a package downgrade or before Homebrew's zap cleanup removes anything you did not mean to remove.

| Output | What it is |
|---|---|
| `darwinModules.apps` | `darwinApps.file`: the host's apps file becomes `homebrew.casks`, `.brews`, `.masApps`, `environment.systemPackages`, `fonts.packages` and the primary user's `home.packages` |
| `darwinModules.homebrew` | `darwinApps.homebrew`: the Homebrew policy (import nix-homebrew's module yourself) |
| `darwinModules.default` | both |
| `packages.aarch64-darwin.darwin-apps` | the `apps` tool (`apps`, `apps-list`, `apps-rm`, `darwin-apps`) |
| `packages.aarch64-darwin.darwin-rebuild-guard` | diff, switch, `brew upgrade` and new-in-the-taps summaries |

Tested with nixpkgs 26.05 and nix-darwin 26.05 on aarch64-darwin.

## The apps file

```json
{
  "$schema": "https://raw.githubusercontent.com/tioan/nix-darwin-apps/v0.2.0/apps.schema.json",
  "cask": {
    "firefox": { "note": "Second browser for testing.", "added": "2026-01-15" },
    "example/homebrew-tools/widget": { "note": "From a pinned third-party tap." }
  },
  "brew": { "htop": {} },
  "mas": { "Keynote": { "id": 409183694 } },
  "nixpkgs": {
    "fd": { "scope": "system" },
    "ripgrep": { "scope": "user" },
    "fira-code": { "scope": "font" }
  }
}
```

| Source | Becomes | Key | Fields |
|---|---|---|---|
| `cask` | `homebrew.casks` | cask token, `owner/tap/token` for a third-party tap | `note`, `added` |
| `brew` | `homebrew.brews` | formula name, `owner/tap/name` for a third-party tap | `note`, `added` |
| `mas` | `homebrew.masApps` | app name | `id` (App Store id, required), `note`, `added` |
| `nixpkgs` | by `scope`: `system` → `environment.systemPackages`, `user` → the primary user's `home.packages` (needs home-manager), `font` → `fonts.packages` | attribute path, e.g. `nerd-fonts.fira-code` | `scope` (required), `note`, `added` |

`note` says why the entry is there, `added` is the day it came in (`YYYY-MM-DD`). [apps.schema.json](apps.schema.json) gives editors completion and hover help; the authoritative check is the evaluation, which reports every problem at once: unknown sources or fields, a nixpkgs attribute that does not exist, a tap that is not pinned, cask/brew/mas entries without `homebrew.enable`, `user` entries without home-manager. [examples/apps.json](examples/apps.json) is a complete example, [examples/invalid.json](examples/invalid.json) one with every kind of mistake.

Removing a cask from the file zaps it on the next switch – the app and its data – once the Homebrew policy (or your own `homebrew.onActivation.cleanup = "zap"`) is on. Removing an App Store app uninstalls it.

## Usage

```nix
{
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-26.05-darwin";
    nix-darwin.url = "github:nix-darwin/nix-darwin/nix-darwin-26.05";
    nix-darwin.inputs.nixpkgs.follows = "nixpkgs";
    nix-homebrew.url = "github:zhaofengli/nix-homebrew";
    homebrew-core = { url = "github:Homebrew/homebrew-core"; flake = false; };
    homebrew-cask = { url = "github:Homebrew/homebrew-cask"; flake = false; };
    darwin-apps.url = "github:tioan/nix-darwin-apps/v0.2.0";
    darwin-apps.inputs.nixpkgs.follows = "nixpkgs";
    darwin-apps.inputs.nix-darwin.follows = "nix-darwin";
  };

  outputs =
    { nix-darwin, nix-homebrew, darwin-apps, ... }@inputs:
    {
      darwinConfigurations.mac1 = nix-darwin.lib.darwinSystem {
        modules = [
          nix-homebrew.darwinModules.nix-homebrew
          darwin-apps.darwinModules.default
          {
            nixpkgs.hostPlatform = "aarch64-darwin";
            system.primaryUser = "alice";
            networking.hostName = "mac1";
            homebrew.enable = true;
            darwinApps.file = ./hosts/mac1/apps.json;
            darwinApps.homebrew = {
              enable = true;
              coreTap = inputs.homebrew-core;
              caskTap = inputs.homebrew-cask;
            };
          }
        ];
      };
    };
}
```

### Options

| Option | Type | Default | Meaning |
|---|---|---|---|
| `darwinApps.file` | path or null | `null` | The host's apps file; `null` leaves the software to the configuration. |
| `darwinApps.homebrew.enable` | bool | `false` | The Homebrew policy below; it applies only while `homebrew.enable` is on as well. |
| `darwinApps.homebrew.coreTap` | path | – | Source of `homebrew/homebrew-core`, e.g. a flake input with `flake = false`. |
| `darwinApps.homebrew.caskTap` | path | – | Source of `homebrew/homebrew-cask`. |

`darwinModules.apps` works without nix-homebrew too: then a tap counts as pinned when it is in `homebrew.taps`.

### The Homebrew policy

With `darwinApps.homebrew.enable` and `homebrew.enable`:

- **Pinned:** nix-homebrew installs Homebrew, `mutableTaps = false`, `autoMigrate = false`; homebrew-core, homebrew-cask and every third-party tap are flake inputs. A host adds a tap with `nix-homebrew.taps."<owner>/homebrew-<name>" = inputs.<input>;`, and `homebrew.taps` follows from that list. Which version a switch installs is decided by `flake.lock` alone.
- **Exactly the configuration:** `homebrew.onActivation` has `cleanup = "zap"`, `autoUpdate = false`, `upgrade = false`; `homebrew.global.autoUpdate = false`, and `homebrew.global.brewfile = true`, so a plain `brew bundle check` compares against the configuration.
- **Trusted taps:** every third-party tap in `nix-homebrew.taps` is written to Homebrew's trust store (`brew trust`) on every switch, before `brew bundle` runs; entries made by hand are dropped. It goes to `~/.homebrew` and to `$XDG_CONFIG_HOME/homebrew` (`darwinApps.homebrew.configHome`, by default home-manager's `xdg.configHome`, else `~/.config`).
- **No `brew shellenv`:** no shell integration from nix-darwin or nix-homebrew. Instead, Homebrew's `bin` and `sbin` go on the system `PATH` after the Nix profiles and before `/usr/bin`, so a tool from Nix wins over the same tool from Homebrew.
- **Updates:** updating is a step of its own: bump the tap inputs (`nix flake update homebrew-core homebrew-cask …`), switch, then `darwin-rebuild-guard brew-upgrade`. Apps that update themselves keep doing so.

## `darwin-rebuild-guard`

```sh
darwin-rebuild-guard [--flake DIR] diff mac1          # build, then: nvd diff, what Homebrew would remove and install
darwin-rebuild-guard [--flake DIR] switch mac1        # build, stop on a downgrade or if Homebrew would remove anything, switch, summary
darwin-rebuild-guard brew-upgrade                     # brew upgrade, then what went from which version to which
darwin-rebuild-guard [--flake DIR] brew-news old.lock # formulae and casks new in the taps since an older flake.lock
```

Before `switch`, the same dry run as `diff` (`brew bundle cleanup --zap` against the new system's Brewfile) decides. If nothing would be removed, it goes on. If something would be, it lists it and asks `[y/N]` on a terminal; without a terminal it stops. `DARWIN_REBUILD_ALLOW_REMOVALS=1` lets it go on without asking. A downgrade stops it the same way: when nvd lists a package going to an older version (`[D.]`, typically a switch from a checkout that lacks a newer pin such as a beta), it lists them and asks `[y/N]` on a terminal, without a terminal it stops; `DARWIN_REBUILD_ALLOW_DOWNGRADES=1` lets it go on. It runs on the Mac, also as root over SSH (`sudo` with `SUDO_USER` set). Homebrew then runs as the user who owns it. `brew-news` stands in for the list `brew update` prints, which never runs with pinned taps: it compares every `github:<owner>/homebrew-<name>` input of the two lock files. `BREW` overrides the brew binary (default `/opt/homebrew/bin/brew`).

## `apps`

```sh
apps [term]                       # one round: search, add or remove what you pick, ctrl-s: switch and commit
apps install htop --formula       # like brew install: exact names, switch, commit
apps uninstall firefox            # like brew uninstall: one y/N, switch, commit (a cask is zapped)
apps list                         # what the apps file declares
apps search ripgrep               # the search, printed
```

The search is online: search.nixos.org, formulae.brew.sh and the iTunes Search API. A pick is checked against the flake's pins before it is added. A nixpkgs package must exist in the host's nixpkgs and be available and free there. A cask or formula must exist in the pinned tap; if it does not, `apps` offers to bump that tap input. A fully qualified `owner/tap/name` from a tap that is not pinned yet is looked up on GitHub: `apps` shows who publishes the tap and what it downloads, then asks before it adds the tap as a flake input and to the host configuration.

Commits touch only the apps file (and `flake.lock`, `flake.nix` and the host configuration for a bump or a new tap, each its own commit), and only when those files had no changes before. On the host itself the commit follows a successful switch.

`apps` works on `--repo`, else on the git checkout around the current directory, else on `$DARWIN_APPS_REPO`, and only on one with a `.darwin-apps.json` at its root. All keys are optional; [examples/darwin-apps.json](examples/darwin-apps.json) shows the common ones:

| Key | Default | Meaning |
|---|---|---|
| `appsFile` | `hosts/{host}/apps.json` | Where a host's apps file is |
| `hostConfig` | `hosts/{host}/configuration.nix` | Where a new tap's `nix-homebrew.taps` line goes (after the last one there) |
| `nixpkgsInput` | `nixpkgs` | The flake input the hosts' nixpkgs comes from |
| `switch` | `["darwin-rebuild-guard", "--flake", "{repo}", "switch", "{host}"]` | How to switch a host |
| `diff` | `["darwin-rebuild-guard", "--flake", "{repo}", "diff", "{host}"]` | How to show what a switch would change |
| `defaultHost` | `null` (this Mac's `LocalHostName`) | The host without `--host` |
| `masCountry` | `us` | The App Store country the search asks |

New tap inputs are written in the form `<name> = { url = "github:<owner>/homebrew-<tap>"; flake = false; };`, after the last tap input of that form in `flake.nix`.

## Checks

`nix flake check` on aarch64-darwin. Nothing is installed:

- `modules`: nix-darwin systems built from the example file, with stand-ins for nix-homebrew's and home-manager's options. They check what each source becomes, that a broken file and `user` without home-manager do not evaluate, and every part of the policy.
- `schema`: the schema has the same sources, fields and scopes as the module ([lib/spec.nix](lib/spec.nix)). The example passes it, the broken example does not.
- `rebuild`: `darwin-rebuild-guard` with stand-ins for `nix`, `nvd`, `brew` and `sudo`. It checks that a removal stops the switch, that `DARWIN_REBUILD_ALLOW_REMOVALS=1` lets it through, the same for a downgrade and `DARWIN_REBUILD_ALLOW_DOWNGRADES=1`, that a clean switch goes on, and what `brew-news` prints.
- `darwin-apps`, `darwin-rebuild-guard`: building them runs the tool's unit tests and shellcheck.

What a real switch does to Homebrew and the App Store needs a real Mac.

## Credits

The search.nixos.org credentials in `tool/apps.py` are the public read-only ones of its own frontend, [NixOS/nixos-search `frontend/src/index.js`](https://github.com/NixOS/nixos-search/blob/faba12c6846a99792e5cdb03ce9fb90508e4f430/frontend/src/index.js#L41-L44) (MIT).

## License

MIT
