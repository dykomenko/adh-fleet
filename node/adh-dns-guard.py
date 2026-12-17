#!/usr/bin/env python3
"""Prefer the healthy resolver in installer-managed files. No service restarts."""
from ipaddress import ip_address
from pathlib import Path
import json
import os
import re
import subprocess

HOST = Path("/etc/resolv.conf")
STATE = Path("/run/adh-dns-guard")
MARK = "# managed-by: adh-dns-guard "
PAIR = re.compile(rb"^nameserver ([^\s]+)\nnameserver ([^\s]+)\n", re.M)


def run(*args):
    return subprocess.check_output(args, timeout=5, text=True)


def healthy(server):
    for domain in ("example.com.", "iana.org."):
        try:
            answer = run("dig", "+short", "+tries=1", "+time=1",
                         "+notcp", "+ignore", "@" + server, domain, "A")
        except subprocess.SubprocessError:
            continue
        for line in answer.splitlines():
            try:
                addr = ip_address(line)
            except ValueError:
                continue
            if addr.version == 4 and addr.is_global:
                return True
    return False


def targets():
    yield HOST
    ids = run("docker", "ps", "-q").split()
    if not ids:
        return
    for c in json.loads(run("docker", "inspect", *ids)):
        cfg = c["HostConfig"]
        if cfg["NetworkMode"] != "host" or cfg.get("Dns"):
            continue
        if not re.search(r"(^|/)remnawave/node([:@]|$)", c["Config"]["Image"]):
            continue
        yield Path(c["ResolvConfPath"])


def reorder(path, gw, backup, bypass):
    # Only swap the exact pair. Same size, one write, keep Docker's inode.
    with os.fdopen(os.open(path, os.O_RDWR | os.O_NOFOLLOW), "r+b") as f:
        raw = f.read()
        pair = PAIR.search(raw)
        if not pair or len(re.findall(rb"^\s*nameserver\s", raw, re.M)) != 2:
            return False
        wanted = (backup, gw) if bypass else (gw, backup)
        if pair.groups() == tuple(x.encode() for x in wanted):
            return True
        if pair.groups() != tuple(x.encode() for x in reversed(wanted)):
            return False
        data = ("nameserver %s\nnameserver %s\n" % wanted).encode()
        f.seek(pair.start())
        if f.write(data) != len(data):
            raise OSError("short resolver write")
        print(path.name, "preferred DNS", wanted[0], flush=True)
        return True


def check():
    if HOST.is_symlink():
        return
    line = HOST.read_text().split("\n", 1)[0]
    if not line.startswith(MARK):
        return
    gw, backup = [str(ip_address(x)) for x in line[len(MARK):].split()]
    count = int(STATE.read_text()) if STATE.exists() else 0
    previous = count
    if healthy(gw):
        count = min(max(count, 0) + 1, 5)
    else:
        count = max(min(count, 0) - 1, -3)
    if previous == count:
        return
    if count not in (-3, 5):
        STATE.write_text(str(count))
        return
    bypass = count < 0
    if bypass and not healthy(backup):
        print("Both DNS probes failed, keeping current order")
        return
    # Commit the transition only after Docker succeeded, retry on failure.
    for path in targets():
        if not reorder(path, gw, backup, bypass) and path == HOST:
            print("Host DNS changed externally, skipping")
            return
    STATE.write_text(str(count))


if __name__ == "__main__":
    check()
