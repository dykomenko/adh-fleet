#!/usr/bin/env python3
"""Prefer the healthy resolver in installer-managed files. No service restarts."""
from ipaddress import ip_address
from pathlib import Path
import json
import os
import re
import subprocess
import shlex
import sys
import fcntl
import time
from concurrent.futures import ThreadPoolExecutor

HOST = Path("/etc/resolv.conf")
STATE = Path("/run/adh-dns-guard")
MARK = "# managed-by: adh-dns-guard "
PAIR = re.compile(rb"^nameserver ([^\s]+)\nnameserver ([^\s]+)\n", re.M)


def run(*args):
    return subprocess.check_output(args, timeout=5, text=True)


def healthy(server, source=None):
    for domain in ("example.com.", "iana.org."):
        try:
            answer = run("dig", *(["-b", source] if source else []),
                         "+short", "+tries=1", "+time=1",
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


TAG = "adh-dns-guard-v1"
IPT = ("iptables", "-w", "2", "-t", "nat")
RECOVERY = Path("/run/adh-egress-ok")
OUTAGE = Path("/run/adh-egress-fail")


def owned():
    rows = run(*IPT, "-S", "POSTROUTING").splitlines()
    rules = []
    for row in rows:
        if TAG not in row:
            continue
        args = shlex.split(row)
        if (args[:2] == ["-A", "POSTROUTING"] and args[-6] == "--comment"
                and re.fullmatch(TAG + r"(-[0-9]+)?", args[-5])
                and args[-4:-1] == ["-j", "SNAT", "--to-source"]):
            rules.append(args[2:])
    return rules


def reconcile(old, wanted):
    # Insert first, then retire only our own exact rules. Never flush a chain.
    added = []
    try:
        for rule in wanted:
            if rule not in old:
                run(*IPT, "-I", "POSTROUTING", *rule)
                added.append(rule)
    except (OSError, subprocess.SubprocessError):
        for rule in added:
            run(*IPT, "-D", "POSTROUTING", *rule)
        raise
    for rule in old:
        if rule not in wanted:
            run(*IPT, "-D", "POSTROUTING", *rule)
    if added or (old and not wanted):
        print("AGH outbound IPv4:", wanted[0][-1] if wanted else "default",
              file=sys.stderr, flush=True)


def scope():
    info = json.loads(run("docker", "inspect", "adguardhome"))[0]
    if info["HostConfig"]["NetworkMode"] != "host" or not info["State"]["Running"]:
        raise ValueError("expected running host-network AGH")
    pid = int(info["State"]["Pid"])
    cg = Path(f"/proc/{pid}/cgroup").read_text().strip()
    cid = info["Id"]
    if not re.fullmatch("[a-f0-9]{64}", cid) or cg not in (
            f"0::/system.slice/docker-{cid}.scope", f"0::/docker/{cid}"):
        raise ValueError("no dedicated Docker cgroup v2")
    path = cg[4:]
    # Docker can recreate the cgroup under the same name after a restart.
    return path, str((Path("/sys/fs/cgroup") / path).stat().st_ino)


def egress(backup, failed):
    if ip_address(backup).version != 4:
        return
    old = owned()
    route = json.loads(run("ip", "-j", "-4", "route", "get", backup))[0]
    dev, src = route["dev"], route["prefsrc"]
    if not ip_address(src).is_global:
        reconcile(old, [])
        return
    addresses = json.loads(run("ip", "-j", "-4", "addr", "show", "dev", dev))[0]
    candidates = [a["local"] for a in addresses["addr_info"]
                  if a["scope"] == "global" and a["local"] != src
                  and ip_address(a["local"]).is_global]
    if not candidates:
        reconcile(old, [])
        OUTAGE.unlink(missing_ok=True)
        RECOVERY.unlink(missing_ok=True)
        return
    if healthy(backup, src):
        OUTAGE.unlink(missing_ok=True)
        if old:
            n = int(RECOVERY.read_text()) + 1 if RECOVERY.exists() else 1
            if n >= 5:
                reconcile(old, [])
                RECOVERY.unlink(missing_ok=True)
            else:
                RECOVERY.write_text(str(n))
        return
    RECOVERY.unlink(missing_ok=True)
    # AGH's optimistic cache can hide an outage for hours.
    if not old and not failed:
        n = int(OUTAGE.read_text()) + 1 if OUTAGE.exists() else 1
        OUTAGE.write_text(str(n))
        if n < 3:
            return
    cg, generation = scope()
    retained = old and old[0][-1] in candidates and healthy(backup, old[0][-1])
    if retained:
        candidates = [old[0][-1]]
    elif len(candidates) > 12:
        # Rotate batches on large hosts to bound the duration of a timer tick.
        pos = (int(time.monotonic() // 30) * 12) % len(candidates)
        candidates = candidates[pos:] + candidates[:pos]
    deadline = time.monotonic() + 8
    for pos in range(0, len(candidates), 4):
        group = candidates[pos:pos+4]
        if retained:
            ok = [True]
        else:
            with ThreadPoolExecutor(max_workers=4) as pool:
                ok = list(pool.map(lambda x: healthy(backup, x), group))
        if any(ok):
            target = group[ok.index(True)]
            reconcile(old, [
                ["-s", src + "/32", "-o", dev, "-p", proto, "-m", "multiport",
                 "--dports", "53,443,853", "-m", "cgroup", "--path", cg,
                 "-m", "comment", "--comment", TAG + "-" + generation,
                 "-j", "SNAT", "--to-source", target]
                for proto in ("tcp", "udp")])
            return
        if time.monotonic() > deadline:
            break
    if old and old[0][-1] not in candidates:
        reconcile(old, [])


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
    try:
        egress(backup, count == -3)
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as exc:
        print("AGH source check skipped:", exc, file=sys.stderr)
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
    with open("/run/adh-egress.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if sys.argv[1:] == ["--clear-egress"]:
            reconcile(owned(), [])
        elif len(sys.argv) == 3 and sys.argv[1] == "--try-egress":
            egress(str(ip_address(sys.argv[2])), True)
        elif len(sys.argv) == 1:
            check()
        else:
            sys.exit(2)
