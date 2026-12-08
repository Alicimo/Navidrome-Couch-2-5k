{
  description = "Couch to 5K audio workouts from Navidrome playlists";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    pyproject-nix = {
      url = "github:pyproject-nix/pyproject.nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    uv2nix = {
      url = "github:pyproject-nix/uv2nix";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.pyproject-nix.follows = "pyproject-nix";
    };
  };

  outputs = { self, nixpkgs, pyproject-nix, uv2nix }:
    let
      forSystems = nixpkgs.lib.genAttrs [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];
      workspace = uv2nix.lib.workspace.loadWorkspace { workspaceRoot = ./.; };
      pythonOverlay = workspace.mkPyprojectOverlay { sourcePreference = "wheel"; };
    in
    {
      packages = forSystems (system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          pythonSet = (pkgs.callPackage pyproject-nix.build.packages {
            python = pkgs.python313;
          }).overrideScope pythonOverlay;
          pythonEnv = pythonSet.mkVirtualEnv "navidrome-couch-2-5k-python" workspace.deps.default;
          source = pkgs.runCommand "navidrome-couch-2-5k-source" { } ''
            mkdir -p "$out"
            cp ${./app.py} "$out/app.py"
            cp -r ${./couch25k} "$out/couch25k"
          '';
        in
        {
          default = pkgs.writeShellApplication {
            name = "navidrome-couch-2-5k";
            runtimeInputs = [ pkgs.ffmpeg pkgs.espeak-ng pythonEnv ];
            text = ''
              export COUCH25K_DATA_DIR="''${COUCH25K_DATA_DIR:-''${XDG_DATA_HOME:-$HOME/.local/share}/navidrome-couch-2-5k}"
              export COUCH25K_MEDIA_DIR="''${COUCH25K_MEDIA_DIR:-$COUCH25K_DATA_DIR/app/static}"
              exec uvicorn app:create_app --factory --app-dir ${source} "$@"
            '';
          };
        });

      devShells = forSystems (system:
        let pkgs = nixpkgs.legacyPackages.${system}; in {
          default = pkgs.mkShell {
            packages = [ pkgs.python313 pkgs.uv pkgs.ffmpeg pkgs.espeak-ng ];
          };
        });

      nixosModules.default = import ./nix/service.nix self;
    };
}
