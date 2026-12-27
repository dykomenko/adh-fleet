"""Run on Linux with python3 tests/guard.py. No network or daemon needed."""
import importlib.util
import tempfile
from pathlib import Path
import json

spec = importlib.util.spec_from_file_location(
    "guard", Path(__file__).resolve().parents[1] / "node/adh-dns-guard.py")
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)
gw, backup = "172.17.0.1", "1.1.1.1"
answers = {gw: ";; timeout", backup: "1.1.1.1"}
containers = []


def mock(*args):
    if args[0] == "dig":
        return answers[args[-3][1:]]
    if args[:2] == ("docker", "ps"):
        return "aa bb cc"
    assert args[:2] == ("docker", "inspect")
    return json.dumps(containers)


g.run = mock
g.egress = lambda *args: None  # tested separately in egress.py
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    g.HOST, g.STATE = root / "host", root / "state"
    pair = f"nameserver {gw}\nnameserver {backup}\noptions timeout:1 attempts:1\n"
    g.HOST.write_text(g.MARK + gw + " " + backup + "\n" + pair)
    for name in ("rw-core", "caddy", "custom", "bridge"):
        (root / name).write_text(pair)
        containers.append({
            "ResolvConfPath": str(root / name),
            "Config": {"Image": "caddy" if name == "caddy" else "remnawave/node:latest"},
            "HostConfig": {"NetworkMode": "bridge" if name == "bridge" else "host",
                           "Dns": [backup] if name == "custom" else []}})
    rw = root / "rw-core"
    inode = rw.stat().st_ino
    g.check()
    g.check()
    assert rw.read_text() == pair
    answers[backup] = "0.0.0.0"
    g.check()
    assert rw.read_text() == pair
    answers[backup] = "1.1.1.1"
    g.check()
    for path in (rw, g.HOST):
        assert g.PAIR.search(path.read_bytes())[1] == backup.encode()
    for name in ("custom", "caddy", "bridge"):
        assert (root / name).read_text() == pair
    answers[gw] = "93.184.216.34"
    for _ in range(4):
        g.check()
    assert rw.read_text().startswith("nameserver " + backup)
    g.check()
    assert rw.read_text() == pair and g.HOST.read_text().endswith(pair)
    assert inode == rw.stat().st_ino
    g.HOST.write_text("nameserver 9.9.9.9\n")
    answers[gw] = ""
    for _ in range(4):
        g.check()
    assert rw.read_text() == pair
print("guard OK")
