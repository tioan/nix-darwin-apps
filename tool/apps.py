"""darwin-apps - search, add, list and remove the software of a nix-darwin
host: its apps file (JSON, read by the darwinApps module).

  apps [term] [--host h]     one round: search nixpkgs, Homebrew and the Mac
                             App Store (tab: filter the results), add (pin
                             checked) or remove what you pick, change the
                             search, pick again ... then ctrl-s: one switch,
                             one commit; esc: discard
  apps install <name>...     like `brew install`: add the exact name(s),
                             switch without asking, commit. --cask,
                             --formula, --nix or --mas pick the source;
                             found in several, it asks which (enter: the
                             recommended one); no exact match opens the
                             search with the name. --note, --scope (nixpkgs)
  apps uninstall <name>...   (also remove, rm) like `brew uninstall`: one
                             y/N, switch, commit. A cask is zapped - the
                             app AND its data
  apps list | search <term>  what the apps file declares | the search, printed
  apps-list, apps-rm         short forms of `apps list`, `apps rm`
(= darwin-apps ...; --host and --repo go after the subcommand or before it.)

Works from any directory. The flake it changes is --repo, else the git
checkout (or worktree) the current directory is in, else
$DARWIN_APPS_REPO - each only if it has a .darwin-apps.json at its root:
where the apps files and host configurations are, which nixpkgs input
the hosts use, how to switch. Without --host it is the defaultHost from
there, else this Mac's LocalHostName.

Search is online (search.nixos.org, formulae.brew.sh, the iTunes Search
API) - fast and with full-text descriptions. What a switch installs is the
flake's pin, though, so the chosen hit is checked against it: a nixpkgs
package must evaluate in the host's nixpkgs (available, not unfree), a
cask or formula must exist in the pinned tap. A missing cask/formula can
bump that one tap input (own commit); nixpkgs is never bumped here.

Third-party taps: the pinned ones are searched offline, from their pin.
A fully qualified term, `owner/tap/name` (as in `brew install --cask
owner/tap/name`), whose tap is not pinned is looked up on GitHub; picking
it shows who publishes the tap and what it downloads and asks before the
tap is pinned - a flake input in flake.nix, a nix-homebrew.taps line in the
host's configuration, `nix flake lock` - and with that trusted (the
darwinApps.homebrew policy). That is a commit of its own, before the one
of the apps file. A round started with `owner/tap/name` ends as soon as
exactly that is added: summary, switch without asking (unless something
is zapped), commits.

Commits only ever touch the apps file (and flake.lock for a bump,
flake.nix, flake.lock and the host configuration for a new tap, each a
commit of its own), and only if those files had no changes before. With a
switch (only on the host itself) the commit follows a successful switch;
a declined switch commits anyway, a failed one leaves it all uncommitted.
"""

import argparse
import concurrent.futures
import datetime
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import termios
import textwrap
import time
import urllib.error
import urllib.parse
import urllib.request

SYSTEM = "aarch64-darwin"
SOURCES = ["cask", "brew", "mas", "nixpkgs"]
SCOPES = ["user", "system", "font"]

# search.nixos.org's public read-only credentials, as in its own frontend:
# NixOS/nixos-search, frontend/src/index.js (MIT),
# https://github.com/NixOS/nixos-search/blob/faba12c6846a99792e5cdb03ce9fb90508e4f430/frontend/src/index.js#L41-L44
ES_URL = "https://search.nixos.org/backend"
ES_AUTH = ("aWVSALXpZv", "X8gPHnzL52wFEekuxsfQ9cSh")
ES_SCHEMA_FALLBACK = "52"
BREW_API = "https://formulae.brew.sh/api"
ITUNES_URL = "https://itunes.apple.com/search"
# A tap that is not pinned yet: its files and who publishes it.
GITHUB_RAW = "https://raw.githubusercontent.com"
GITHUB_API = "https://api.github.com"

# The repository's settings, at its root; also what marks it as one.
SETTINGS_FILE = ".darwin-apps.json"
DEFAULTS = {
    # Where a host's apps file and configuration are; {host} is the host.
    "appsFile": "hosts/{host}/apps.json",
    "hostConfig": "hosts/{host}/configuration.nix",
    # The flake input the hosts' nixpkgs comes from.
    "nixpkgsInput": "nixpkgs",
    # Commands run in the repository; {host} and {repo} are filled in.
    "switch": ["darwin-rebuild-guard", "--flake", "{repo}", "switch", "{host}"],
    "diff": ["darwin-rebuild-guard", "--flake", "{repo}", "diff", "{host}"],
    # The host without --host; null: this Mac's LocalHostName.
    "defaultHost": None,
    # The App Store country the search asks (ISO 3166-1 alpha-2).
    "masCountry": "us",
}

TIMEOUT = 25
CACHE_TTL = 24 * 3600
LIMIT = 12

TTY = sys.stdout.isatty()


def c(code, s):
    return f"\033[{code}m{s}\033[0m" if TTY else s


def bold(s): return c("1", s)
def red(s): return c("31", s)
def green(s): return c("32", s)
def yellow(s): return c("33", s)
def dim(s): return c("2", s)


class Fail(Exception):
    pass


# --- matching and recommendation (pure, tested) -----------------------------

def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def match_score(term, names, desc=""):
    """0 exact name, 1 prefix, 2 substring, 3 description only, None no match."""
    t = norm(term)
    ns = [norm(n) for n in names if n]
    if not t:
        return None
    if t in ns:
        return 0
    if any(n.startswith(t) for n in ns):
        return 1
    if any(t in n for n in ns):
        return 2
    if term.lower() in (desc or "").lower():
        return 3
    return None


def candidate(source, name, **kw):
    d = {"source": source, "name": name, "title": name, "version": "", "desc": "",
         "homepage": "", "license": "", "info": [], "score": 4, "identity": norm(name)}
    d.update(kw)
    return d


# GUI apps: cask before App Store before nixpkgs (signed, in /Applications,
# update themselves). Command line tools: nixpkgs before a Homebrew formula.
GUI_ORDER = ["cask", "mas", "nixpkgs", "brew"]
CLI_ORDER = ["nixpkgs", "brew"]


def recommend(cands, declared=frozenset()):
    """Group candidates that are the same software, mark the recommended one
    of a group with a choice (star), set kind and declared, and return them
    in display order: best-matching group first, inside a group the
    preferred source."""
    groups = {}
    for cand in cands:
        groups.setdefault(cand["identity"], []).append(cand)
    out = []
    for _, group in sorted(groups.items(), key=lambda kv: (min(x["score"] for x in kv[1]), kv[0])):
        gui = any(x["source"] in ("cask", "mas") for x in group)
        order = GUI_ORDER if gui else CLI_ORDER
        # A disabled or deprecated cask goes last: a disabled cask in
        # homebrew-cask loses to a live one of the same name from a tap.
        group.sort(key=lambda x: (order.index(x["source"]) if x["source"] in order else 9,
                                  bool(x.get("stale")), x["score"], x["name"]))
        for i, x in enumerate(group):
            x["kind"] = "GUI" if gui or x["source"] in ("cask", "mas") else "CLI"
            x["star"] = i == 0 and len(group) > 1 and x["source"] in order
            x["declared"] = (x["source"], x["name"]) in declared
        out.extend(group)
    return out


def parse_nixos(hits, term):
    out = []
    for h in hits:
        s = h.get("_source", {})
        attr = s.get("package_attr_name")
        if not attr:
            continue
        platforms = s.get("package_platforms") or []
        if platforms and SYSTEM not in platforms:
            continue
        pname = s.get("package_pname") or attr
        desc = s.get("package_description") or ""
        score = match_score(term, [attr, pname], desc)
        # Members of package sets (emacsPackages.x, typstPackages.y) are
        # rarely meant: only when their own name matches, and ranked low.
        if "." in attr:
            own = match_score(term, [attr.rsplit(".", 1)[1]])
            if own is None:
                continue
            score = max(own, 3)
        lic = ", ".join(l.get("fullName", "") for l in (s.get("package_license") or []) if l.get("fullName"))
        programs = s.get("package_programs") or []
        out.append(candidate(
            "nixpkgs", attr, title=attr, version=s.get("package_pversion") or "",
            desc=desc, homepage=" ".join(s.get("package_homepage") or []), license=lic,
            identity=norm(pname if "." not in attr else attr),
            score=4 if score is None else score,
            info=[f"programs: {' '.join(programs[:8])}"] if programs else []))
    return out


