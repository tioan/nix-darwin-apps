# The software of a nix-darwin host as data: one JSON file, written by the
# `apps` tool (tool/) and readable by hand.
#
# A host opts in with `darwinApps.file = ./apps.json;`. Without it nothing
# below applies. The file has one object per source, keyed by the name in
# that source:
#   cask     -> homebrew.casks          { note?, added? }
#   brew     -> homebrew.brews          { note?, added? }
#   mas      -> homebrew.masApps        { id, note?, added? }
#   nixpkgs  -> by scope: system = environment.systemPackages,
#               user = the primary user's home.packages (home-manager),
#               font = fonts.packages   { scope, note?, added? }
# The note is what a comment next to the entry would say; added is the day
# it came in (YYYY-MM-DD). Editor completion comes from apps.schema.json.
#
# The file is checked when the configuration is evaluated - unknown
# sources or fields, a nixpkgs attribute that does not exist, a Homebrew
# entry from a tap the host does not pin - and every problem is reported
# at once. Taps themselves stay Nix (nix-homebrew.taps, else homebrew.taps,
# in the host's configuration): they need inputs.
{
  config,
  lib,
  pkgs,
  options,
  ...
}:

let
  cfg = config.darwinApps;
  inherit (import ../lib/spec.nix) sources scopes fieldsOf;

  raw = lib.importJSON cfg.file;
  data = lib.genAttrs sources (s: raw.${s} or { });

  lookup = name: lib.attrByPath (lib.splitString "." name) null pkgs;

  # The taps the host pins: nix-homebrew.taps where nix-homebrew is
  # imported (keyed "owner/homebrew-name"), else homebrew.taps.
  taps =
    if options ? nix-homebrew then
      lib.attrNames config.nix-homebrew.taps
    else
      map (t: t.name or t) config.homebrew.taps;

  # "owner/homebrew-tap/name" or "owner/tap/name" needs that tap pinned;
  # plain names come from homebrew-core / homebrew-cask.
  tapOf =
    name:
    let
      parts = lib.splitString "/" name;
    in
    if lib.length parts == 3 then "${lib.elemAt parts 0}/${lib.elemAt parts 1}" else null;
  tapPinned =
    tap:
    let
      owner = lib.head (lib.splitString "/" tap);
      repo = lib.last (lib.splitString "/" tap);
    in
    lib.elem tap taps || lib.elem "${owner}/homebrew-${repo}" taps;

  isDate = v: lib.isString v && builtins.match "[0-9]{4}-[0-9]{2}-[0-9]{2}" v != null;

  entryErrors =
    source: name: e:
    let
      at = "${source}.${name}";
      unknown = lib.subtractLists fieldsOf.${source} (lib.attrNames e);
    in
    lib.optional (!lib.isAttrs e) "${at}: must be an object"
    ++ lib.optionals (lib.isAttrs e) (
      lib.optional (unknown != [ ]) "${at}: unknown field(s) ${lib.concatStringsSep ", " unknown}"
      ++ lib.optional (
        e ? note && !(lib.isString e.note && e.note != "")
      ) "${at}: note must be a non-empty string"
      ++ lib.optional (e ? added && !isDate e.added) "${at}: added must be YYYY-MM-DD"
      ++ lib.optional (source == "mas" && !(e ? id && lib.isInt e.id)) "${at}: needs an integer id"
      ++ lib.optionals (source == "nixpkgs") (
        lib.optional (
          !(lib.elem (e.scope or null) scopes)
        ) "${at}: scope must be one of ${lib.concatStringsSep ", " scopes}"
        ++ lib.optional (lookup name == null) "${at}: no such attribute in nixpkgs"
      )
      ++ lib.optional (
        lib.elem source [
          "cask"
          "brew"
        ]
        && tapOf name != null
        && !tapPinned (tapOf name)
      ) "${at}: tap ${tapOf name} is not pinned (nix-homebrew.taps or homebrew.taps)"
    );

  errors =
    lib.optional (!lib.isAttrs raw) "must be a JSON object"
    ++ map (k: "unknown top-level key ${k}") (
      lib.subtractLists ([ "$schema" ] ++ sources) (lib.attrNames raw)
    )
    ++ lib.concatMap (s: lib.concatLists (lib.mapAttrsToList (entryErrors s) data.${s})) sources
    ++ lib.optional (
      !config.homebrew.enable && (data.cask != { } || data.brew != { } || data.mas != { })
    ) "cask/brew/mas entries need homebrew.enable"
    ++ lib.optional (
      !(options ? home-manager) && lib.any (e: (e.scope or null) == "user") (lib.attrValues data.nixpkgs)
    ) "nixpkgs entries with scope user need home-manager";

  host = config.networking.hostName;
  checked =
    if errors == [ ] then
      data
    else
      throw "apps file${lib.optionalString (host != null) " of ${host}"} is invalid:\n${
        lib.concatMapStringsSep "\n" (e: "  - ${e}") errors
      }";

  packagesIn =
    scope: map lookup (lib.attrNames (lib.filterAttrs (_: e: e.scope == scope) checked.nixpkgs));
in
{
  options.darwinApps.file = lib.mkOption {
    type = lib.types.nullOr lib.types.path;
    default = null;
    example = lib.literalExpression "./apps.json";
    description = "The host's apps file (JSON, see apps.schema.json); null leaves the host's software to its configuration.";
  };

  config = lib.mkIf (cfg.file != null) (
    lib.mkMerge [
      {
        homebrew.casks = lib.attrNames checked.cask;
        homebrew.brews = lib.attrNames checked.brew;
        homebrew.masApps = lib.mapAttrs (_: e: e.id) checked.mas;
        environment.systemPackages = packagesIn "system";
        fonts.packages = packagesIn "font";
      }
      # home-manager is not imported on every host.
      (lib.optionalAttrs (options ? home-manager) {
        home-manager.users.${config.system.primaryUser}.home.packages = packagesIn "user";
      })
    ]
  );
}
