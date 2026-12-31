# lib.devData: the client and the service against each other, on every
# interpreter the presets name.
{ pkgs, self }:
self.lib.devData.check {
  inherit pkgs;
  name = "lib-dev-data";
}