def parse_nix_search(result, term):
    """`nix search --json` output, the fallback when search.nixos.org is down."""
    out = []
    for key, v in result.items():
        attr = key.split(".", 2)[2] if key.count(".") >= 2 else key
        score = match_score(term, [attr, v.get("pname")], v.get("description"))
        out.append(candidate(
            "nixpkgs", attr, version=v.get("version", ""), desc=v.get("description", ""),
            identity=norm(v.get("pname") or attr), score=4 if score is None else score))
    return sorted(out, key=lambda x: x["score"])[:LIMIT]


def parse_casks(casks, term):
    out = []
    for k in casks:
        names = [k.get("token")] + (k.get("name") or [])
        score = match_score(term, names, k.get("desc"))
        if score is None:
            continue
        info = []
        if k.get("deprecated"):
            info.append("deprecated: " + str(k.get("deprecation_reason")))
        if k.get("disabled"):
            info.append("disabled: " + str(k.get("disable_reason")))
        out.append(candidate(
            "cask", k.get("full_token") or k["token"], title=", ".join(k.get("name") or []),
            version=str(k.get("version") or ""), desc=k.get("desc") or "",
            homepage=k.get("homepage") or "", identity=norm(k["token"]), score=score, info=info,
            stale=bool(k.get("deprecated") or k.get("disabled"))))
    return sorted(out, key=lambda x: (x["score"], x["name"]))[:LIMIT]


def parse_formulae(formulae, term):
    out = []
    for f in formulae:
        score = match_score(term, [f.get("name")] + (f.get("aliases") or []), f.get("desc"))
        if score is None:
            continue
        info = ["deprecated"] if f.get("deprecated") else []
        out.append(candidate(
            "brew", f.get("full_name") or f["name"], version=(f.get("versions") or {}).get("stable") or "",
            desc=f.get("desc") or "", homepage=f.get("homepage") or "", license=f.get("license") or "",
            identity=norm(f["name"]), score=score, info=info))
    return sorted(out, key=lambda x: (x["score"], x["name"]))[:LIMIT]


def parse_itunes(results, term):
    out = []
    for r in results:
        if "trackId" not in r:
            continue
        name = r.get("trackName", "")
        score = match_score(term, [name], r.get("description", "")[:500])
        out.append(candidate(
            "mas", name, version=r.get("version", ""), desc=(r.get("description") or "").split("\n")[0][:300],
            homepage=r.get("trackViewUrl", ""), identity=norm(name), score=4 if score is None else score,
            id=r["trackId"],
            info=[f"id: {r['trackId']}", f"price: {r.get('formattedPrice', '?')}", f"seller: {r.get('sellerName', '?')}"]))
    return out


def cask_version(rb_text):
    m = re.search(r'^\s*version\s+"([^"]+)"', rb_text, re.M)
    return m.group(1) if m else ""


# --- third-party taps (pure, tested) ----------------------------------------
# A tap is keyed as nix-homebrew.taps keys it, "owner/homebrew-name"; Homebrew
# itself says "owner/name". the apps file names a cask or formula from a tap
# "owner/homebrew-name/token", like example/homebrew-tap/meshd-ui.

def tap_of(name):
    """"owner/name/token" or "owner/homebrew-name/token" -> "owner/homebrew-name",
    anything else (homebrew-core, homebrew-cask) -> None."""
    parts = name.split("/")
    if len(parts) != 3 or not all(parts):
        return None
    owner, repo = parts[0], parts[1]
    return f"{owner}/{repo if repo.startswith('homebrew-') else 'homebrew-' + repo}"


def qualified(name):
    """The apps file's name: "acme/conductor/conductor" -> "acme/homebrew-conductor/conductor"."""
    tap = tap_of(name)
    return f"{tap}/{name.split('/')[-1]}" if tap else name


def tap_input_name(tap):
    """The flake input for a tap: example/homebrew-tap -> example-tap,
    acme/homebrew-conductor -> acme-conductor-tap."""
    owner, repo = tap.split("/")
    rest = repo[len("homebrew-"):]
    name = f"{owner}-tap" if rest == "tap" else f"{owner}-{rest}-tap"
    name = re.sub(r"[^a-z0-9-]+", "-", name.lower())
    return name if re.match(r"[a-z]", name) else "tap-" + name


def third_party(taps):
    return {k: v for k, v in taps.items() if not k.startswith("homebrew/")}


def rb_field(text, field):
    m = re.search(rf'^\s*{field}\s+"([^"]+)"', text, re.M)
    return m.group(1) if m else ""


def rb_urls(text):
    return re.findall(r'^\s*url\s+"([^"]+)"', text, re.M)


def parse_rb(kind, name, text, term):
    """A cask or formula file from a tap as a candidate (None: no match)."""
    token = name.split("/")[-1]
    title = rb_field(text, "name") if kind == "cask" else ""
    desc = rb_field(text, "desc")
    score = match_score(term, [token, title], desc)
    if score is None:
        return None
    version = cask_version(text)
    if not version and rb_urls(text):
        m = re.search(r"[-_/v](\d+(?:\.\d+)+)", rb_urls(text)[0])
        version = m.group(1) if m else ""
    stale = re.search(r"^\s*(disable|deprecate)!", text, re.M)
    info = [f"tap: {tap_of(name)}"] + [f"downloads: {u}" for u in rb_urls(text)]
    if stale:
        info.append(f"{stale.group(1)}d")
    return candidate("cask" if kind == "cask" else "brew", name, title=title or name, version=version, desc=desc,
                     homepage=rb_field(text, "homepage"), identity=norm(token), score=score, info=info,
                     stale=bool(stale))


# Where Homebrew looks for them in a tap: casks in Casks/ (homebrew-cask
# shards it by letter), formulae in Formula/, HomebrewFormula/ or the top
# level (a tap with only <name>.rb in its root).
TAP_DIRS = {"cask": ["Casks", "Casks/*"], "brew": ["Formula", "Formula/*", "HomebrewFormula", "."]}


def tap_files(path, kind, token="*"):
    return sorted(f for d in TAP_DIRS[kind] for f in glob.glob(os.path.join(path, d, f"{token}.rb")))


def search_taps(taps, term):
    """The pinned third-party taps, offline: {tap: store path} as
    nix-homebrew.taps has them."""
    out = []
    for tap, path in sorted(third_party(taps).items()):
        for kind in ("cask", "brew"):
            for f in tap_files(path, kind):
                token = os.path.basename(f)[:-3]
                with open(f) as fh:
                    x = parse_rb(kind, f"{tap}/{token}", fh.read(), term)
                if x:
                    out.append(x)
    return sorted(out, key=lambda x: (x["score"], x["name"]))[:LIMIT]


def insert_after_last(text, pattern, lines):
    """text with lines added after the last line matching pattern, indented
    like it; None if no line matches."""
    found = list(re.finditer(rf"^([ \t]*){pattern}.*\n", text, re.M))
    if not found:
        return None
    m = found[-1]
    block = "".join(m.group(1) + l + "\n" if l else "\n" for l in lines)
    return text[:m.end()] + block + text[m.end():]


def flake_with_tap(text, tap, inp, comment):
    """flake.nix with the tap as an input, after the last tap input."""
    if re.search(rf"^\s*{re.escape(inp)}(\.url)?\s*=", text, re.M):
        return None
    line = f'{inp} = {{ url = "github:{tap}"; flake = false; }};'
    return insert_after_last(text, r'[\w-]+ = \{ url = "github:[^"/]+/homebrew-[^"]+"; flake = false; \};',
                             [f"# {l}" for l in textwrap.wrap(comment, 72)] + [line])


def config_with_tap(text, tap, inp):
    """The host's configuration.nix with the tap in nix-homebrew.taps, after
    the last tap there."""
    return insert_after_last(text, r'nix-homebrew\.taps\."[^"]+" = inputs\.[\w-]+;',
                             [f'nix-homebrew.taps."{tap}" = inputs.{inp};'])


# --- the apps file ----------------------------------------------------------

