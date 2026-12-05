#!/usr/bin/env bash
# darwin-rebuild-guard - build, compare and switch a nix-darwin host, and
# keep Homebrew's zap cleanup from removing anything unasked. Runs ON the
# Mac, against a flake (--flake, default: the current directory).
#
#   darwin-rebuild-guard [--flake DIR] diff   <host>   build, then show what a switch would change
#   darwin-rebuild-guard [--flake DIR] switch <host>   build, switch, then summarise what changed
#   darwin-rebuild-guard brew-upgrade                  `brew upgrade` with the same summary
#   darwin-rebuild-guard [--flake DIR] brew-news <old flake.lock>
#                                                      new formulae and casks in the taps since then
#
# "What changed" is two things: the Nix closure (nvd: packages added,
# removed, version bumps) and Homebrew (formulae on request and casks,
# compared before/after; Mac App Store apps are not in that summary).
# Homebrew parts are skipped on a host without Homebrew.
#
# `brew-news` stands in for the "New Formulae / New Casks" list of
# `brew update`, which never runs when the taps are flake inputs
# (nix-homebrew with mutableTaps = false): it compares every tap input -
# a github:<owner>/homebrew-<name> repository - of an older flake.lock
# with the flake's current one and lists the .rb files that appeared, with
# their `desc`. Renames (formula_renames.json, cask_renames.json) are not
# new and left out.
#
# A switch never removes anything without asking: with
# homebrew.onActivation.cleanup = "zap" the switch uninstalls whatever is
# installed but not declared - casks with their app data, and Mac App
# Store apps too. Before the switch, the same dry run `diff` shows
# decides: nothing to remove - go on; something - list it, then ask [y/N]
# when there is a terminal, otherwise stop.
# DARWIN_REBUILD_ALLOW_REMOVALS=1 lets it go on without asking. Usually the
# fix is the other way round: declare what is missing.
#
# Nor does a switch downgrade a package without asking: when nvd lists a
# downgrade ([D.] - typically a switch from a checkout that lacks a newer
# pin, such as a beta), it stops the same way, [y/N] on a terminal,
# otherwise not switched. DARWIN_REBUILD_ALLOW_DOWNGRADES=1 lets it go on.
#
# BREW overrides the brew binary (default /opt/homebrew/bin/brew).
set -euo pipefail

# Non-interactive ssh and sudo do not have the nix-darwin profile on PATH;
# nvd and jq come first, from the package.
export PATH="${DARWIN_REBUILD_GUARD_PATH:+$DARWIN_REBUILD_GUARD_PATH:}/run/current-system/sw/bin:/nix/var/nix/profiles/default/bin:$PATH"
export HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_ENV_HINTS=1

usage="usage: darwin-rebuild-guard [--flake DIR] diff|switch <host> | brew-upgrade | brew-news <old flake.lock>"
flake=.
if [ "${1:-}" = --flake ]; then
  flake=${2:?$usage}
  shift 2
fi
action=${1:?$usage}
host=${2:-}
brew=${BREW:-/opt/homebrew/bin/brew}
bold=$'\e[1m' red=$'\e[31m' green=$'\e[32m' yellow=$'\e[33m' off=$'\e[0m'

# Homebrew as the user who owns it, also when this script runs under sudo.
brewu() {
  if [ "$(id -u)" = 0 ] && [ -n "${SUDO_USER:-}" ]; then sudo -u "$SUDO_USER" -H env HOMEBREW_NO_AUTO_UPDATE=1 "$brew" "$@"
  else "$brew" "$@"; fi
}

# One line per installed item: "formula <name>" / "cask <name>", sorted.
snapshot() {
  [ -x "$brew" ] || return 0
  { brewu leaves --installed-on-request | sed 's/^/formula /'
    brewu list --cask -1 | sed 's/^/cask /'; } | sort
}
# Same with versions, for upgrades.
versions() {
  [ -x "$brew" ] || return 0
  { brewu list --formula --versions | sed 's/^/formula /'
    brewu list --cask --versions | sed 's/^/cask /'; } | sort
}

summary() { # $1 before, $2 after (files)
  local removed added
  removed=$(comm -23 "$1" "$2"); added=$(comm -13 "$1" "$2")
  echo "${bold}Homebrew${off}"
  [ -n "$removed" ] && sed "s/^/  ${red}- /; s/\$/${off}/" <<<"$removed"
  [ -n "$added" ] && sed "s/^/  ${green}+ /; s/\$/${off}/" <<<"$added"
  [ -z "$removed$added" ] && echo "  unchanged"
  return 0
}

