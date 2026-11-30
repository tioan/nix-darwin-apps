# darwin-apps - the `apps` tool for a nix-darwin host's apps file (see
# apps.py): `apps [term]` the search round, `apps install|uninstall|list|
# search` as with brew, plus the short forms `apps-list` and `apps-rm`.
# Python's standard library only, plus fzf for picking and
# darwin-rebuild-guard for the default switch; nix and git come from the
# Mac. The unit tests run in checkPhase, so building it tests it.
{
  lib,
  stdenvNoCC,
  python3,
  fzf,
  makeWrapper,
  darwin-rebuild-guard ? null,
}:

stdenvNoCC.mkDerivation {
  pname = "darwin-apps";
  version = "0.1.0";
  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.unions [
      ./apps.py
      ./test_apps.py
    ];
  };
  nativeBuildInputs = [ makeWrapper ];
  nativeCheckInputs = [ python3 ];
  doCheck = true;
  checkPhase = ''
    runHook preCheck
    python3 -m unittest -v test_apps
    runHook postCheck
  '';
  installPhase = ''
    runHook preInstall
    install -Dm644 apps.py $out/libexec/darwin-apps/apps.py
    makeWrapper ${python3}/bin/python3 $out/bin/darwin-apps \
      --add-flags $out/libexec/darwin-apps/apps.py \
      --prefix PATH : ${
        lib.makeBinPath ([ fzf ] ++ lib.optional (darwin-rebuild-guard != null) darwin-rebuild-guard)
      }
    makeWrapper $out/bin/darwin-apps $out/bin/apps
    makeWrapper $out/bin/darwin-apps $out/bin/apps-list --add-flags list
    makeWrapper $out/bin/darwin-apps $out/bin/apps-rm --add-flags rm
    runHook postInstall
  '';
  meta = {
    description = "Search, add and remove the software of a nix-darwin host in its apps file";
    license = lib.licenses.mit;
    platforms = lib.platforms.darwin;
    mainProgram = "darwin-apps";
  };
}