def dump(apps):
    return json.dumps(apps, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def declared_set(apps):
    return frozenset((s, n) for s in SOURCES for n in apps.get(s, {}))


def find_entries(apps, name):
    return [(s, n) for s in SOURCES for n in apps.get(s, {}) if n == name or n.lower() == name.lower()]


# --- online search ----------------------------------------------------------

def xdg_dir(var, default):
    """$var if it holds an absolute path, else ~/<default>: the XDG Base
    Directory spec treats an unset, empty or relative value as unset."""
    value = os.environ.get(var, "")
    return value if os.path.isabs(value) else os.path.join(os.path.expanduser("~"), default)


def cache_dir():
    d = os.path.join(xdg_dir("XDG_CACHE_HOME", ".cache"), "darwin-apps")
    os.makedirs(d, exist_ok=True)
    return d


def http(url, data=None, auth=None, headers=None):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "darwin-apps", **(headers or {})})
    if auth:
        import base64
        req.add_header("Authorization", "Basic " + base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode())
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read()


def cached(name, fetch):
    path = os.path.join(cache_dir(), name)
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < CACHE_TTL:
        with open(path, "rb") as f:
            return f.read()
    try:
        body = fetch()
    except Exception:
        if os.path.exists(path):  # stale beats nothing
            with open(path, "rb") as f:
                return f.read()
        raise
    with tempfile.NamedTemporaryFile(dir=cache_dir(), delete=False) as f:
        f.write(body)
    os.replace(f.name, path)
    return body


def es_schema_version():
    """The index name carries the frontend's mapping version; read it from
    the frontend so a new version does not break the search."""
    def fetch():
        html = http("https://search.nixos.org/packages").decode()
        for js in re.findall(r'src="(/static/js/index[^"]*\.js)"', html):
            m = re.search(r'elasticsearchMappingSchemaVersion:parseInt\("(\d+)"\)',
                          http("https://search.nixos.org" + js).decode())
            if m:
                return m.group(1).encode()
        raise Fail("no schema version in search.nixos.org's frontend")
    try:
        return cached("es-schema-version", fetch).decode().strip()
    except Exception:
        return ES_SCHEMA_FALLBACK


def search_nixos(term, release):
    index = f"latest-{es_schema_version()}-nixos-{release}"
    body = {
        "size": 25,
        "query": {"bool": {
            "filter": [{"term": {"type": {"value": "package"}}}],
            "should": [
                {"term": {"package_attr_name": {"value": term.lower(), "boost": 100}}},
                {"multi_match": {"query": term, "type": "best_fields", "fuzziness": "AUTO",
                                 "fields": ["package_attr_name^9", "package_pname^6",
                                            "package_description^1.3", "package_longDescription"]}},
                {"wildcard": {"package_attr_name": {"value": f"*{term.lower()}*", "case_insensitive": True}}},
            ],
            "minimum_should_match": 1,
        }},
    }
    raw = http(f"{ES_URL}/{index}/_search", data=json.dumps(body).encode(), auth=ES_AUTH,
               headers={"Content-Type": "application/json"})
    return parse_nixos(json.loads(raw)["hits"]["hits"], term)[:LIMIT]


def search_nix_local(repo, term):
    r = subprocess.run(["nix", "search", "--json", "--inputs-from", repo, settings(repo)["nixpkgsInput"], term],
                       capture_output=True, text=True, cwd=repo, timeout=600)
    if r.returncode != 0:
        raise Fail(r.stderr.strip().splitlines()[-1] if r.stderr.strip() else "nix search failed")
    return parse_nix_search(json.loads(r.stdout or "{}"), term)


CASK_FIELDS = ["token", "full_token", "name", "desc", "version", "homepage",
               "deprecated", "deprecation_reason", "disabled", "disable_reason"]
FORMULA_FIELDS = ["name", "full_name", "aliases", "desc", "versions", "homepage", "license", "deprecated"]


def brew_index(kind, fields):
    """formulae.brew.sh's full JSON (cached for a day) cut down to what the
    search reads - the live search loads it on every keystroke."""
    path = os.path.join(cache_dir(), f"{kind}-index.json")
    src = os.path.join(cache_dir(), f"{kind}.json")
    if (os.path.exists(src) and time.time() - os.path.getmtime(src) < CACHE_TTL
            and os.path.exists(path) and os.path.getmtime(path) >= os.path.getmtime(src)):
        with open(path) as f:
            return json.load(f)
    raw = cached(f"{kind}.json", lambda: http(f"{BREW_API}/{kind}.json"))
    index = [{k: x.get(k) for k in fields} for x in json.loads(raw)]
    with tempfile.NamedTemporaryFile("w", dir=cache_dir(), delete=False) as f:
        json.dump(index, f)
    os.replace(f.name, path)
    return index


def search_brew(term):
    return parse_casks(brew_index("cask", CASK_FIELDS), term) + parse_formulae(brew_index("formula", FORMULA_FIELDS), term)


def search_mas(term, country="us"):
    q = urllib.parse.urlencode({"term": term, "entity": "macSoftware", "country": country, "limit": 10})
    return parse_itunes(json.loads(http(f"{ITUNES_URL}?{q}"))["results"], term)


def fetch_tap_file(tap, token):
    """(kind, text) of token in a tap that is not pinned, from GitHub's
    default branch; None if the tap has no such cask or formula."""
    for kind in ("cask", "brew"):
        for d in TAP_DIRS[kind]:
            path = os.path.normpath(f"{d.replace('*', token[0])}/{token}.rb")
            try:
                return kind, http(f"{GITHUB_RAW}/{tap}/HEAD/{path}").decode()
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
    return None


def search_remote_tap(term, taps):
    """A fully qualified term whose tap is not pinned: that one cask or
    formula, looked up online."""
    tap = tap_of(term.strip())
    if not tap or tap in taps:
        return []
    token = term.strip().split("/")[-1]
    found = fetch_tap_file(tap, token)
    if not found:
        return []
    x = parse_rb(found[0], f"{tap}/{token}", found[1], token)
    if not x:
        return []
    x["unpinned"] = True
    x["info"].insert(0, "tap not pinned - picking it offers to pin (and trust) it")
    return [x]


def tap_report(tap):
    """Who publishes a tap, as lines - shown before it is pinned."""
    owner, repo = tap.split("/")
    try:
        r = json.loads(http(f"{GITHUB_API}/repos/{tap}"))
        o = json.loads(http(f"{GITHUB_API}/users/{owner}"))
    except Exception as e:
        return [red(f"GitHub API unreachable ({e}) - check github.com/{tap} yourself")]
    verified = ""
    if o.get("type") == "Organization":
        try:
            verified = " (verified)" if json.loads(http(f"{GITHUB_API}/orgs/{owner}")).get("is_verified") else " (not verified)"
        except Exception:
            pass
    lines = [f"publisher: {o.get('name') or owner} - GitHub {o.get('type', '?').lower()} {owner}{verified}"
             + (f", {o['blog']}" if o.get("blog") else ""),
             f"repository: github.com/{tap}" + (" - a fork" if r.get("fork") else "")
             + f", created {str(r.get('created_at'))[:10]}, last push {str(r.get('pushed_at'))[:10]},"
             f" {r.get('stargazers_count', 0)} stars"]
    if r.get("description"):
        lines.append(f"description: {r['description']}")
    return lines


def search_all(repo, term, release, taps=None):
    """taps: nix-homebrew.taps as {tap: store path}. A fully qualified term
    (owner/tap/name) searches the other sources for its name."""
    taps = taps or {}
    short = term.strip().split("/")[-1] if tap_of(term.strip()) else term
    jobs = {"nixpkgs": lambda: search_nixos(short, release), "Homebrew": lambda: search_brew(short),
            "App Store": lambda: search_mas(short, settings(repo)["masCountry"])}
    if third_party(taps) or short != term:
        jobs["taps"] = lambda: search_taps(taps, short) + search_remote_tap(term, taps)
    results, status = [], []
    with concurrent.futures.ThreadPoolExecutor() as ex:
        futures = {name: ex.submit(f) for name, f in jobs.items()}
        for name, fut in futures.items():
            try:
                found = fut.result()
                results += found
                status.append(green(f"{name} ✓") + dim(f" {len(found)}"))
            except Exception as e:
                status.append(red(f"{name} ✗") + dim(f" ({e})"))
                if name == "nixpkgs":
                    try:
                        found = search_nix_local(repo, short)
                        results += found
                        status[-1] = yellow("nixpkgs (pin) ✓") + dim(f" {len(found)}")
                    except Exception as e2:
                        status[-1] = red("nixpkgs ✗") + dim(f" ({e2})")
    return results, "  ".join(status)


# --- repo, git, nix ---------------------------------------------------------

def run(cmd, repo, check=True, **kw):
    r = subprocess.run(cmd, cwd=repo, text=True, capture_output=True, **kw)
    if check and r.returncode != 0:
        raise Fail(f"{' '.join(cmd)} failed:\n{r.stderr.strip()}")
    return r


