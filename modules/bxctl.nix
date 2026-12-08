{ config, lib, pkgs, ... }:

# bxctl collector: read-only node status for bxctl and other local readers.
#
# The collector (unit `bxctl`) runs as its own user, `bxctl-collector`, which
# holds only read-only credentials: a bitcoind RPC user with a short whitelist
# and an lnd macaroon with `info:read`. It's in none of the bitcoind, lnd and
# clightning groups. Core Lightning has no read-only access to its RPC socket,
# so the fixed bxctl-clightning-probe runs as the clightning user and passes
# only a few `getinfo` fields to the collector through a file. Likewise,
# bxctl-units-probe reads the unit states over D-Bus, which can resolve names,
# so the collector, which has network access, gets no D-Bus. The probes take
# no input and have no network.
#
# The collector serves its JSON snapshot on a Unix socket that only members of
# group `bxctl` (the operator) can connect to.

with lib;
let
  options.services.bxctl = {
    enable = mkEnableOption ''
      the bxctl collector, which gathers read-only status of the node and its
      services and serves it as JSON on the Unix socket {option}`services.bxctl.socket`
      to members of group `bxctl`, like the operator
    '';
    socket = mkOption {
      type = types.path;
      default = "/run/bxctl/collector.sock";
      readOnly = true;
      description = "The Unix socket where the collector serves its JSON snapshot.";
    };
    group = mkOption {
      type = types.str;
      default = "bxctl";
      readOnly = true;
      description = "Members of this group can read the collector's socket.";
    };
  };

  cfg = config.services.bxctl;
  nbLib = config.nix-bitcoin.lib;
  nbPkgs = config.nix-bitcoin.pkgs;
  secretsDir = config.nix-bitcoin.secretsDir;
  inherit (config.services) bitcoind lnd clightning;

  user = "bxctl-collector";
  # The probes write their files for the collector with this group
  probeGroup = "bxctl-probe";
  unitsProbeUser = "bxctl-units";
  unitsProbeDir = "/run/bxctl-units-probe";
  unitsProbeFile = "${unitsProbeDir}/units.json";
  clightningProbeDir = "/run/bxctl-clightning-probe";
  clightningProbeFile = "${clightningProbeDir}/getinfo.json";
  rpcUser = "bxctl";

  python = "${pkgs.python3}/bin/python3";

  # Each probe writes one file, readable by group `probeGroup`, and has no network
  probeHardening = nbLib.defaultHardening // {
    UMask = "0027";
    RuntimeDirectoryMode = "0750";
    Restart = "on-failure";
    RestartSec = "10s";
    PrivateNetwork = true;
    RestrictAddressFamilies = "AF_UNIX";
  };

  # Read-only RPCs; see the collector for the fields it keeps
  rpcWhitelist = [ "getblockchaininfo" "getnetworkinfo" "getmempoolinfo" "uptime" ];

  # bitcoinix services whose systemd unit state the collector shows
  unitNames = filter (name: config.services.${name}.enable or false) [
    "bitcoind" "clightning" "lnd" "electrs" "fulcrum" "mempool" "nbxplorer"
    "btcpayserver" "rtl" "cdk-mintd" "orchard" "unbeholden-lnurl" "i2pd" "tor" "nginx"
  ];

  versions = mapAttrs (_: pkg: pkg.version or null) (filterAttrs (name: _: config.services.${name}.enable) {
    inherit (nbPkgs) bitcoind electrs fulcrum;
    clightning = clightning.package;
    lnd = lnd.package;
  });

  # Filesystems to report, by the data dir that they hold
  disks = { root = "/"; }
    // filterAttrs (name: _: config.services.${name}.enable) {
      bitcoind = bitcoind.dataDir;
      clightning = clightning.dataDir;
      lnd = lnd.dataDir;
      electrs = config.services.electrs.dataDir;
      fulcrum = config.services.fulcrum.dataDir;
    };

  collectorConfig = pkgs.writeText "bxctl-collector.json" (builtins.toJSON {
    inherit (config.nix-bitcoin) revision;
    inherit versions;
    sources = {
      system = { interval = 2; inherit disks; };
      units = { interval = 5; units = unitNames; probeFile = unitsProbeFile; };
      bitcoind = if bitcoind.enable then {
        interval = 5;
        url = "http://${nbLib.addressWithPort bitcoind.rpc.address bitcoind.rpc.port}/";
        user = rpcUser;
        passwordFile = "${secretsDir}/bitcoin-rpcpassword-${rpcUser}";
      } else null;
      lnd = if lnd.enable then {
        interval = 10;
        url = "https://${nbLib.addressWithPort lnd.restAddress lnd.restPort}";
        certFile = lnd.certPath;
        macaroonFile = "/run/lnd/bxctl.macaroon";
      } else null;
      clightning = if clightning.enable then {
        interval = 10;
        probeFile = clightningProbeFile;
      } else null;
    };
  });
