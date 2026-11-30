# darwin-rebuild-guard (rebuild.sh): build, diff and switch a nix-darwin
# host with a summary, and stop before Homebrew's zap cleanup removes
# anything unasked. nvd and jq come with it; nix, brew, sort, comm and join
# are the Mac's.
{
  lib,
  stdenvNoCC,
  makeWrapper,
  nvd,
  jq,
  shellcheck,
}:

stdenvNoCC.mkDerivation {
  pname = "darwin-rebuild-guard";
  version = "0.1.0";
  src = lib.fileset.toSource {
    root = ./.;
    fileset = ./rebuild.sh;
  };
  nativeBuildInputs = [ makeWrapper ];
  nativeCheckInputs = [ shellcheck ];
  doCheck = true;
  checkPhase = ''
    runHook preCheck
    shellcheck rebuild.sh
    runHook postCheck
  '';
  installPhase = ''
    runHook preInstall
    install -Dm755 rebuild.sh $out/libexec/darwin-rebuild-guard/rebuild.sh
    makeWrapper $out/libexec/darwin-rebuild-guard/rebuild.sh $out/bin/darwin-rebuild-guard \
      --set DARWIN_REBUILD_GUARD_PATH ${
        lib.makeBinPath [
          nvd
          jq
        ]
      }
    runHook postInstall
  '';
  meta = {
    description = "Build, diff and switch a nix-darwin host without Homebrew removing anything unasked";
    license = lib.licenses.mit;
    platforms = lib.platforms.darwin;
    mainProgram = "darwin-rebuild-guard";
  };
}