def is_repo(path):
    return os.path.isfile(os.path.join(path, SETTINGS_FILE))


def repo_root(explicit=None):
    """--repo, else the checkout around the current directory (a worktree
    included), else $DARWIN_APPS_REPO - each only with a settings file."""
    if explicit:
        path = os.path.abspath(os.path.expanduser(explicit))
        if not is_repo(path):
            raise Fail(f"{explicit} has no {SETTINGS_FILE}")
        return path
    try:
        r = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
        if r.returncode == 0 and is_repo(r.stdout.strip()):
            return r.stdout.strip()
    except OSError:  # no git
        pass
    env = os.path.expanduser(os.environ.get("DARWIN_APPS_REPO", ""))
    if env and is_repo(env):
        return env
    raise Fail(f"not in a checkout with a {SETTINGS_FILE} and DARWIN_APPS_REPO does not point to one - pass --repo")


_settings = {}


def parse_settings(text):
    """The settings file over the defaults; unknown keys are an error."""
    try:
        data = json.loads(text)
    except ValueError as e:
        raise Fail(f"{SETTINGS_FILE}: {e}")
    if not isinstance(data, dict):
        raise Fail(f"{SETTINGS_FILE} must be a JSON object")
    unknown = sorted(set(data) - set(DEFAULTS) - {"$schema"})
    if unknown:
        raise Fail(f"{SETTINGS_FILE}: unknown key(s) {', '.join(unknown)}")
    out = {**DEFAULTS, **data}
    for key in ("switch", "diff"):
        if not (isinstance(out[key], list) and out[key] and all(isinstance(a, str) for a in out[key])):
            raise Fail(f"{SETTINGS_FILE}: {key} must be a non-empty list of strings")
    return out


def settings(repo):
    if repo not in _settings:
        with open(os.path.join(repo, SETTINGS_FILE)) as f:
            _settings[repo] = parse_settings(f.read())
    return _settings[repo]


def host_path(repo, key, host):
    """appsFile / hostConfig of a host, relative to the repository."""
    return settings(repo)[key].replace("{host}", host)


def command(repo, key, host):
    """switch / diff of a host as an argument list."""
    return [a.replace("{host}", host).replace("{repo}", repo) for a in settings(repo)[key]]


def local_host():
    r = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else socket.gethostname().split(".")[0]


def lock_input(repo, owner, name):
    """The root input of flake.lock locked to github:owner/name, or None."""
    with open(os.path.join(repo, "flake.lock")) as f:
        lock = json.load(f)
    for inp, key in lock["nodes"]["root"]["inputs"].items():
        node = lock["nodes"].get(key) if isinstance(key, str) else None
        orig = (node or {}).get("original", {})
        if (orig.get("type") == "github" and orig.get("owner", "").lower() == owner.lower()
                and orig.get("repo", "").lower() == name.lower()):
            return inp
    return None


def ensure_clean(repo, rel):
    if run(["git", "status", "--porcelain", "--", rel], repo).stdout.strip():
        raise Fail(f"{rel} has uncommitted changes - commit or discard them first, "
                   "so the commit of this change contains nothing else")


def nixpkgs_release(repo):
    with open(os.path.join(repo, "flake.lock")) as f:
        lock = json.load(f)
    node = lock["nodes"][lock["nodes"]["root"]["inputs"][settings(repo)["nixpkgsInput"]]]
    m = re.search(r"(\d\d\.\d\d)", node.get("original", {}).get("ref", ""))
    return m.group(1) if m else "unstable"


def is_local(host):
    return local_host().lower() == host.lower()


def nix_eval_json(repo, attr, apply=None):
    cmd = ["nix", "eval", "--json", f"{repo}#{attr}"] + (["--apply", apply] if apply else [])
    return json.loads(run(cmd, repo).stdout)


def validate(repo, host):
    r = run(["nix", "eval", "--raw", f"{repo}#darwinConfigurations.{host}.config.system.build.toplevel.drvPath"],
            repo, check=False)
    return r.returncode == 0, r.stderr


def pinned_taps(repo, host):
    """nix-homebrew.taps of the host: {tap: store path}."""
    return nix_eval_json(repo, f"darwinConfigurations.{host}.config.nix-homebrew.taps",
                         apply='builtins.mapAttrs (n: v: "${v}")')


def check_pin(repo, host, cand):
    """(ok, message, input to bump or None)"""
    src, name = cand["source"], cand["name"]
    if src == "mas":
        return True, "App Store: no pin, the store installs the current version", None
    if src == "nixpkgs":
        info = nix_eval_json(repo, f"darwinConfigurations.{host}.pkgs", apply=(
            "pkgs: let p = pkgs.lib.attrByPath (pkgs.lib.splitString \".\" " + json.dumps(name) + ") null pkgs; in "
            "if p == null || !(pkgs.lib.isDerivation p) then null else { version = p.version or \"\"; "
            "available = p.meta.available or true; unfree = p.meta.unfree or false; broken = p.meta.broken or false; }"))
        if info is None:
            inp = settings(repo)["nixpkgsInput"]
            return False, (f"{name} is not in the pinned {inp} - it comes with the next bump "
                           f"(nix flake update {inp})"), None
        if info["unfree"]:
            return False, f"{name} is unfree and {host} does not allow unfree packages - take the cask instead", None
        if info["broken"] or not info["available"]:
            return False, f"{name} is broken or not available on {SYSTEM} in the pin", None
        return True, f"in the pin: {info['version']}", None
    taps = pinned_taps(repo, host)
    parts = name.split("/")
    short = parts[-1]
    if len(parts) == 3:
        owner, repo_name = parts[0], parts[1]
        tap = taps.get(f"{owner}/{repo_name}") or taps.get(f"{owner}/homebrew-{repo_name}")
        bump = None  # third-party taps are bumped with the other tap inputs
    else:
        key = "homebrew/homebrew-cask" if src == "cask" else "homebrew/homebrew-core"
        tap = taps.get(key)
        bump = lock_input(repo, "Homebrew", key.split("/")[1])
    if not tap:
        return False, f"the tap of {name} is not pinned (nix-homebrew.taps + a flake input)", None
    hits = tap_files(tap, src, short)
    if not hits:
        return False, f"{name} is not in the pinned tap", bump
    version = ""
    if src == "cask":
        with open(hits[0]) as f:
            version = cask_version(f.read())
    return True, "in the pin" + (f": {version}" if version else ""), None


# --- a round of changes (pure, tested) --------------------------------------
# `apps` is one round: search, pick, search again, pick ... and at the end
# one switch and one commit. A round's changes are ops,
# {"op": "add"|"remove", "source", "name", "entry"}, applied to the apps file
# as they are made and reverted when the round is cancelled.

def mark_of(ops, declared, src, name):
    """+ added this round, - removed this round, ✓ declared, "" neither."""
    for o in ops:
        if (o["source"], o["name"]) == (src, name):
            return "+" if o["op"] == "add" else "-"
    return "✓" if (src, name) in declared else ""


def apply_op(apps, op):
    if op["op"] == "add":
        apps.setdefault(op["source"], {})[op["name"]] = op["entry"]
    else:
        del apps[op["source"]][op["name"]]


def revert_op(apps, op):
    apply_op(apps, {**op, "op": "remove" if op["op"] == "add" else "add"})


def describe(op):
    scope = op["entry"].get("scope")
    return f"{op['name']} ({op['source']}{', ' + scope if scope else ''})"


def commit_message(host, ops):
    """One commit per round: the changes in the subject while they fit,
    else counted, with the list in the body."""
    parts = [f"{'add' if o['op'] == 'add' else 'remove'} {describe(o)}" for o in ops]
    subject = f"{host}: " + ", ".join(parts)
    if len(ops) == 1:
        return subject
    if len(subject) > 72:
        adds = sum(o["op"] == "add" for o in ops)
        removes = len(ops) - adds
        counted = [f"add {adds}"] * bool(adds) + [f"remove {removes}"] * bool(removes)
        subject = f"{host}: {' and '.join(counted)} apps"
    return subject + "\n\n" + "\n".join(f"- {p}" for p in parts)


# --- interaction ------------------------------------------------------------

DONE, CANCEL = "__done__", "__cancel__"
# shift-tab cycles the focus field -> Done -> Cancel; tab switches the field
# between the online search and the filter over its results.
FOCUS = ["field", "done", "cancel"]


