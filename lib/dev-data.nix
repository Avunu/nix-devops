# Development data: sanitized copies of a production database, for the people
# in a project's group (docs/library.md, Development data). The protocol's two
# halves are python/dev_data.py and python/dev_data_server.py; their docstrings
# say the rest.
{ lib }:

let
  pythonLib = import ./python { inherit lib; };
  modulesOf =
    pkgs: name: files:
    pkgs.runCommandLocal "${name}-modules" { } (
      ''
        mkdir -p "$out"
      ''
      + lib.concatMapStrings (f: ''
        cp ${f} "$out/${baseNameOf f}"
      '') files
    );
in
rec {
  # The client, for a product that imports it in-process: copy it into the
  # product's package (docs/library.md, design rule 6), e.g. as `_dev_data.py`.
  module = ../python/dev_data.py;

  # The client as a command: `<label>-dev-data {list,fetch} URL PROJECT`.
  command =
    {
      pkgs,
      label,
      python ? pkgs.python3,
      name ? "${label}-dev-data",
    }:
    pythonLib.command {
      inherit pkgs name python;
      modules = modulesOf pkgs name [ module ];
      imports = "import dev_data";
      main = "dev_data.main(sys.argv[1:], label=${builtins.toJSON label}, prog=${builtins.toJSON name})";
    };

  # The service: `dev-data-server CONFIG.json`. The configuration names rclone
  # and age, so that a host's own are used.
  server =
    {
      pkgs,
      python ? pkgs.python3,
      name ? "dev-data-server",
    }:
    pythonLib.command {
      inherit pkgs name python;
      modules = modulesOf pkgs name [ ../python/dev_data_server.py ];
      imports = "import dev_data_server";
      main = "dev_data_server.main(sys.argv[1:])";
    };

  # The two against each other, with a stub identity provider and a real rclone
  # and age, on every interpreter a preset names.
  check =
    {
      pkgs,
      product ? "nix-devops",
      name ? "dev-data",
      interpreters ? pythonLib.defaultInterpreters,
    }:
    let
      checks = (import ./checks { inherit lib; }).mk { inherit pkgs product; };
      run =
        attr:
        let
          python = pkgs.${attr};
        in
        ''
          echo "== ${attr} (${python.version})"
          ${python.interpreter} -I ${../tests/test_dev_data.py} ${../python} 2>&1
          ${
            lib.getExe (command {
              inherit pkgs python;
              label = "stub-nix";
            })
          } --help > /dev/null
          if ${
            lib.getExe (server {
              inherit pkgs python;
            })
          } 2> /dev/null; then exit 1; fi
        '';
    in
    checks.script name {
      tools = [
        pkgs.age
        pkgs.rclone
      ];
    } "{ ${lib.concatMapStrings run interpreters} } | tee \"$out\"";
}
