"""Tests for the offline parts of apps.py: matching, parsing the three
sources' answers, the recommendation and apps.json handling. Run in the
package's checkPhase (checks.aarch64-darwin.apps)."""

import json
import os
import unittest
import unittest.mock

import apps


def es_hit(attr, pname=None, desc="", platforms=("aarch64-darwin",), programs=()):
    return {"_source": {"package_attr_name": attr, "package_pname": pname or attr,
                        "package_pversion": "1.0", "package_description": desc,
                        "package_platforms": list(platforms), "package_programs": list(programs),
                        "package_license": [{"fullName": "MIT License"}], "package_homepage": ["https://x"]}}


CASKS = [
    {"token": "inkwell", "full_token": "inkwell", "name": ["Inkwell"], "desc": "Knowledge base", "version": "1.9.14",
     "homepage": "https://inkwell.example"},
    {"token": "codepad", "full_token": "codepad", "name": ["Codepad"],
     "desc": "Open-source code editor", "version": "1.105"},
    {"token": "notes-app", "full_token": "notes-app", "name": ["Notes"], "desc": "Works with inkwell vaults",
     "version": "2"},
]
FORMULAE = [
    {"name": "ripgrep", "full_name": "ripgrep", "desc": "Search tool like grep", "versions": {"stable": "15.1.0"},
     "aliases": ["rg"], "license": "Unlicense"},
    {"name": "ripgrep-all", "full_name": "ripgrep-all", "desc": "Wrapper around ripgrep",
     "versions": {"stable": "0.10"}},
]


class XdgDirs(unittest.TestCase):
    def check(self, value, expected):
        env = {"HOME": "/home/alice"}
        if value is not None:
            env["XDG_CACHE_HOME"] = value
        with unittest.mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(apps.xdg_dir("XDG_CACHE_HOME", ".cache"), expected)

    def test_absolute_value_is_used(self):
        self.check("/srv/cache", "/srv/cache")

    def test_unset_empty_or_relative_fall_back(self):
        for value in (None, "", "cache", "./cache", "~/cache"):
            self.check(value, "/home/alice/.cache")


class Matching(unittest.TestCase):
    def test_scores(self):
        self.assertEqual(apps.match_score("Inkwell", ["inkwell"]), 0)
        self.assertEqual(apps.match_score("code pad", ["codepad"]), 0)
        self.assertEqual(apps.match_score("rip", ["ripgrep"]), 1)
        self.assertEqual(apps.match_score("grep", ["ripgrep"]), 2)
        self.assertEqual(apps.match_score("vault", ["notes"], "Works with inkwell vaults"), 3)
        self.assertIsNone(apps.match_score("zzz", ["ripgrep"], "search"))


class Parsing(unittest.TestCase):
    def test_nixos_drops_other_platforms_and_demotes_sets(self):
        out = apps.parse_nixos([
            es_hit("inkwell"),
            es_hit("linux-only", platforms=("x86_64-linux",)),
            es_hit("emacsPackages.inkwell", pname="inkwell"),
            es_hit("typstPackages.perlit", desc="Render Inkwell graphs"),
            es_hit("ripgrep", programs=["rg"]),
        ], "inkwell")
        names = {x["name"]: x for x in out}
        self.assertNotIn("linux-only", names)
        self.assertNotIn("typstPackages.perlit", names)
        self.assertEqual(names["inkwell"]["score"], 0)
        self.assertEqual(names["emacsPackages.inkwell"]["score"], 3)
        self.assertNotEqual(names["emacsPackages.inkwell"]["identity"], names["inkwell"]["identity"])
        self.assertEqual(names["ripgrep"]["info"], ["programs: rg"])

    def test_casks(self):
        out = apps.parse_casks(CASKS, "inkwell")
        self.assertEqual([x["name"] for x in out], ["inkwell", "notes-app"])
        self.assertEqual(out[0]["version"], "1.9.14")

    def test_formulae_alias(self):
        out = apps.parse_formulae(FORMULAE, "rg")
        self.assertEqual(out[0]["name"], "ripgrep")
        self.assertEqual(out[0]["score"], 0)

    def test_itunes(self):
        out = apps.parse_itunes([{"trackId": 1000000001, "trackName": "BetaBox", "version": "4.4",
                                  "formattedPrice": "Gratis", "description": "Beta testing\nmore"},
                                 {"wrapperType": "artist"}], "betabox")
        self.assertEqual(len(out), 1)
        self.assertEqual((out[0]["name"], out[0]["id"], out[0]["desc"]), ("BetaBox", 1000000001, "Beta testing"))

    def test_nix_search_fallback(self):
        out = apps.parse_nix_search({"legacyPackages.aarch64-darwin.ripgrep": {
            "pname": "ripgrep", "version": "15.1.0", "description": "grep"}}, "ripgrep")
        self.assertEqual((out[0]["name"], out[0]["score"]), ("ripgrep", 0))

    def test_cask_version(self):
        self.assertEqual(apps.cask_version('cask "x" do\n  version "1.2.3,45"\n  sha256 "a"\n'), "1.2.3,45")
        self.assertEqual(apps.cask_version('cask "x" do\nend\n'), "")