def ask(prompt, default=False):
    suffix = " [Y/n] " if default else " [y/N] "
    a = input(prompt + suffix).strip().lower()
    return default if not a else a in ("y", "yes", "j", "ja")


def pause():
    input(dim("Enter: back to the list "))


def basket(ops):
    if not ops:
        return dim("this round: nothing yet")
    items = []
    for o in ops:
        if o["op"] == "add":
            items.append(green(f"+ {describe(o)}"))
        else:
            items.append(red(f"− {describe(o)}") + (red(bold(" ZAP")) if o["source"] == "cask" else ""))
    return "this round:  " + "   ".join(items)


def footer(focus):
    out = []
    for key, label, code in (("done", "Done · ctrl-s", "1;7;32"), ("cancel", "Cancel · esc", "1;7;31")):
        btn = f"[ {label} ]"
        out.append(c(code, btn) if focus == key else btn)
    return "  ".join(out) + dim("     shift-tab: buttons")


def line_of(key, x, mark=""):
    star = yellow("★") if x["star"] else " "
    sign = {"+": green("+"), "-": red("−"), "✓": green("✓")}.get(mark, " ")
    text = f"{x['source']:<8} {x['name'][:34]:<34} {x['version'][:14]:<14} {x['kind']:<3}"
    text = {"+": green, "-": lambda s: c("9;31", s)}.get(mark, lambda s: s)(text)
    desc = x["desc"].replace("\t", " ").replace("\n", " ")
    hint = {"✓": "declared · enter removes", "+": "added · enter undoes",
            "-": "removed · enter undoes"}.get(mark)
    return f"{key}\t{sign}{star} {text} {dim(desc[:60])}" + (f"  {yellow(hint)}" if hint else "")


class Round:
    """The state fzf's helpers (_search, _preview, _focus, ...) share with
    the round: a temporary directory with state.json and one result file
    per query."""

    def __init__(self, path, repo=None, host=None, taps=None):
        self.path = path
        if repo is not None:
            os.makedirs(os.path.join(path, "results"), exist_ok=True)
            self.save({"repo": repo, "host": host, "release": nixpkgs_release(repo), "taps": taps or {}, "ops": [],
                       "focus": "field", "mode": "search", "search": "", "filter": ""})

    def load(self):
        with open(os.path.join(self.path, "state.json")) as f:
            return json.load(f)

    def save(self, state):
        with open(os.path.join(self.path, "state.json"), "w") as f:
            json.dump(state, f)

    def update(self, **kw):
        state = self.load()
        state.update(kw)
        self.save(state)

    def results(self, h):
        with open(os.path.join(self.path, "results", f"{h}.json")) as f:
            return json.load(f)

    def candidate(self, key):
        h, i = key.split(":")
        return self.results(h)[int(i)]


def self_cmd():
    return " ".join(shlex.quote(a) for a in [sys.executable, os.path.abspath(__file__)])


def helper_search(rnd):
    """fzf's reload, for the search in the state: the first line is the
    status (--header-lines=1). A query's results are kept for the round, so
    coming back to the list does not search again."""
    st = rnd.load()
    query = st["search"].strip()
    if len(query) < 2:
        print("\t" + dim("type at least 2 characters"))  # --with-nth=2.. applies to the header line too
        return
    with open(os.path.join(st["repo"], host_path(st["repo"], "appsFile", st["host"]))) as f:
        apps = json.load(f)
    declared = declared_set(apps) | {(o["source"], o["name"]) for o in st["ops"]}
    h = hashlib.sha1(query.encode()).hexdigest()[:10]
    raw = os.path.join(rnd.path, "results", f"{h}.raw.json")
    if os.path.exists(raw):
        with open(raw) as f:
            results, status = json.load(f)
    else:
        results, status = search_all(st["repo"], query, st["release"], st.get("taps"))
        with open(raw, "w") as f:
            json.dump([results, status], f)
    cands = recommend(json.loads(json.dumps(results)), declared)
    for x in cands:
        x["mark"] = mark_of(st["ops"], declared_set(apps), x["source"], x["name"])
        x["entry"] = apps.get(x["source"], {}).get(x["name"]) or next(
            (o["entry"] for o in st["ops"] if (o["source"], o["name"]) == (x["source"], x["name"])), None)
    with open(os.path.join(rnd.path, "results", f"{h}.json"), "w") as f:
        json.dump(cands, f)
    print("\t" + status)
    for i, x in enumerate(cands):
        print(line_of(f"{h}:{i}", x, x["mark"]))


def preview(x):
    print(bold(f"{x['source']}: {x['name']}") + (f"  ({x['title']})" if x["title"] != x["name"] else ""))
    mark, entry = x.get("mark", ""), x.get("entry") or {}
    if mark == "✓":
        print(green("✓ in the apps file") + dim(f" since {entry.get('added', '?')}") + " - enter removes it")
    elif mark == "+":
        print(green("+ added this round") + " - enter undoes it")
    elif mark == "-":
        print(red("− removed this round") + " - enter undoes it")
    if mark in ("✓", "-") and x["source"] == "cask":
        print(red("removing a cask zaps it: the app and its data are deleted on the switch"))
    if mark in ("✓", "-") and x["source"] == "mas":
        print(red("removing an App Store app uninstalls it on the switch"))
    if entry.get("note"):
        print(f"note: {entry['note']}")
    if x.get("star"):
        print(yellow("★ recommended for this software"))
    for label in ("version", "license", "homepage"):
        if x.get(label):
            print(f"{label}: {x[label]}")
    for i in x.get("info", []):
        print(i)
    if x["desc"]:
        print()
        print(x["desc"])


def act(name, text):
    """An fzf action with an argument, in delimiters the text does not use."""
    for o, cl in ("()", "[]", "{}", "<>", "~~", "!!", "@@", "##", "%%", "^^", "&&", "**", ";;", "//", "||"):
        if o not in text and cl not in text:
            return f"{name}{o}{text}{cl}"
    return f"{name}:{text}"  # the colon form takes the rest; only as the last action


def input_label(st):
    search = st["search"] or "-"
    flt = st["filter"] or "-"
    if st["mode"] == "search":
        return f" search: {search}  " + dim(f"filter: {flt} ")
    return dim(f" search: {search}  ") + f"filter: {flt} "


def field_actions(st):
    """Prompt, search on/off and query for the field in st["mode"]."""
    if st["mode"] == "search":
        return ["disable-search", act("change-prompt", "search> "), act("change-input-label", input_label(st)),
                act("change-query", st["search"])]
    return ["enable-search", act("change-prompt", "filter> "), act("change-input-label", input_label(st)),
            act("change-query", st["filter"])]


