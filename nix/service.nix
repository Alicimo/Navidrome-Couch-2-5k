flake:
{ config, lib, pkgs, utils, ... }:
let
  name = "navidrome-couch-2-5k";
  cfg = config.services.${name};
in
{
  options.services.${name} = {
    enable = lib.mkEnableOption "Couch to 5K workouts from Navidrome playlists";

    package = lib.mkPackageOption flake.packages.${pkgs.stdenv.hostPlatform.system} "default" { };

    listenAddress = lib.mkOption {
      type = lib.types.str;
      default = "127.0.0.1";
      description = "Address on which the HTTP server listens.";
    };

    port = lib.mkOption {
      type = lib.types.port;
      default = 8501;
      description = "Port on which the HTTP server listens.";
    };

    environmentFile = lib.mkOption {
      type = lib.types.strMatching "/.+";
      example = "/run/secrets/navidrome-couch-2-5k.env";
      description = ''
        Absolute path to a systemd environment file containing
        NAVIDROME_URL, NAVIDROME_USER, and NAVIDROME_PASSWORD.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = !lib.hasPrefix "${builtins.storeDir}/" cfg.environmentFile;
        message = "services.${name}.environmentFile must be outside the Nix store.";
      }
    ];

    systemd.services.${name} = {
      description = "Navidrome Couch to 5K";
      wantedBy = [ "multi-user.target" ];
      wants = [ "network-online.target" ];
      after = [ "network-online.target" ];

      environment.COUCH25K_DATA_DIR = "%S/${name}";

      serviceConfig = {
        ExecStart = utils.escapeSystemdExecArgs [
          (lib.getExe cfg.package)
          "--host"
          cfg.listenAddress
          "--port"
          (toString cfg.port)
        ];
        DynamicUser = true;
        StateDirectory = name;
        StateDirectoryMode = "0700";
        EnvironmentFile = [ cfg.environmentFile ];
        Restart = "on-failure";
      };
    };
  };
}