CONDUCTOR_RB = '''cask "conductor" do
  arch arm: "arm64", intel: "x64"

  version "1.4.237"
  url "https://github.com/acme/conductor/releases/download/v#{version}/conductor-macos-#{arch}.dmg"
  name "Conductor"
  desc "IDE for orchestrating AI coding agents across terminals and worktrees"
  homepage "https://conductor.example/"
end
'''
FLAKE = '''{
  inputs = {
    homebrew-cask = { url = "github:Homebrew/homebrew-cask"; flake = false; };
    # A third-party tap.
    example-tap = { url = "github:example/homebrew-tap"; flake = false; };
  };
  outputs = { ... }: { };
}
'''
CONFIG = '''{ inputs, ... }:
{
  homebrew.enable = true;
  nix-homebrew.taps."example/homebrew-tap" = inputs.example-tap;

  environment.variables.EDITOR = "nvim";
}
'''


class Taps(unittest.TestCase):
    def test_names(self):
        self.assertEqual(apps.tap_of("acme/conductor/conductor"), "acme/homebrew-conductor")
        self.assertEqual(apps.tap_of("example/homebrew-tap/meshd-ui"), "example/homebrew-tap")
        self.assertIsNone(apps.tap_of("inkwell"))
        self.assertIsNone(apps.tap_of("a//b"))
        self.assertEqual(apps.qualified("acme/conductor/conductor"), "acme/homebrew-conductor/conductor")
        self.assertEqual(apps.tap_input_name("example/homebrew-tap"), "example-tap")
        self.assertEqual(apps.tap_input_name("acme/homebrew-conductor"), "acme-conductor-tap")
        self.assertEqual(apps.tap_input_name("1Owner/homebrew-x.y"), "tap-1owner-x-y-tap")

    def test_parse_rb(self):
        x = apps.parse_rb("cask", "acme/homebrew-conductor/conductor", CONDUCTOR_RB, "conductor")
        self.assertEqual((x["source"], x["title"], x["version"], x["score"]), ("cask", "Conductor", "1.4.237", 0))
        self.assertIn("tap: acme/homebrew-conductor", x["info"])
        self.assertTrue(any(i.startswith("downloads: https://github.com/acme/") for i in x["info"]))
        self.assertIsNone(apps.parse_rb("cask", "acme/homebrew-conductor/conductor", CONDUCTOR_RB, "zzz"))
        f = apps.parse_rb("brew", "o/homebrew-t/tool", 'class Tool < Formula\n  desc "A tool"\n'
                          '  url "https://x/tool-2.5.1.tar.gz"\n  deprecate! date: "2026-01-01"\nend\n', "tool")
        self.assertEqual((f["source"], f["version"], f["stale"]), ("brew", "2.5.1", True))

    def test_search_taps_reads_all_layouts_and_skips_homebrew(self):
        import tempfile
        tap, core = tempfile.mkdtemp(), tempfile.mkdtemp()
        for rel, text in (("Casks/conductor.rb", CONDUCTOR_RB), ("conductor-cli.rb", 'class ConductorCli < Formula\n  desc "cli"\nend\n')):
            os.makedirs(os.path.dirname(os.path.join(tap, rel)), exist_ok=True)
            with open(os.path.join(tap, rel), "w") as f:
                f.write(text)
        os.makedirs(os.path.join(core, "Casks"))
        with open(os.path.join(core, "Casks", "conductor.rb"), "w") as f:
            f.write(CONDUCTOR_RB)
        out = apps.search_taps({"acme/homebrew-conductor": tap, "homebrew/homebrew-cask": core}, "conductor")
        self.assertEqual([(x["source"], x["name"]) for x in out],
                         [("cask", "acme/homebrew-conductor/conductor"), ("brew", "acme/homebrew-conductor/conductor-cli")])

    def test_stale_cask_loses_the_star(self):
        out = apps.recommend([apps.candidate("cask", "conductor", score=0, stale=True),
                              apps.candidate("cask", "acme/homebrew-conductor/conductor", score=0, identity="conductor")])
        self.assertEqual([(x["name"], x["star"]) for x in out],
                         [("acme/homebrew-conductor/conductor", True), ("conductor", False)])

    def test_flake_and_config_get_the_tap_after_the_last_one(self):
        flake = apps.flake_with_tap(FLAKE, "acme/homebrew-conductor", "acme-conductor-tap", "acme/homebrew-conductor: Conductor.")
        self.assertIn('example-tap = { url = "github:example/homebrew-tap"; flake = false; };\n'
                      '    # acme/homebrew-conductor: Conductor.\n'
                      '    acme-conductor-tap = { url = "github:acme/homebrew-conductor"; flake = false; };\n  };', flake)
        self.assertIsNone(apps.flake_with_tap(flake, "acme/homebrew-conductor", "acme-conductor-tap", "again"))
        config = apps.config_with_tap(CONFIG, "acme/homebrew-conductor", "acme-conductor-tap")
        self.assertIn('inputs.example-tap;\n  nix-homebrew.taps."acme/homebrew-conductor" = inputs.acme-conductor-tap;\n\n',
                      config)
        self.assertIsNone(apps.config_with_tap("{ }\n", "acme/homebrew-conductor", "acme-conductor-tap"))