in {
  inherit options;

  config = mkIf cfg.enable (mkMerge [
  {
    systemd.sockets.bxctl = {
      wantedBy = [ "sockets.target" ];
      socketConfig = {
        ListenStream = cfg.socket;
        SocketUser = "root";
        SocketGroup = cfg.group;
        SocketMode = "0660";
        DirectoryMode = "0755";
        Backlog = 16;
      };
    };

    systemd.services.bxctl = {
      description = "bxctl collector";
      wantedBy = [ "multi-user.target" ];
      requires = [ "bxctl.socket" ];
      # Only order, never pull in or stop with a backend: a stopped backend is
      # a state to report.
      after = [ "bxctl.socket" "nix-bitcoin-secrets.target" ]
        ++ optional bitcoind.enable "bitcoind.service"
        ++ optional lnd.enable "lnd.service"
        ++ [ "bxctl-units-probe.service" ]
        ++ optional clightning.enable "bxctl-clightning-probe.service";
      serviceConfig = nbLib.defaultHardening // {
        ExecStart = "${python} -I ${./bxctl/collector.py} ${collectorConfig}";
        User = user;
        Group = user;
        Restart = "on-failure";
        RestartSec = "10s";
        # Show memory, load and uptime from /proc/{meminfo,loadavg,uptime}
        ProcSubset = "all";
      } // nbLib.allowLocalIPAddresses;
    };

    systemd.services.bxctl-units-probe = {
      description = "systemd unit states for bxctl-collector";
      wantedBy = [ "multi-user.target" ];
      serviceConfig = probeHardening // {
        ExecStart = "${python} -I ${./bxctl/units-probe.py} "
          + "${config.systemd.package}/bin/systemctl ${unitsProbeFile} 5 "
          + escapeShellArgs unitNames;
        User = unitsProbeUser;
        Group = probeGroup;
        RuntimeDirectory = baseNameOf unitsProbeDir;
      };
    };
    users.users.${unitsProbeUser} = {
      isSystemUser = true;
      group = probeGroup;
    };
    users.groups.${probeGroup} = {};

    users.users.${user} = {
      isSystemUser = true;
      group = user;
      extraGroups = [ probeGroup ];
    };
    users.groups.${user} = {};
    users.groups.${cfg.group} = {};

    nix-bitcoin.operator.groups = [ cfg.group ];
  }

  (mkIf bitcoind.enable {
    services.bitcoind.rpc.users.${rpcUser} = {
      passwordHMACFromFile = true;
      rpcwhitelist = rpcWhitelist;
    };
    nix-bitcoin.secrets = {
      "bitcoin-rpcpassword-${rpcUser}" = {
        inherit (bitcoind) user;
        group = user;
      };
      "bitcoin-HMAC-${rpcUser}".user = bitcoind.user;
    };
    nix-bitcoin.generateSecretsCmds.bxctl = ''
      makeBitcoinRPCPassword ${rpcUser}
    '';
  })

  (mkIf lnd.enable {
    services.lnd.macaroons.bxctl = {
      inherit user;
      permissions = ''{"entity":"info","action":"read"}'';
    };
  })

  (mkIf clightning.enable {
    systemd.services.bxctl-clightning-probe = {
      description = "Core Lightning status for bxctl-collector";
      wantedBy = [ "multi-user.target" ];
      after = [ "clightning.service" ];
      serviceConfig = probeHardening // {
        ExecStart = "${python} -I ${./bxctl/clightning-probe.py} "
          + "${clightning.networkDir}/lightning-rpc ${clightningProbeFile} 10";
        User = clightning.user;
        Group = probeGroup;
        RuntimeDirectory = baseNameOf clightningProbeDir;
      };
    };
  })
  ]);
}
