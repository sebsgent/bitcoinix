#### bxctl collector

The new, optional `services.bxctl` collector serves read-only status of the node and its
services as JSON to the operator: system resources, disk usage of the data dirs, systemd
unit states, and counts and sync state from bitcoind, lnd and Core Lightning. It holds
only read-only credentials. See [bxctl collector](../../service/bxctl.md).