class Recommendation(unittest.TestCase):
    def rec(self, cands, declared=frozenset()):
        return apps.recommend(cands, declared)

    def starred(self, out):
        return [(x["source"], x["name"]) for x in out if x["star"]]

    def test_gui_prefers_cask_over_mas_over_nixpkgs(self):
        out = self.rec([apps.candidate("nixpkgs", "inkwell", score=0),
                        apps.candidate("mas", "Inkwell", score=0, id=1),
                        apps.candidate("cask", "inkwell", score=0)])
        self.assertEqual(self.starred(out), [("cask", "inkwell")])
        self.assertEqual([x["source"] for x in out], ["cask", "mas", "nixpkgs"])
        self.assertTrue(all(x["kind"] == "GUI" for x in out))

    def test_gui_without_cask_takes_mas(self):
        out = self.rec([apps.candidate("nixpkgs", "things", score=0), apps.candidate("mas", "Things", score=0, id=2)])
        self.assertEqual(self.starred(out), [("mas", "Things")])

    def test_cli_prefers_nixpkgs_over_formula(self):
        out = self.rec([apps.candidate("brew", "ripgrep", score=0), apps.candidate("nixpkgs", "ripgrep", score=0)])
        self.assertEqual(self.starred(out), [("nixpkgs", "ripgrep")])
        self.assertTrue(all(x["kind"] == "CLI" for x in out))

    def test_no_star_without_a_choice(self):
        out = self.rec([apps.candidate("brew", "mas", score=0)])
        self.assertEqual(self.starred(out), [])

    def test_groups_ordered_by_match_and_declared_marked(self):
        out = self.rec([apps.candidate("cask", "notes-app", score=3),
                        apps.candidate("cask", "inkwell", score=0)],
                       declared=frozenset({("cask", "inkwell")}))
        self.assertEqual([x["name"] for x in out], ["inkwell", "notes-app"])
        self.assertEqual([x["declared"] for x in out], [True, False])