def open_url(url):
    subprocess.run(["open", url], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def copy_text(text):
    subprocess.run(["pbcopy"], input=text, text=True, check=False)


def helper(argv):
    """Called by fzf's bindings: _search, _preview, _change, _tab, _focus,
    _enter, _click, _open, _copy. The answer of a transform is a list of fzf
    actions."""
    rnd = Round(argv[1])
    arg = argv[2] if len(argv) > 2 else ""
    if argv[0] == "_search":
        helper_search(rnd)
        return 0
    if argv[0] == "_preview":
        try:
            preview(rnd.candidate(arg))
        except (FileNotFoundError, IndexError, ValueError):
            pass
        return 0
    st = rnd.load()
    out = []
    if argv[0] == "_change":
        # Typing puts the focus back on the field. In the search, a new term
        # searches again and empties the filter (it was for the old
        # results); in the filter, fzf filters by itself.
        if st["focus"] != "field":
            st["focus"] = "field"
            out.append(act("change-footer", footer("field")))
        if st["mode"] == "search" and arg != st["search"]:
            st["search"], st["filter"] = arg, ""
            out.append(act("change-input-label", input_label(st)))
            out.append(f"reload:sleep 0.3; {self_cmd()} _search {shlex.quote(rnd.path)}")
        elif st["mode"] == "filter":
            st["filter"] = arg
            out.append(act("change-input-label", input_label(st)))
    elif argv[0] == "_tab":
        st[st["mode"]] = arg
        st["mode"] = "filter" if st["mode"] == "search" else "search"
        st["focus"] = "field"
        out += [act("change-footer", footer("field"))] + field_actions(st)
    elif argv[0] == "_focus":
        st["focus"] = FOCUS[(FOCUS.index(st["focus"]) + 1) % len(FOCUS)]
        out.append(act("change-footer", footer(st["focus"])))
    elif argv[0] == "_enter":
        out.append({"field": "accept", "done": f"print({DONE})+accept",
                    "cancel": f"print({CANCEL})+accept"}[st["focus"]])
    elif argv[0] in ("_open", "_copy"):
        # Open or copy the homepage by key. nixpkgs may list several
        # homepages; the first one is the package's own.
        try:
            url = (rnd.candidate(arg).get("homepage") or "").split()
        except (FileNotFoundError, IndexError, ValueError):
            url = []
        if not url:
            note = yellow("no homepage")
        elif argv[0] == "_open":
            open_url(url[0])
            note = green(f"opened {url[0]}")
        else:
            copy_text(url[0])
            note = green(f"copied {url[0]}")
        out.append(act("change-footer", footer(st["focus"]) + "   " + note))
    elif argv[0] == "_click":
        word = os.environ.get("FZF_CLICK_FOOTER_WORD", "")
        if word in ("Done", "ctrl-s"):
            out.append(f"print({DONE})+accept")
        elif word in ("Cancel", "esc"):
            out.append(f"print({CANCEL})+accept")
    rnd.save(st)
    # A colon-form action can only be last.
    out.sort(key=lambda a: ":" in a.split("(")[0].split("[")[0].split("{")[0].split("<")[0])
    print("+".join(out))
    return 0


def run_fzf(rnd, header):
    """(DONE | CANCEL | None, picked candidate or None). Opens in the field
    and with the search and filter the round had."""
    me, s = self_cmd(), shlex.quote(rnd.path)
    rnd.update(focus="field")
    st = rnd.load()
    filtering = st["mode"] == "filter"
    cmd = [
        "fzf", "--ansi", "--no-sort", "--layout=reverse", "--delimiter=\t", "--with-nth=2..",
        f"--query={st['filter'] if filtering else st['search']}",
        f"--prompt={'filter' if filtering else 'search'}> ", "--input-border", f"--input-label={input_label(st)}",
        "--header-lines=1", f"--header={header}", f"--footer={footer('field')}",
        f"--preview={me} _preview {s} {{1}}", "--preview-window=down,35%,wrap",
        "--bind", f"start:reload:{me} _search {s}",
        "--bind", f"change:transform:{me} _change {s} {{q}}",
        "--bind", f"tab:transform:{me} _tab {s} {{q}}",
        "--bind", f"btab:transform:{me} _focus {s}",
        "--bind", f"enter:transform:{me} _enter {s}",
        "--bind", f"ctrl-s:print({DONE})+accept",
        "--bind", f"esc:print({CANCEL})+accept",
        "--bind", f"click-footer:transform:{me} _click {s}",
        "--bind", f"ctrl-o:transform:{me} _open {s} {{1}}",
        "--bind", f"ctrl-y:transform:{me} _copy {s} {{1}}",
    ] + ([] if filtering else ["--disabled"])
    # fzf can exit with the terminal still in raw-ish mode (-icrnl): Enter then
    # sends a bare CR, input() never sees a line end and echoes ^M. Put the
    # terminal settings back as they were before fzf.
    saved = termios.tcgetattr(sys.stdin) if sys.stdin.isatty() else None
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, text=True)
    finally:
        if saved is not None:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, saved)
    lines = r.stdout.split("\n")
    if r.returncode == 130:
        return CANCEL, None
    marker = DONE if DONE in lines else CANCEL if CANCEL in lines else None
    picked = next((l for l in lines if "\t" in l), None)
    cand = None
    if picked and not marker:
        try:
            cand = rnd.candidate(picked.split("\t", 1)[0])
        except (FileNotFoundError, IndexError, ValueError):
            cand = None
    return marker, cand


class Change:
    """The apps file (and flake.lock, flake.nix, the host configuration) as
    they were, to put back on failure."""

    def __init__(self, repo, files):
        self.repo, self.saved = repo, {}
        for rel in files:
            with open(os.path.join(repo, rel)) as f:
                self.saved[rel] = f.read()

    def restore(self, only=None):
        for rel, text in self.saved.items():
            if only is None or rel in only:
                with open(os.path.join(self.repo, rel), "w") as f:
                    f.write(text)


def finish(repo, host, commits, switch_default, show_diff=False, ask_switch=True):
    """Switch if wanted (only on the host itself; ask_switch=False: without
    asking), commit after a successful switch or a declined one; a failed
    switch leaves it all uncommitted."""
    switch = command(repo, "switch", host)
    shown = " ".join(shlex.quote(a) for a in switch)
    if is_local(host):
        if show_diff:
            subprocess.run(command(repo, "diff", host), cwd=repo)
        if not ask_switch:
            print(dim(f"{shown}..."))
        if not ask_switch or ask(f"Switch {host} now ({shown})?", switch_default):
            if subprocess.run(switch, cwd=repo).returncode != 0:
                print(red(f"Switch failed - nothing committed. Fix it, `{shown}`, then commit: ")
                      + " ".join(" ".join(rels) for rels, _ in commits))
                return 1
    for rels, msg in commits:
        run(["git", "commit", "-q", "-m", msg, "--", *rels], repo)
        print(green(f"committed: {msg.splitlines()[0]}"))
    if not is_local(host):
        print(f"{host} is not this Mac: push, then switch {host} ({shown} there).")
    return 0


# --- commands ---------------------------------------------------------------

def context(args):
    repo = repo_root(args.repo)
    args.host = args.host or settings(repo)["defaultHost"] or local_host()
    rel = host_path(repo, "appsFile", args.host)
    if not os.path.exists(os.path.join(repo, rel)):
        raise Fail(f"{rel} does not exist - {args.host} does not use an apps file (darwinApps.file)")
    with open(os.path.join(repo, rel)) as f:
        return repo, rel, json.load(f)


def cmd_search(args):
    repo, rel, apps = context(args)
    results, status = search_all(repo, " ".join(args.term), nixpkgs_release(repo), pinned_taps(repo, args.host))
    cands = recommend(results, declared_set(apps))
    if args.json:
        json.dump(cands, sys.stdout, indent=2)
        print()
    else:
        print(status, file=sys.stderr)
        for i, x in enumerate(cands):
            print(line_of(i, x, "✓" if x["declared"] else "").split("\t", 1)[1])
    return 0


# --- `apps install` / `apps uninstall` names (pure, tested) ----------------

# brew's flags -> the apps file's sources
SOURCE_FLAGS = {"cask": "cask", "formula": "brew", "nix": "nixpkgs", "mas": "mas"}


def exact_matches(cands, term, source=None):
    """The candidates whose name is exactly term, as `brew install term`
    reads it: a cask's or formula's token (or owner/tap/token), a nixpkgs
    attribute, an App Store app's name. In the order given (recommend's)."""
    t = term.strip()
    out = []
    for x in cands:
        if source and x["source"] != source:
            continue
        name = x["name"]
        if x["source"] in ("cask", "brew"):
            hit = (qualified(t) == name) if tap_of(t) else name.split("/")[-1].lower() == t.lower()
        elif x["source"] == "nixpkgs":
            hit = name.lower() == t.lower()
        else:
            hit = norm(name) == norm(t)
        if hit:
            out.append(x)
    return out


def declared_matches(apps, name, source=None):
    """Entries of the apps file that `apps uninstall name` means: the full
    name, or the token of a tap's cask/formula (meshd-ui for
    example/homebrew-tap/meshd-ui)."""
    t = name.strip().lower()
    q = qualified(name.strip()).lower()
    return [(s, n) for s in SOURCES if source in (None, s) for n in apps.get(s, {})
            if n.lower() in (t, q) or (s in ("cask", "brew") and n.split("/")[-1].lower() == t)]


SUBCOMMANDS = {"manage", "search", "install", "uninstall", "remove", "rm", "list"}


def with_subcommand(argv):
    """`apps [options] [term]` is the search round (manage); a subcommand
    word may come after --host/--repo and is moved to the front."""
    i = 0
    while i < len(argv) and argv[i].startswith("-"):
        if argv[i] in ("-h", "--help"):
            return argv
        i += 2 if argv[i] in ("--host", "--repo") else 1
    if i < len(argv) and argv[i] in SUBCOMMANDS:
        return [argv[i]] + argv[:i] + argv[i + 1:]
    return ["manage"] + argv


