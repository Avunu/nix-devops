# packages/security-scorecard.nix: the report's unit tests, and one run of the
# packaged command.
{ pkgs, self }:
let
  checks = self.lib.checks.mk {
    inherit pkgs;
    product = "nix-devops";
  };
  scorecard = self.packages.${pkgs.stdenv.hostPlatform.system}.security-scorecard;
  python = pkgs.python3.withPackages (ps: [ ps.pyyaml ]);
in
checks.script "security-scorecard"
  {
    tools = [
      python
      scorecard
    ];
  }
  ''
    PYTHONPATH=${../python} python -m unittest discover -v -s ${../tests/scorecard}

    printf '%s\n' \
      'source: {guide: Example}' \
      'rules: [{id: X-1, severity: high, status: gap, title: An example}]' > rules.yaml
    security-scorecard rules.yaml > report.md
    grep -F '| X-1 | gap | An example |' report.md
  ''