class RepoRoot(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp()
        self.repo = os.path.join(self.tmp, "flake")
        os.makedirs(self.repo)
        with open(os.path.join(self.repo, apps.SETTINGS_FILE), "w") as f:
            f.write("{}\n")
        self.cwd, self.env = os.getcwd(), os.environ.pop("DARWIN_APPS_REPO", None)
        os.chdir(self.tmp)  # not a git checkout

    def tearDown(self):
        os.chdir(self.cwd)
        os.environ.pop("DARWIN_APPS_REPO", None)
        if self.env is not None:
            os.environ["DARWIN_APPS_REPO"] = self.env

    def test_explicit_env_and_none(self):
        self.assertEqual(apps.repo_root(self.repo), self.repo)
        with self.assertRaises(apps.Fail):
            apps.repo_root(self.tmp)
        with self.assertRaises(apps.Fail):
            apps.repo_root()
        os.environ["DARWIN_APPS_REPO"] = self.repo
        self.assertEqual(apps.repo_root(), self.repo)


class Settings(unittest.TestCase):
    def test_defaults_and_override(self):
        s = apps.parse_settings('{"nixpkgsInput": "nixpkgs-darwin", "masCountry": "de"}')
        self.assertEqual((s["nixpkgsInput"], s["masCountry"]), ("nixpkgs-darwin", "de"))
        self.assertEqual(s["appsFile"], "hosts/{host}/apps.json")
        self.assertIsNone(s["defaultHost"])

    def test_unknown_and_bad_values(self):
        for text in ('{"appFile": "x"}', '[]', '{"switch": "make switch"}', '{"diff": []}', "{"):
            with self.assertRaises(apps.Fail, msg=text):
                apps.parse_settings(text)

    def test_paths_and_commands(self):
        import tempfile
        repo = tempfile.mkdtemp()
        with open(os.path.join(repo, apps.SETTINGS_FILE), "w") as f:
            f.write('{"appsFile": "machines/{host}/apps.json", "switch": ["make", "switch-{host}"]}')
        self.assertEqual(apps.host_path(repo, "appsFile", "mac1"), "machines/mac1/apps.json")
        self.assertEqual(apps.host_path(repo, "hostConfig", "mac1"), "hosts/mac1/configuration.nix")
        self.assertEqual(apps.command(repo, "switch", "mac1"), ["make", "switch-mac1"])
        self.assertEqual(apps.command(repo, "diff", "mac1"),
                         ["darwin-rebuild-guard", "--flake", repo, "diff", "mac1"])

    def test_lock_input(self):
        import tempfile
        repo = tempfile.mkdtemp()
        with open(os.path.join(repo, "flake.lock"), "w") as f:
            json.dump({"nodes": {
                "root": {"inputs": {"brew-casks": "brew-casks", "nixpkgs": "nixpkgs", "x": ["a", "b"]}},
                "brew-casks": {"original": {"type": "github", "owner": "Homebrew", "repo": "homebrew-cask"}},
                "nixpkgs": {"original": {"type": "github", "owner": "NixOS", "repo": "nixpkgs"}}}}, f)
        self.assertEqual(apps.lock_input(repo, "homebrew", "homebrew-cask"), "brew-casks")
        self.assertIsNone(apps.lock_input(repo, "Homebrew", "homebrew-core"))


class Round(unittest.TestCase):
    OPS = [{"op": "add", "source": "cask", "name": "inkwell", "entry": {"added": "2026-10-22"}},
           {"op": "remove", "source": "cask", "name": "snapper", "entry": {"added": "2026-10-21"}},
           {"op": "add", "source": "nixpkgs", "name": "ripgrep", "entry": {"scope": "user"}}]

    def test_marks(self):
        declared = frozenset({("cask", "tarball"), ("cask", "inkwell")})
        self.assertEqual(apps.mark_of(self.OPS, declared, "cask", "inkwell"), "+")
        self.assertEqual(apps.mark_of(self.OPS, declared, "cask", "snapper"), "-")
        self.assertEqual(apps.mark_of(self.OPS, declared, "cask", "tarball"), "✓")
        self.assertEqual(apps.mark_of(self.OPS, declared, "brew", "tarball"), "")

    def test_apply_and_revert(self):
        data = {"cask": {"snapper": {"added": "2026-10-21"}}}
        before = json.loads(json.dumps(data))
        for op in self.OPS:
            apps.apply_op(data, op)
        self.assertEqual(set(data["cask"]), {"inkwell"})
        self.assertEqual(data["nixpkgs"]["ripgrep"], {"scope": "user"})
        for op in reversed(self.OPS):
            apps.revert_op(data, op)
        self.assertEqual({k: v for k, v in data.items() if v}, before)

    def test_commit_message(self):
        self.assertEqual(apps.commit_message("mac1", self.OPS[:1]), "mac1: add inkwell (cask)")
        msg = apps.commit_message("mac1", self.OPS[:2])
        self.assertEqual(msg.splitlines()[0], "mac1: add inkwell (cask), remove snapper (cask)")
        self.assertIn("- remove snapper (cask)", msg)
        msg = apps.commit_message("mac1", self.OPS)
        self.assertEqual(msg.splitlines()[0], "mac1: add 2 and remove 1 apps")
        self.assertIn("- add ripgrep (nixpkgs, user)", msg)

    def test_line_marks(self):
        x = apps.recommend([apps.candidate("cask", "snapper", score=0)])[0]
        self.assertIn("enter removes", apps.line_of("k:0", x, "✓"))
        self.assertIn("enter undoes", apps.line_of("k:0", x, "-"))
        self.assertTrue(apps.line_of("k:0", x).startswith("k:0\t"))


class Helpers(unittest.TestCase):
    """The commands fzf's bindings run: fields, focus, enter, clicks."""

    def setUp(self):
        import tempfile
        self.rnd = apps.Round(tempfile.mkdtemp())
        os.makedirs(os.path.join(self.rnd.path, "results"))
        self.rnd.save({"repo": "/x", "host": "mac1", "release": "26.05", "ops": [],
                       "focus": "field", "mode": "search", "search": "inkwell", "filter": ""})

    def out(self, *argv):
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            apps.helper([argv[0], self.rnd.path, *argv[1:]])
        return buf.getvalue().strip()

    def test_tab_switches_between_search_and_filter(self):
        out = self.out("_tab", "inkwell")
        self.assertIn("enable-search", out)
        self.assertIn("change-prompt(filter> )", out)
        self.assertEqual(self.rnd.load()["mode"], "filter")
        self.out("_change", "md")
        self.assertEqual(self.rnd.load()["filter"], "md")
        out = self.out("_tab", "md")
        self.assertIn("disable-search", out)
        self.assertIn("change-query(inkwell)", out)
        st = self.rnd.load()
        self.assertEqual((st["mode"], st["search"], st["filter"]), ("search", "inkwell", "md"))

    def test_same_search_keeps_filter_new_search_clears_it(self):
        self.rnd.update(filter="md")
        self.assertNotIn("reload", self.out("_change", "inkwell"))
        self.assertEqual(self.rnd.load()["filter"], "md")
        out = self.out("_change", "ripgrep")
        self.assertTrue(out.split("+")[-1].startswith("reload:"))
        self.assertEqual(self.rnd.load()["filter"], "")

    def test_shift_tab_cycles_buttons_and_enter_follows(self):
        self.assertEqual(self.out("_enter"), "accept")
        self.assertIn("Done", self.out("_focus"))
        self.assertEqual(self.out("_enter"), f"print({apps.DONE})+accept")
        self.out("_focus")
        self.assertEqual(self.out("_enter"), f"print({apps.CANCEL})+accept")
        self.out("_focus")
        self.assertEqual(self.out("_enter"), "accept")
        self.out("_focus")
        self.out("_change", "inkwell x")  # typing goes back to the field
        self.assertEqual(self.out("_enter"), "accept")

    def test_act_picks_free_delimiters(self):
        self.assertEqual(apps.act("change-query", "a(b)"), "change-query[a(b)]")

    def test_click(self):
        os.environ["FZF_CLICK_FOOTER_WORD"] = "Done"
        self.assertEqual(self.out("_click"), f"print({apps.DONE})+accept")
        os.environ["FZF_CLICK_FOOTER_WORD"] = "shift-tab:"
        self.assertEqual(self.out("_click"), "")
        del os.environ["FZF_CLICK_FOOTER_WORD"]

    def test_open_and_copy_homepage(self):
        with open(os.path.join(self.rnd.path, "results", "h.json"), "w") as f:
            json.dump([{"homepage": "https://a.example https://b.example"}, {"homepage": ""}], f)
        seen = []
        orig = apps.open_url, apps.copy_text
        apps.open_url = lambda u: seen.append(("open", u))
        apps.copy_text = lambda t: seen.append(("copy", t))
        try:
            self.assertIn("opened https://a.example", self.out("_open", "h:0"))
            self.assertIn("copied https://a.example", self.out("_copy", "h:0"))
            self.assertIn("no homepage", self.out("_copy", "h:1"))
            self.assertIn("no homepage", self.out("_open", "gone:0"))
        finally:
            apps.open_url, apps.copy_text = orig
        self.assertEqual(seen, [("open", "https://a.example"), ("copy", "https://a.example")])
        self.assertTrue(self.out("_copy", "h:1").startswith("change-footer"))

    def test_search_needs_two_characters(self):
        self.rnd.update(search="a")
        self.assertEqual(self.out("_search"), apps.dim("type at least 2 characters").strip())


class InstallNames(unittest.TestCase):
    CANDS = apps.recommend([
        apps.candidate("nixpkgs", "sysview", score=0),
        apps.candidate("cask", "sysview", score=0),
        apps.candidate("cask", "sysview-beta", score=1, identity="sysviewbeta"),
        apps.candidate("brew", "ripgrep", score=0),
        apps.candidate("nixpkgs", "ripgrep-all", score=1, identity="ripgrepall"),
        apps.candidate("cask", "example/homebrew-tap/meshd-ui", score=0, identity="meshdui"),
        apps.candidate("mas", "Things 3", score=0, identity="things3", id=1),
        apps.candidate("nixpkgs", "python3Packages.ripgrep", score=3),
    ])

    def names(self, term, source=None):
        return [(x["source"], x["name"]) for x in apps.exact_matches(self.CANDS, term, source)]

    def test_exact_only_recommended_first(self):
        self.assertEqual(self.names("sysview"), [("cask", "sysview"), ("nixpkgs", "sysview")])
        self.assertEqual(self.names("SysView"), [("cask", "sysview"), ("nixpkgs", "sysview")])
        self.assertEqual(self.names("ripgrep"), [("brew", "ripgrep")])
        self.assertEqual(self.names("neo"), [])

    def test_source_flag(self):
        self.assertEqual(self.names("sysview", apps.SOURCE_FLAGS["nix"]), [("nixpkgs", "sysview")])
        self.assertEqual(self.names("ripgrep", apps.SOURCE_FLAGS["formula"]), [("brew", "ripgrep")])
        self.assertEqual(self.names("ripgrep", apps.SOURCE_FLAGS["cask"]), [])

    def test_tap_token_qualified_and_mas_title(self):
        self.assertEqual(self.names("meshd-ui"), [("cask", "example/homebrew-tap/meshd-ui")])
        self.assertEqual(self.names("example/tap/meshd-ui"), [("cask", "example/homebrew-tap/meshd-ui")])
        self.assertEqual(self.names("other/tap/meshd-ui"), [])
        self.assertEqual(self.names("things 3"), [("mas", "Things 3")])

    def test_declared_matches(self):
        data = {"cask": {"sysview": {}, "example/homebrew-tap/meshd-ui": {}},
                "nixpkgs": {"sysview": {"scope": "user"}, "ripgrep": {"scope": "user"}}}
        self.assertEqual(apps.declared_matches(data, "ripgrep"), [("nixpkgs", "ripgrep")])
        self.assertEqual(apps.declared_matches(data, "meshd-ui"), [("cask", "example/homebrew-tap/meshd-ui")])
        self.assertEqual(apps.declared_matches(data, "example/tap/meshd-ui"),
                         [("cask", "example/homebrew-tap/meshd-ui")])
        self.assertEqual(len(apps.declared_matches(data, "sysview")), 2)
        self.assertEqual(apps.declared_matches(data, "sysview", "cask"), [("cask", "sysview")])
        self.assertEqual(apps.declared_matches(data, "rip"), [])

    def test_subcommand_dispatch(self):
        w = apps.with_subcommand
        self.assertEqual(w([]), ["manage"])
        self.assertEqual(w(["inkwell"]), ["manage", "inkwell"])
        self.assertEqual(w(["install", "sysview"]), ["install", "sysview"])
        self.assertEqual(w(["remove", "x"]), ["remove", "x"])
        self.assertEqual(w(["--host", "mac2", "install", "x"]), ["install", "--host", "mac2", "x"])
        self.assertEqual(w(["--host", "install"]), ["manage", "--host", "install"])
        self.assertEqual(w(["-h"]), ["-h"])


class AppsJson(unittest.TestCase):
    def test_dump_is_sorted_and_stable(self):
        data = {"nixpkgs": {"b": {"scope": "user", "added": "2026-10-22"}},
                "cask": {"z": {}, "a": {"note": "ä"}}, "$schema": "x"}
        text = apps.dump(data)
        self.assertTrue(text.endswith("}\n"))
        self.assertLess(text.index('"$schema"'), text.index('"cask"'))
        self.assertLess(text.index('"a"'), text.index('"z"'))
        self.assertLess(text.index('"added"'), text.index('"scope"'))
        self.assertIn("ä", text)
        self.assertEqual(apps.dump(json.loads(text)), text)

    def test_find_and_declared(self):
        data = {"cask": {"inkwell": {}}, "nixpkgs": {"inkwell": {"scope": "user"}}, "mas": {"BetaBox": {"id": 1}}}
        self.assertEqual(apps.find_entries(data, "Inkwell"), [("cask", "inkwell"), ("nixpkgs", "inkwell")])
        self.assertEqual(apps.find_entries(data, "betabox"), [("mas", "BetaBox")])
        self.assertIn(("mas", "BetaBox"), apps.declared_set(data))


if __name__ == "__main__":
    unittest.main()