class Session:
    """One `apps` round on the host's apps file."""

    def __init__(self, args):
        self.repo, self.rel, self.apps = context(args)
        self.host = args.host
        self.conf = host_path(self.repo, "hostConfig", self.host)
        ensure_clean(self.repo, self.rel)
        self.change = Change(self.repo, [self.rel, "flake.lock", "flake.nix", self.conf])
        self.ops, self.bumped, self.tapped = [], [], []
        # `apps owner/tap/name` means "install this one": once exactly that
        # is added, the round ends there and switches (cmd_apps).
        term = " ".join(getattr(args, "term", [])).strip()
        self.wanted = qualified(term) if tap_of(term) else None
        self.direct = False
        self.taps = pinned_taps(self.repo, self.host)
        # `apps install`: --note/--scope instead of the questions, no
        # "back to the list" pause.
        self.ask_note, self.note, self.scope = True, None, None
        self.pause = pause

    def write(self):
        with open(os.path.join(self.repo, self.rel), "w") as f:
            f.write(dump(self.apps))

    def pick(self, x, rnd):
        src, name = x["source"], x["name"]
        mark = mark_of(self.ops, declared_set(self.apps), src, name)
        if mark in ("+", "-"):
            op = next(o for o in self.ops if (o["source"], o["name"]) == (src, name))
            revert_op(self.apps, op)
            self.ops.remove(op)
        elif mark == "✓":
            op = {"op": "remove", "source": src, "name": name, "entry": self.apps[src][name]}
            apply_op(self.apps, op)
            self.ops.append(op)
        else:
            entry = self.new_entry(x, rnd)
            if entry is None:
                return
            op = {"op": "add", "source": src, "name": name, "entry": entry}
            apply_op(self.apps, op)
            self.ops.append(op)
        self.write()
        rnd.update(ops=self.ops)

    def pin_tap(self, x, rnd):
        """Pin the tap of x - a flake input, nix-homebrew.taps, flake.lock -
        after showing who publishes it and asking: every pinned tap is
        trusted. False if not pinned."""
        tap = tap_of(x["name"])
        inp = tap_input_name(tap)
        print(yellow(f"{tap} is not pinned. Pinning a tap also trusts it (brew trust, "
                     "darwinApps.homebrew): its casks and formulae install whatever they say."))
        for line in tap_report(tap) + [i for i in x.get("info", []) if i.startswith("downloads: ")]:
            print("  " + line)
        if not ask(f"Pin {tap} as flake input {inp} for {self.host} and trust it?"):
            return False
        for rel in ["flake.nix", self.conf] + ([] if self.bumped or self.tapped else ["flake.lock"]):
            ensure_clean(self.repo, rel)
        token = x["name"].split("/")[-1]
        what = (token if x["title"] in (x["name"], "") else x["title"] if norm(x["title"]) == norm(token)
                else f"{x['title']} ({token})")
        comment = (f"{tap}: {what} for {self.host}" + (f" - {x['desc']}" if x["desc"] else "") +
                   f". Pinned by `apps` on {datetime.date.today().isoformat()}; trusted like every tap.")
        texts = {}
        for rel in ("flake.nix", self.conf):
            with open(os.path.join(self.repo, rel)) as f:
                texts[rel] = f.read()
        new = {"flake.nix": flake_with_tap(texts["flake.nix"], tap, inp, comment),
               self.conf: config_with_tap(texts[self.conf], tap, inp)}
        if None in new.values():
            raise Fail(f"cannot place the tap in flake.nix / {self.conf} (no tap input / tap line to add it after, "
                       f"or the input {inp} exists) - add it by hand:\n"
                       f'  flake.nix:  {inp} = {{ url = "github:{tap}"; flake = false; }};\n'
                       f'  {self.conf}:  nix-homebrew.taps."{tap}" = inputs.{inp};\n'
                       "then `nix flake lock` and pick it again")
        for rel, text in new.items():
            with open(os.path.join(self.repo, rel), "w") as f:
                f.write(text)
        self.tapped.append(tap)
        print(dim(f"nix flake lock ({inp})..."))
        run(["nix", "flake", "lock"], self.repo)
        self.taps = pinned_taps(self.repo, self.host)
        rnd.update(taps=self.taps)
        # The cached results still say "not pinned".
        for f in glob.glob(os.path.join(rnd.path, "results", "*.raw.json")):
            os.remove(f)
        print(green(f"pinned {tap} ({inp})"))
        return True

    def new_entry(self, x, rnd):
        """Pin check, scope, note - None if it cannot or should not be added."""
        src, name = x["source"], x["name"]
        print(bold(f"\n+ {src}: {name}"))
        other = [f for f in find_entries(self.apps, name) if f[0] != src]
        if other:
            print(yellow(f"note: {name} is already declared as {', '.join(s for s, _ in other)}"))
        if src == "brew" and x["kind"] == "GUI":
            print(yellow("note: a cask or App Store version exists - the recommendation for a GUI app"))
        try:
            tap = tap_of(name) if src in ("cask", "brew") else None
            # tapped: pinned this round, even if reading the taps back failed.
            if tap and tap not in self.taps and tap not in self.tapped and not self.pin_tap(x, rnd):
                return None
            print(dim(f"checking the pin of {self.host}..."))
            ok, msg, bump = check_pin(self.repo, self.host, x)
            if not ok and bump and bump not in self.bumped and ask(f"{msg}. Bump the {bump} input?"):
                if not self.bumped and not self.tapped:
                    ensure_clean(self.repo, "flake.lock")
                run(["nix", "flake", "update", bump], self.repo)
                self.bumped.append(bump)
                ok, msg, _ = check_pin(self.repo, self.host, x)
            if not ok:
                print(red(msg))
                self.pause()
                return None
            print(green(msg))
            entry = {"added": datetime.date.today().isoformat()}
            if src == "nixpkgs":
                if self.scope:
                    entry["scope"] = self.scope
                else:
                    a = input("Scope - [u]ser (home.packages), [s]ystem (root and every shell), [f]ont? [u] ")
                    entry["scope"] = {"s": "system", "f": "font"}.get(a.strip().lower()[:1], "user")
            if src == "mas":
                entry["id"] = x["id"]
            note = (input("Note - why it is here, in English (Enter: none): ").strip() if self.ask_note
                    else (self.note or "").strip())
            if note:
                entry["note"] = note
            self.direct = name == self.wanted
            return entry
        except Fail as e:
            print(red(f"error: {e}"))
            self.pause()
        except (KeyboardInterrupt, EOFError):
            print(dim("\nskipped"))
        return None

    def cancel(self):
        self.change.restore([self.rel] + (["flake.lock"] if self.bumped or self.tapped else [])
                            + (["flake.nix", self.conf] if self.tapped else []))

    def finish(self, direct=False):
        """Summary, evaluation, zap confirmation, switch, commit. None: back
        to the list. direct: switch without asking, unless something is
        zapped."""
        print(bold("\nThis round:"))
        for o in self.ops:
            if o["op"] == "add":
                print(green(f"  + {describe(o)}"))
            else:
                extra = (red(bold(" ZAP: app and data are deleted")) if o["source"] == "cask"
                         else red(" uninstalled on the switch") if o["source"] == "mas" else "")
                print(red(f"  − {describe(o)}") + extra)
        for t in self.tapped:
            print(yellow(f"  tap {t} pinned and trusted (flake.nix, {self.conf}, flake.lock)"))
        for b in self.bumped:
            print(yellow(f"  flake.lock: {b} bumped"))
        print(dim("evaluating the configuration..."))
        good, err = validate(self.repo, self.host)
        if not good:
            print(red("the configuration does not evaluate:\n" + err.strip()))
            self.pause()
            return None
        zaps = [o for o in self.ops if o["op"] == "remove" and o["source"] == "cask"]
        local = is_local(self.host)
        if zaps:
            if local:
                subprocess.run(command(self.repo, "diff", self.host), cwd=self.repo)
            if not ask(red(f"Zap {', '.join(o['name'] for o in zaps)} - apps and their data. Continue?")):
                return None
        commits = []
        names = ", ".join(o["name"].split("/")[-1] for o in self.ops if o["op"] == "add")
        if self.tapped:
            # flake.lock goes with the tap; a bump in the same round with it.
            msg = f"{self.host}: pin tap {', '.join(self.tapped)}" + (f" for {names}" if names else "")
            if self.bumped:
                msg += f", bump {', '.join(self.bumped)}"
            commits.append((["flake.nix", "flake.lock", self.conf], msg))
        elif self.bumped:
            commits.append((["flake.lock"], f"flake.lock: bump {', '.join(self.bumped)} for {names}"))
        if self.ops:
            commits.append(([self.rel], commit_message(self.host, self.ops)))
        return finish(self.repo, self.host, commits, switch_default=not zaps, ask_switch=not (direct and not zaps))


