"""Write a few fields of Core Lightning's `getinfo` to a file for bxctl-collector.

Access to lightningd's RPC socket is full access, so the collector never gets it.
This probe runs as the clightning user instead. It takes no input, calls only
`getinfo` and writes only the allowlisted fields below.
"""

import json
import os
import socket
import sys
import time

FIELDS = ["version", "blockheight", "num_peers", "num_active_channels",
          "num_inactive_channels", "num_pending_channels",
          "warning_bitcoind_sync", "warning_lightningd_sync"]
TIMEOUT = 10
MAX_REPLY = 1024 * 1024


def getinfo(rpc_file):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(TIMEOUT)
        sock.connect(rpc_file)
        sock.sendall(json.dumps(
            {"jsonrpc": "2.0", "id": "bxctl", "method": "getinfo", "params": {}}
        ).encode())
        reply = b""
        decoder = json.JSONDecoder()
        while len(reply) < MAX_REPLY:
            chunk = sock.recv(65536)
            if not chunk:
                break
            reply += chunk
            try:
                result, _ = decoder.raw_decode(reply.decode().lstrip())
                break
            except ValueError:
                continue
        else:
            raise RuntimeError("no complete reply")
    if result.get("error"):
        raise RuntimeError(result["error"].get("message"))
    return result["result"]


def write(path, content):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(content, f)
    os.replace(tmp, path)


def main():
    rpc_file, out_file, interval = sys.argv[1], sys.argv[2], int(sys.argv[3])
    while True:
        try:
            info = getinfo(rpc_file)
            data = {f: info.get(f) for f in FIELDS
                    if isinstance(info.get(f), (bool, int, float, str))}
            write(out_file, {"data": data, "error": None})
        except Exception as e:  # noqa: BLE001 - reported to the collector
            write(out_file, {"data": None, "error": f"{type(e).__name__}: {e}"})
        time.sleep(interval)


if __name__ == "__main__":
    main()
