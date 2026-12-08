"""Write the state of bitcoinix systemd units to a file for bxctl-collector.

`systemctl show` needs the D-Bus system bus, which can also resolve host names.
bxctl-collector has network access, so it gets no D-Bus. This probe has no
network, takes no input and asks systemd only for the units in its config.
"""

import json
import os
import subprocess
import sys
import time

PROPERTIES = ["Id", "LoadState", "ActiveState", "SubState", "Result",
              "StateChangeTimestamp", "NRestarts"]
TIMEOUT = 10


def unit_states(systemctl, units):
    out = subprocess.run(
        [systemctl, "show", "--timestamp=unix", "--no-pager"]
        + [f"--property={p}" for p in PROPERTIES] + ["--"] + [f"{u}.service" for u in units],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=TIMEOUT, check=True,
    ).stdout.decode()
    result = {}
    for block in out.strip().split("\n\n"):
        props = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        unit = props.get("Id", "").removesuffix(".service")
        if unit not in units:
            continue
        since = props.get("StateChangeTimestamp", "").lstrip("@")
        restarts = props.get("NRestarts", "")
        result[unit] = {
            "load_state": props.get("LoadState"),
            "active_state": props.get("ActiveState"),
            "sub_state": props.get("SubState"),
            "result": props.get("Result"),
            "since": int(since) if since.isdigit() else None,
            "restarts": int(restarts) if restarts.isdigit() else None,
        }
    return result


def write(path, content):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(content, f)
    os.replace(tmp, path)


def main():
    systemctl, out_file, interval = sys.argv[1], sys.argv[2], int(sys.argv[3])
    units = sys.argv[4:]
    while True:
        try:
            write(out_file, {"data": unit_states(systemctl, units), "error": None})
        except Exception as e:  # noqa: BLE001 - reported to the collector
            write(out_file, {"data": None, "error": f"{type(e).__name__}: {e}"})
        time.sleep(interval)


if __name__ == "__main__":
    main()