# "owner repo rev" of every tap input (a github:<owner>/homebrew-<name>
# repository) of a flake.lock.
tap_revs() {
  jq -r '.nodes as $n | $n.root.inputs[] | strings | $n[.].locked
    | select(.type == "github" and (.repo | startswith("homebrew-")))
    | "\(.owner) \(.repo) \(.rev)"' "$1"
}

tap_source() { # $1 owner, $2 repo, $3 rev -> store path
  nix flake prefetch --json "github:$1/$2/$3" | jq -r .storePath
}

# "<kind> <name><TAB><file>" per formula and cask of a tap checkout, sorted.
# Formulae live in Formula/ or HomebrewFormula/, else at the top level
# - the same lookup as Homebrew's Tap#formula_dir.
tap_items() {
  (cd "$1"
   { find Casks -name '*.rb' 2>/dev/null || true; } | awk -F/ '{n=$NF; sub(/\.rb$/, "", n); print "cask " n "\t" $0}'
   if [ -d Formula ] || [ -d HomebrewFormula ]; then find Formula HomebrewFormula -name '*.rb' 2>/dev/null || true
   else find . -maxdepth 1 -name '*.rb'; fi | awk -F/ '{n=$NF; sub(/\.rb$/, "", n); print "formula " n "\t" $0}'
  ) | sort
}

# Prints "<kind> <full name>: <desc><TAB><homepage>" for each item new in
# one tap - desc and homepage as `brew info` shows them, from the .rb file.
tap_news() { # $1 owner, $2 repo, $3 old rev, $4 new rev
  local old new prefix renamed kind name file desc homepage
  old=$(tap_source "$1" "$2" "$3"); new=$(tap_source "$1" "$2" "$4")
  # Homebrew's own taps print bare names, others as owner/tap/name.
  prefix=""
  [ "$1" = Homebrew ] || prefix="$(tr '[:upper:]' '[:lower:]' <<<"$1")/${2#homebrew-}/"
  renamed=$(cat "$new"/formula_renames.json "$new"/cask_renames.json 2>/dev/null | jq -r '.[]' || true)
  join -t $'\t' -v 2 <(tap_items "$old" | cut -f1) <(tap_items "$new") \
    | while IFS=$'\t' read -r kind_name file; do
        kind=${kind_name%% *}; name=${kind_name#* }
        grep -qxF "$name" <<<"$renamed" && continue
        desc=$(sed -n 's/^  desc "\(.*\)"$/\1/p' "$new/$file" | head -n1)
        homepage=$(sed -n 's/^  homepage "\(.*\)"$/\1/p' "$new/$file" | head -n1)
        printf '%s\t%s\n' "$kind $prefix$name${desc:+: $desc}" "$homepage"
      done
}

# One item per line from tap_news, the homepage indented below it.
print_news() { awk -F'\t' '{print "  " $1; if ($2 != "") print "    " $2}'; }

build() {
  nix build --no-link --print-out-paths "$flake#darwinConfigurations.$host.system"
}

# The Brewfile the new system would apply, if it uses Homebrew at all.
brewfile_of() { grep -o "/nix/store/[a-z0-9]*-Brewfile" "$1/activate" 2>/dev/null | head -n1 || true; }

# Stop before a switch that would downgrade a package (see the top).
guard_downgrades() { # $1 file with nvd's diff output
  local downgrades answer
  downgrades=$(sed 's/\x1b\[[0-9;]*m//g' "$1" | grep -E '^\[D' | sed 's/^/  /' || true)
  [ -n "$downgrades" ] || return 0
  echo "${bold}${red}Nix - the switch would downgrade${off}"
  echo "$downgrades"
  if [ "${DARWIN_REBUILD_ALLOW_DOWNGRADES:-}" = 1 ]; then
    echo "${yellow}DARWIN_REBUILD_ALLOW_DOWNGRADES=1 - going ahead.${off}"
    return 0
  fi
  if [ -t 0 ]; then
    read -r -p "Downgrade these? [y/N] " answer
    case $answer in [yY]*) return 0 ;; esac
  fi
  echo "${red}Not switched.${off} Switch from a checkout with the newer version, or run again with DARWIN_REBUILD_ALLOW_DOWNGRADES=1." >&2
  exit 1
}

