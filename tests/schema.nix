# apps.schema.json against the module: the same sources, fields and scopes
# as lib/spec.nix (evaluated), and the example valid, the broken example
# not (check-jsonschema).
{ pkgs }:

let
  inherit (pkgs) lib;
  spec = import ../lib/spec.nix;
  schema = lib.importJSON ../apps.schema.json;

  entryOf =
    source:
    let
      e = schema.properties.${source}.additionalProperties;
    in
    if e ? "$ref" then schema."$defs".${lib.removePrefix "#/$defs/" e."$ref"} else e;
  fields = source: lib.sort lib.lessThan (lib.attrNames (entryOf source).properties);
  sorted = lib.sort lib.lessThan;

  mismatches =
    lib.optional (
      sorted (lib.remove "$schema" (lib.attrNames schema.properties)) != sorted spec.sources
    ) "top-level sources"
    ++ lib.concatMap (
      s: lib.optional (fields s != sorted spec.fieldsOf.${s}) "fields of ${s}"
    ) spec.sources
    ++ lib.optional (
      sorted (entryOf "nixpkgs").properties.scope.enum != sorted spec.scopes
    ) "nixpkgs scopes";
in
if mismatches != [ ] then
  throw "apps.schema.json differs from lib/spec.nix in: ${lib.concatStringsSep ", " mismatches}"
else
  pkgs.runCommand "darwin-apps-schema"
    {
      nativeBuildInputs = [ pkgs.check-jsonschema ];
    }
    ''
      check-jsonschema --schemafile ${../apps.schema.json} ${../examples/apps.json}
      if check-jsonschema --schemafile ${../apps.schema.json} ${../examples/invalid.json} >/dev/null 2>&1; then
        echo "examples/invalid.json passed the schema" >&2
        exit 1
      fi
      touch $out
    ''
