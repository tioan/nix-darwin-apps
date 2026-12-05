# darwin-rebuild-guard with stand-ins for nix, nvd, brew, sudo and the new
# system: the zap guard stops a switch that would remove something unless
# allowed, goes ahead when nothing would be removed, the downgrade guard
# stops a switch that nvd lists a downgrade for unless allowed, and brew-news lists
# what is new in a tap between two flake.locks.
{
  pkgs,
  darwin-rebuild-guard,
}:

pkgs.runCommand "darwin-rebuild-guard-tests"
  {
    nativeBuildInputs = [ pkgs.jq ];
  }
  ''
    set -euo pipefail
    script=${darwin-rebuild-guard}/libexec/darwin-rebuild-guard/rebuild.sh
    fake=$PWD/fake; mkdir -p "$fake"

    # A tap at two revisions: rev2 adds a cask and a formula, and renames one.
    mkdir -p taps/rev1/Casks taps/rev2/Casks taps/rev2/Formula
    printf 'cask "old" do\n  desc "Was here"\nend\n' > taps/rev1/Casks/old.rb
    cp taps/rev1/Casks/old.rb taps/rev2/Casks/old.rb
    printf 'cask "widget" do\n  desc "A new widget"\n  homepage "https://widget.example/"\nend\n' > taps/rev2/Casks/widget.rb
    printf 'class Gadget < Formula\n  desc "A new gadget"\nend\n' > taps/rev2/Formula/gadget.rb
    printf 'cask "renamed" do\nend\n' > taps/rev2/Casks/renamed.rb
    echo '{"old-name": "renamed"}' > taps/rev2/cask_renames.json
    lock() {
      jq -n --arg rev "$1" '{nodes: {root: {inputs: {tools: "tools"}},
        tools: {locked: {type: "github", owner: "Example", repo: "homebrew-tools", rev: $rev}}}}'
    }
    mkdir flake
    lock rev1 > old.lock
    lock rev2 > flake/flake.lock

    # The new system and its Brewfile, as `nix build` would print it.
    mkdir -p system/sw/bin
    echo 'brew bundle --file=/nix/store/0000000000000000000000000000000a-Brewfile' > system/activate
    printf '#!/bin/sh\necho "switched: $*"\n' > system/sw/bin/darwin-rebuild
    chmod +x system/sw/bin/darwin-rebuild

    cat > "$fake/nix" <<EOF
    #!/bin/sh
    case "\$1 \$2" in
      "build --no-link") echo "$PWD/system" ;;
      "flake prefetch") rev=\''${4##*/}; echo "{\"storePath\": \"$PWD/taps/\$rev\"}" ;;
      *) echo "unexpected: nix \$*" >&2; exit 1 ;;
    esac
    EOF
    printf '#!/bin/sh\necho "nvd $*"\n[ -z "$NVD_OUT" ] || printf "%%b\\n" "$NVD_OUT"\n' > "$fake/nvd"
    printf '#!/bin/sh\n"$@"\n' > "$fake/sudo"
    cat > "$fake/brew" <<'EOF'
    #!/bin/sh
    case "$1 $2" in
      "bundle cleanup") [ -n "$REMOVE" ] && printf 'Would uninstall casks:\n%s\n' "$REMOVE"; exit 0 ;;
      "leaves --installed-on-request") echo htop ;;
      "list --cask") echo firefox; [ -n "$REMOVE" ] && echo "$REMOVE" ;;
    esac
    exit 0
    EOF
    chmod +x "$fake"/*

    guard() { DARWIN_REBUILD_GUARD_PATH=$fake:${pkgs.jq}/bin BREW=$fake/brew "$script" "$@" < /dev/null; }

    # Something would be removed: no switch, exit 1.
    if REMOVE=oldapp guard --flake flake switch mac1 > out 2>&1; then
      cat out; echo "switched despite a removal" >&2; exit 1
    fi
    grep -q 'would remove' out
    grep -q '  oldapp' out
    grep -q 'Not switched' out
    absent() { if grep -q "$1" out; then cat out; echo "unexpected: $1" >&2; exit 1; fi; }
    absent 'switched:'

    # Allowed: it switches.
    REMOVE=oldapp DARWIN_REBUILD_ALLOW_REMOVALS=1 guard --flake flake switch mac1 > out 2>&1 || { cat out; exit 1; }
    grep -q 'switched: switch --flake flake#mac1' out

    # Nothing to remove: it switches without asking.
    guard --flake flake switch mac1 > out 2>&1 || { cat out; exit 1; }
    grep -q 'switched: switch --flake flake#mac1' out
    grep -q 'nvd --color never diff /run/current-system' out

    # A downgrade (coloured, as nvd prints it on a terminal): no switch.
    down='\033[1m[D.]\033[0m  #1  hyprmac  0.30.0-beta.4 -> 0.29.0'
    if NVD_OUT="$down" guard --flake flake switch mac1 > out 2>&1; then
      cat out; echo "switched despite a downgrade" >&2; exit 1
    fi
    grep -q 'would downgrade' out
    grep -q '  \[D.\]  #1  hyprmac  0.30.0-beta.4 -> 0.29.0' out
    grep -q 'DARWIN_REBUILD_ALLOW_DOWNGRADES=1' out
    absent 'switched:'

    # Allowed: it switches.
    NVD_OUT="$down" DARWIN_REBUILD_ALLOW_DOWNGRADES=1 guard --flake flake switch mac1 > out 2>&1 || { cat out; exit 1; }
    grep -q 'switched: switch --flake flake#mac1' out

    # Upgrades and additions do not stop it.
    NVD_OUT='[U.]  #1  hyprmac  0.29.0 -> 0.30.0\n[A.]  #2  foo  1.0' guard --flake flake switch mac1 > out 2>&1 || { cat out; exit 1; }
    grep -q 'switched: switch --flake flake#mac1' out

    # brew-news: the new cask and formula with desc and homepage, not the
    # renamed one, not the old one.
    guard --flake flake brew-news old.lock > out 2>&1 || { cat out; exit 1; }
    grep -q '  example/tools/widget: A new widget' out
    grep -q '    https://widget.example/' out
    grep -q '  example/tools/gadget: A new gadget' out
    absent renamed
    absent 'Was here'

    touch $out
  ''