def picker(s, rnd):
    """The fzf round until done (switch and commit) or cancelled."""
    while True:
        header = basket(s.ops) + "\n" + dim("enter: add / remove   tab: search ⇄ filter   ctrl-o / ctrl-y: open / copy homepage"
                                       "   ctrl-s: done   esc: cancel")
        marker, cand = run_fzf(rnd, header)
        if marker == CANCEL:
            if s.ops or s.bumped or s.tapped:
                try:
                    if not ask(f"Discard {len(s.ops)} change(s)?"):
                        continue
                except (KeyboardInterrupt, EOFError):
                    pass
            s.cancel()
            print("cancelled - nothing changed")
            return 130
        if marker == DONE:
            if not s.ops and not s.bumped and not s.tapped:
                print("nothing changed")
                return 0
            rc = s.finish()
            if rc is not None:
                return rc
            continue
        if cand:
            s.pick(cand, rnd)
            if s.direct:
                s.direct = False
                rc = s.finish(direct=True)
                if rc is not None:
                    return rc


def cmd_apps(args):
    s = Session(args)
    tmp = tempfile.mkdtemp(prefix="darwin-apps-")
    rnd = Round(tmp, s.repo, s.host, s.taps)
    rnd.update(search=" ".join(args.term))
    try:
        return picker(s, rnd)
    except BaseException:
        s.cancel()
        raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def choose(hits, term):
    """One of several exact matches; enter takes the first (recommended)."""
    if len(hits) == 1:
        return hits[0]
    print(bold(f"{term} is in more than one source:"))
    for i, x in enumerate(hits, 1):
        extra = " ".join(p for p in [x.get("version", ""), "recommended" if i == 1 else ""] if p)
        print(f"  {i}) {x['source']}: {x['name']}" + (dim(f"  {extra}") if extra else "")
              + (dim(f" - {x['desc'][:70]}") if x.get("desc") else ""))
    while True:
        a = input(f"Which one? [1-{len(hits)}, enter: 1, s: skip] ").strip().lower()
        if not a:
            return hits[0]
        if a == "s":
            return None
        if a.isdigit() and 1 <= int(a) <= len(hits):
            return hits[int(a) - 1]


def cmd_install(args):
    """`brew install`, declaratively: the apps file, switch, commit."""
    s = Session(args)
    s.ask_note, s.note, s.scope = False, args.note, args.scope
    s.pause = lambda: None
    tmp = tempfile.mkdtemp(prefix="darwin-apps-")
    rnd = Round(tmp, s.repo, s.host, s.taps)
    source = SOURCE_FLAGS.get(args.source)
    try:
        release = nixpkgs_release(s.repo)
        unresolved, failed = [], []
        for term in args.names:
            print(dim(f"searching {term}..."))
            results, status = search_all(s.repo, term, release, s.taps)
            hits = exact_matches(recommend(results, declared_set(s.apps)), term, source)
            if not hits:
                print(yellow(f"{term}: no exact match" + (f" as {args.source}" if source else "")) + dim(f"  ({status})"))
                unresolved.append(term)
                continue
            try:
                x = choose(hits, term)
            except (KeyboardInterrupt, EOFError):
                x = None
            if x is None:
                print(dim(f"{term}: skipped"))
                continue
            if (x["source"], x["name"]) in declared_set(s.apps):
                print(dim(f"{x['source']}: {x['name']} is already installed (in {s.rel})"))
                continue
            before = len(s.ops)
            s.pick(x, rnd)
            if len(s.ops) == before:
                failed.append(term)
        if unresolved:
            # No exact match: the search round with the name, what is
            # resolved already in its basket.
            print(yellow(f"opening the search for {unresolved[0]}")
                  + (dim(f" - also not found: {', '.join(unresolved[1:])}") if unresolved[1:] else ""))
            s.ask_note, s.pause = args.note is None, pause
            rnd.update(search=unresolved[0], ops=s.ops)
            return picker(s, rnd)
        if not s.ops and not s.bumped and not s.tapped:
            print("nothing to install")
            return 1 if failed else 0
        rc = s.finish(direct=True)
        if rc is None:
            s.cancel()
            print("nothing changed")
            return 1
        if failed:
            print(red(f"not installed: {', '.join(failed)}"))
        return rc or (1 if failed else 0)
    except BaseException:
        s.cancel()
        raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def cmd_uninstall(args):
    """`brew uninstall`, declaratively: one y/N, switch without asking, commit."""
    repo, rel, apps = context(args)
    ops = []
    for name in args.names:
        found = declared_matches(apps, name, args.source)
        if not found:
            raise Fail(f"{name} is not in {rel}" + (f" as {args.source}" if args.source else ""))
        if len(found) > 1:
            raise Fail(f"{name} is declared more than once {found} - pick one with --source")
        src, full = found[0]
        if not any((o["source"], o["name"]) == (src, full) for o in ops):
            ops.append({"op": "remove", "source": src, "name": full, "entry": apps[src][full]})
    for o in ops:
        note = o["entry"].get("note")
        extra = (red(bold("  ZAP: the app AND its data (settings, caches, containers) are deleted"))
                 if o["source"] == "cask" else red("  uninstalled on the switch") if o["source"] == "mas" else "")
        print(red(f"− {describe(o)}") + extra + (dim(f"\n    {note}") if note else ""))
    if not ask(f"Uninstall {len(ops)} app(s) from {args.host}?"):
        print("nothing changed")
        return 1
    ensure_clean(repo, rel)
    change = Change(repo, [rel])
    try:
        for o in ops:
            apply_op(apps, o)
        with open(os.path.join(repo, rel), "w") as f:
            f.write(dump(apps))
        print(dim("evaluating the configuration..."))
        good, err = validate(repo, args.host)
        if not good:
            raise Fail("the configuration does not evaluate - nothing changed:\n" + err.strip())
    except BaseException:
        change.restore()
        raise
    return finish(repo, args.host, [([rel], commit_message(args.host, ops))],
                  switch_default=True, ask_switch=False)


def cmd_list(args):
    repo, rel, apps = context(args)
    if args.json:
        print(dump(apps), end="")
        return 0
    for src in SOURCES:
        entries = apps.get(src, {})
        if not entries:
            continue
        print(bold(f"{src} ({len(entries)})"))
        for name, e in entries.items():
            extra = e.get("scope") or (str(e["id"]) if "id" in e else "")
            print(f"  {name:<36} {extra:<10} {dim(e.get('added', '')):<10} {e.get('note', '')}")
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] and argv[0].startswith("_"):
        global TTY
        TTY = True  # fzf (--ansi) renders the colors, though stdout is a pipe
        return helper(argv)
    p = argparse.ArgumentParser(prog="darwin-apps", description=__doc__.split("\n\n")[0])
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--host", help="the host (default: defaultHost in the settings, else this Mac)")
    common.add_argument("--repo", help=f"flake checkout with a {SETTINGS_FILE} (default: the one around the "
                                       "current directory, else $DARWIN_APPS_REPO)")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("manage", parents=[common], help="search, add and remove in one round (`apps`)")
    s.add_argument("term", nargs="*")
    s.set_defaults(fn=cmd_apps)
    s = sub.add_parser("search", parents=[common])
    s.add_argument("term", nargs="+")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_search)
    s = sub.add_parser("install", parents=[common], help="add exact names, switch, commit (`brew install`)")
    s.add_argument("names", nargs="+", metavar="name")
    src = s.add_mutually_exclusive_group()
    for flag in SOURCE_FLAGS:
        src.add_argument(f"--{flag}", dest="source", action="store_const", const=flag)
    s.add_argument("--note", help="why it is here, in English (every name gets it)")
    s.add_argument("--scope", choices=SCOPES, help="nixpkgs only; without it, asked")
    s.set_defaults(fn=cmd_install, source=None)
    s = sub.add_parser("uninstall", aliases=["remove", "rm"], parents=[common],
                       help="remove names, switch, commit (`brew uninstall`); a cask is zapped")
    s.add_argument("names", nargs="+", metavar="name")
    s.add_argument("--source", choices=SOURCES)
    s.set_defaults(fn=cmd_uninstall)
    s = sub.add_parser("list", parents=[common])
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_list)
    args = p.parse_args(with_subcommand(argv))
    try:
        return args.fn(args)
    except Fail as e:
        print(red(f"error: {e}"), file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\ncancelled - nothing changed", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
