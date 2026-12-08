# bxctl collector

`services.bxctl.enable = true;` runs a collector that gathers the status of the node
and its services and serves it as JSON. It's the data source for the upcoming `bxctl`
command, and it's off by default, also with the `secure-node.nix` preset.

The collector only reads, and the system enforces this, not the collector:

- It runs as user `bxctl-collector`, which is in none of the groups of bitcoind,
  lnd and Core Lightning.
- It calls bitcoind as RPC user `bxctl`, which may only call `getblockchaininfo`,
  `getnetworkinfo`, `getmempoolinfo` and `uptime`.
- It calls lnd with the macaroon `/run/lnd/bxctl.macaroon`, which only grants
  `info:read`.
- Access to Core Lightning's RPC socket can't be limited, so the collector gets none.
  Instead, `bxctl-clightning-probe` runs as the clightning user, calls only `getinfo`
  and passes a few of its fields to the collector through a file.
- The collector can only reach local addresses and can't use D-Bus or other local
  name resolvers. `bxctl-units-probe`, which has no network, reads the unit states
  from systemd and passes them on through a file.

The snapshot holds system uptime, load, memory, swap and the disk usage of the data
dirs, the state of the bitcoinix systemd units, and counts and sync state from bitcoind,
lnd and Core Lightning. It leaves out node IDs, addresses, peers and balances.

Members of group `bxctl`, like the operator, can read it from the socket at
`/run/bxctl/collector.sock`. A client only connects and reads, e.g. with `socat`
(`nix shell nixpkgs#socat`):
```shell
socat -u UNIX-CONNECT:/run/bxctl/collector.sock - | jq .sources.bitcoind
```
Each entry under `sources` has `data` from the last successful update, the time of that
update in `updated_at`, and an `error` when the last attempt failed. A stopped service
shows up as an error; the collector never starts or stops one.

Enabling the collector adds an RPC user to bitcoind and a macaroon to lnd, so the
next switch restarts both.
