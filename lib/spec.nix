# The apps file's format in one place: its sources, the nixpkgs scopes and
# the fields of each source. Read by modules/apps.nix (the check) and by
# tests/schema.nix, which keeps apps.schema.json in step with it.
{
  sources = [
    "cask"
    "brew"
    "mas"
    "nixpkgs"
  ];
  scopes = [
    "system"
    "user"
    "font"
  ];
  fieldsOf = {
    cask = [
      "note"
      "added"
    ];
    brew = [
      "note"
      "added"
    ];
    mas = [
      "id"
      "note"
      "added"
    ];
    nixpkgs = [
      "scope"
      "note"
      "added"
    ];
  };
}
