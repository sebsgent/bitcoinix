"""bxctl collector: gathers read-only node status and serves it as JSON.

Each source refreshes in its own thread at its own interval and keeps only
allowlisted fields. The latest snapshot is served on the Unix socket that
systemd passes in (fd 3). A client only connects and reads: the collector never
reads from a client, so there's no request to parse.
"""

import base64
import json
import os
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request

SCHEMA_VERSION = 1
SD_LISTEN_FDS_START = 3
# The snapshot is a few KiB. A client that doesn't read is dropped after this.
SEND_TIMEOUT = 2
RPC_TIMEOUT = 10


def log(msg):
    print(msg, file=sys.stderr, flush=True)


class State:
    def __init__(self, static):
        self.lock = threading.Lock()
        self.static = static
        self.sources = {}
        self.encoded = b""
        self.encode()

    def update(self, name, data=None, error=None):
        now = int(time.time())
        with self.lock:
            entry = self.sources.setdefault(name, {"updated_at": None, "error": None, "data": None})
            entry["checked_at"] = now
            if error is None:
                entry.update(updated_at=now, error=None, data=data)
            else:
                # Keep the last good data, so a client can show how old it is
                entry["error"] = error
            self.encode()

    def encode(self):
        snapshot = dict(self.static)
        snapshot["generated_at"] = int(time.time())
        snapshot["sources"] = self.sources
        self.encoded = (json.dumps(snapshot, sort_keys=True) + "\n").encode()

    def get(self):
        with self.lock:
            return self.encoded


def pick(src, fields):
    """Copy only the allowlisted fields that have a JSON scalar value."""
    out = {}
    for field in fields:
        value = src.get(field)
        if isinstance(value, (bool, int, float, str)) or value is None:
            out[field] = value
    return out


def read_file(path, limit=4096):
    with open(path, "rb") as f:
        return f.read(limit)


# System

def read_meminfo():
    info = {}
    for line in read_file("/proc/meminfo", 65536).decode().splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts:
            # Values are in KiB
            info[key] = int(parts[0]) * 1024
    return info


def system_source(cfg):
    meminfo = read_meminfo()
    uptime = float(read_file("/proc/uptime").split()[0])
    load = [float(v) for v in read_file("/proc/loadavg").split()[:3]]
    disks = []
    for name, path in sorted(cfg["disks"].items()):
        entry = {"name": name, "path": path}
        try:
            st = os.statvfs(path)
            entry.update(
                filesystem=os.stat(path).st_dev,
                total_bytes=st.f_blocks * st.f_frsize,
                available_bytes=st.f_bavail * st.f_frsize,
                used_bytes=(st.f_blocks - st.f_bfree) * st.f_frsize,
            )
        except OSError as e:
            entry["error"] = e.strerror or str(e)
        disks.append(entry)
    return {
        "uptime_seconds": int(uptime),
        "load_average": load,
        "cpu_count": os.cpu_count(),
        "memory": {
            "total_bytes": meminfo.get("MemTotal"),
            "available_bytes": meminfo.get("MemAvailable"),
        },
        "swap": {
            "total_bytes": meminfo.get("SwapTotal"),
            "free_bytes": meminfo.get("SwapFree"),
        },
        "disks": disks,
    }


# Probe files, written by bxctl-units-probe and bxctl-clightning-probe

def read_probe(cfg):
    st = os.stat(cfg["probeFile"])
    probe = json.loads(read_file(cfg["probeFile"], 1024 * 1024))
    if time.time() - st.st_mtime > 3 * cfg["interval"] + 30:
        raise RuntimeError("the probe's output is stale")
    if probe.get("error"):
        raise RuntimeError(str(probe["error"]))
    return probe.get("data") or {}


UNIT_FIELDS = ["load_state", "active_state", "sub_state", "result", "since", "restarts"]


def units_source(cfg):
    data = read_probe(cfg)
    return {unit: pick(data[unit], UNIT_FIELDS)
            for unit in cfg["units"] if isinstance(data.get(unit), dict)}


# bitcoind