# Stop before a switch that would remove something (see the top).
guard_removals() { # $1 new system
  local bf removals answer
  bf=$(brewfile_of "$1")
  [ -n "$bf" ] && [ -x "$brew" ] || return 0
  removals=$(brewu bundle cleanup --zap --file="$bf" || true)
  grep -q '^Would' <<<"$removals" || return 0
  echo "${bold}${red}Homebrew - the switch would remove (zap: with the app's data)${off}"
  grep -v 'brew bundle cleanup --force' <<<"$removals" | sed 's/^/  /'
  if [ "${DARWIN_REBUILD_ALLOW_REMOVALS:-}" = 1 ]; then
    echo "${yellow}DARWIN_REBUILD_ALLOW_REMOVALS=1 - going ahead.${off}"
    return 0
  fi
  if [ -t 0 ]; then
    read -r -p "Remove all of these? [y/N] " answer
    case $answer in [yY]*) return 0 ;; esac
  fi
  echo "${red}Not switched.${off} Declare them in $host's configuration, or run again with DARWIN_REBUILD_ALLOW_REMOVALS=1." >&2
  exit 1
}

case $action in
  diff)
    new=$(build)
    echo "${bold}Nix${off}"
    nvd diff /run/current-system "$new"
    bf=$(brewfile_of "$new")
    if [ -n "$bf" ] && [ -x "$brew" ]; then
      echo "${bold}Homebrew - would be removed (zap: with the app's data)${off}"
      brewu bundle cleanup --zap --file="$bf" | sed 's/^/  /' || true
      echo "${bold}Homebrew - would be installed${off}"
      brewu bundle check --verbose --no-upgrade --file="$bf" | grep -v "^The Brewfile's dependencies are satisfied" | sed 's/^/  /' || true
    elif [ -n "$bf" ]; then
      echo "${yellow}Homebrew is not installed yet - the switch installs it and every cask.${off}"
    fi
    ;;

  switch)
    tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
    snapshot > "$tmp/before"
    new=$(build)
    echo "${bold}Nix${off}"
    # Colours only on a terminal, as nvd would choose itself without tee.
    color=never; [ -t 1 ] && color=always
    nvd --color "$color" diff /run/current-system "$new" | tee "$tmp/nvd"
    guard_downgrades "$tmp/nvd"
    guard_removals "$new"
    if [ "$(id -u)" = 0 ]; then "$new/sw/bin/darwin-rebuild" switch --flake "$flake#$host"
    else sudo "$new/sw/bin/darwin-rebuild" switch --flake "$flake#$host"; fi
    snapshot > "$tmp/after"
    if [ -x "$brew" ]; then summary "$tmp/before" "$tmp/after"; fi
    ;;

  brew-upgrade)
    [ -x "$brew" ] || { echo "no Homebrew on this host" >&2; exit 1; }
    tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
    versions > "$tmp/before"
    # brew exits non-zero on any error during the run, even when the
    # upgrade itself succeeded (e.g. a cask's service hook failing), so
    # still show what changed and pass the exit code on afterwards.
    rc=0
    brewu upgrade || rc=$?
    versions > "$tmp/after"
    echo "${bold}Homebrew - upgraded${off}"
    join -j1 <(awk '{print $1"/"$2, $NF}' "$tmp/before") <(awk '{print $1"/"$2, $NF}' "$tmp/after") \
      | awk -v g="$green" -v o="$off" '$2 != $3 {printf "  %s%s %s -> %s%s\n", g, $1, $2, $3, o; n++} END {if (!n) print "  nothing to upgrade"}'
    if [ "$rc" -ne 0 ]; then
      echo "${yellow}brew upgrade reported errors (exit $rc), see above${off}" >&2
      exit "$rc"
    fi
    ;;

  brew-news)
    old_lock=${2:?$usage}
    export LC_ALL=C # sort and join must agree on the order
    news=$(join <(tap_revs "$old_lock" | awk '{print $1"/"$2, $3}' | sort) \
                <(tap_revs "$flake/flake.lock" | awk '{print $1"/"$2, $3}' | sort) \
      | while read -r tap old new; do
          [ "$old" = "$new" ] || tap_news "${tap%/*}" "${tap#*/}" "$old" "$new"
        done)
    formulae=$(sed -n 's/^formula //p' <<<"$news"); casks=$(sed -n 's/^cask //p' <<<"$news")
    echo "${bold}Homebrew - new formulae${off}"
    if [ -n "$formulae" ]; then print_news <<<"$formulae"; else echo "  none"; fi
    echo "${bold}Homebrew - new casks${off}"
    if [ -n "$casks" ]; then print_news <<<"$casks"; else echo "  none"; fi
    ;;

  *) echo "$usage" >&2; exit 1 ;;
esac