def bitcoind_rpc(cfg, method):
    password = read_file(cfg["passwordFile"]).decode().strip()
    auth = base64.b64encode(f"{cfg['user']}:{password}".encode()).decode()
    body = json.dumps({"jsonrpc": "1.0", "id": "bxctl", "method": method, "params": []}).encode()
    request = urllib.request.Request(
        cfg["url"], data=body,
        headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=RPC_TIMEOUT) as response:
            reply = json.load(response)
    except urllib.error.HTTPError as e:
        # bitcoind answers RPC errors, like 'Loading block index', with HTTP 500
        try:
            reply = json.load(e)
        except ValueError:
            raise RuntimeError(f"{method}: HTTP {e.code}") from None
    if reply.get("error"):
        raise RuntimeError(f"{method}: {reply['error'].get('message')}")
    return reply["result"]


def bitcoind_source(cfg):
    chain = bitcoind_rpc(cfg, "getblockchaininfo")
    # getnetworkinfo also returns the node's local addresses. Keep only counts.
    network = bitcoind_rpc(cfg, "getnetworkinfo")
    mempool = bitcoind_rpc(cfg, "getmempoolinfo")
    uptime = bitcoind_rpc(cfg, "uptime")
    return {
        **pick(chain, ["chain", "blocks", "headers", "verificationprogress",
                       "initialblockdownload", "pruned", "size_on_disk"]),
        "connections": pick(network, ["connections", "connections_in", "connections_out"]),
        "mempool": pick(mempool, ["loaded", "size", "bytes", "usage", "maxmempool"]),
        "uptime_seconds": uptime if isinstance(uptime, int) else None,
    }


# lnd

def lnd_source(cfg):
    macaroon = read_file(cfg["macaroonFile"]).hex()
    # lnd's cert is self-signed and pinned here as the only CA. Its names need
    # not include the address we connect to, so skip the hostname check.
    context = ssl.create_default_context(cafile=cfg["certFile"])
    context.check_hostname = False
    request = urllib.request.Request(
        cfg["url"] + "/v1/getinfo", headers={"Grpc-Metadata-macaroon": macaroon},
    )
    with urllib.request.urlopen(request, timeout=RPC_TIMEOUT, context=context) as response:
        info = json.load(response)
    data = pick(info, ["version", "synced_to_chain", "synced_to_graph"])
    # lnd's REST API encodes 64-bit integers as strings, and omits zero values
    for field in ["block_height", "num_peers", "num_active_channels",
                  "num_inactive_channels", "num_pending_channels"]:
        try:
            data[field] = int(info.get(field, 0))
        except (TypeError, ValueError):
            data[field] = None
    return data


# Core Lightning

def clightning_source(cfg):
    return pick(read_probe(cfg), CLIGHTNING_FIELDS)


CLIGHTNING_FIELDS = ["version", "blockheight", "num_peers", "num_active_channels",
                     "num_inactive_channels", "num_pending_channels",
                     "warning_bitcoind_sync", "warning_lightningd_sync"]


def run_source(state, name, fn, cfg, interval):
    while True:
        try:
            state.update(name, data=fn(cfg))
        except Exception as e:  # noqa: BLE001 - a failing source is reported, not fatal
            error = f"{type(e).__name__}: {e}"
            log(f"{name}: {error}")
            state.update(name, error=error)
        time.sleep(interval)


def serve(state):
    if os.environ.get("LISTEN_FDS") != "1":
        sys.exit("bxctl-collector: expected one socket from systemd")
    listener = socket.socket(fileno=SD_LISTEN_FDS_START)
    while True:
        conn, _ = listener.accept()
        try:
            conn.settimeout(SEND_TIMEOUT)
            conn.sendall(state.get())
            conn.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        finally:
            conn.close()


SOURCES = {
    "system": system_source,
    "units": units_source,
    "bitcoind": bitcoind_source,
    "lnd": lnd_source,
    "clightning": clightning_source,
}


def main():
    with open(sys.argv[1]) as f:
        cfg = json.load(f)
    state = State({
        "schema": SCHEMA_VERSION,
        "bitcoinix": {"revision": cfg["revision"]},
        "versions": cfg["versions"],
    })
    for name, fn in SOURCES.items():
        source_cfg = cfg["sources"].get(name)
        if source_cfg is None:
            continue
        threading.Thread(
            target=run_source, name=name, daemon=True,
            args=(state, name, fn, source_cfg, source_cfg["interval"]),
        ).start()
    serve(state)


if __name__ == "__main__":
    main()
