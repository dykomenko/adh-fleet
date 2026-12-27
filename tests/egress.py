"""Offline tests for source selection, rule ownership, rollback and recovery."""
import importlib.util
import json
import shlex
import subprocess
import tempfile
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "guard", Path(__file__).resolve().parents[1] / "node/adh-dns-guard.py")
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)
src, a, b = "8.8.8.1", "8.8.8.2", "8.8.8.3"
addresses = [src, "10.1.1.1", a, b]
working = {a, b}
rules = []
fail_udp = False
generation = "12"


def mock(*args):
    if args[0] == "ip":
        if "route" in args:
            return json.dumps([{"prefsrc": src, "dev": "ens3"}])
        return json.dumps([{"addr_info": [{"scope": "global", "local": x}
                                          for x in addresses]}])
    assert args[:len(g.IPT)] == g.IPT
    op, chain, *rule = args[len(g.IPT):]
    assert chain == "POSTROUTING"
    if op == "-S":
        return "-A POSTROUTING -j MASQUERADE\n" + "\n".join(
            "-A POSTROUTING " + shlex.join(r) for r in rules)
    if op == "-I":
        if fail_udp and "udp" in rule:
            raise subprocess.CalledProcessError(1, args)
        rules.insert(0, rule)
    else:
        assert op == "-D"
        rules.remove(rule)


g.run = mock
g.scope = lambda: ("docker/test", generation)
g.healthy = lambda server, source: source in working


def tick(failed=False):
    g.egress("1.1.1.1", failed)


with tempfile.TemporaryDirectory() as tmp:
    g.RECOVERY, g.OUTAGE = Path(tmp) / "ok", Path(tmp) / "fail"
    tick()
    tick()
    assert not rules
    tick()
    tick()
    assert len(rules) == 2 and all(r[-1] == a and "docker/test" in r for r in rules)
    generation = "13"
    tick()
    assert len(rules) == 2 and all(r[-5].endswith("-13") for r in rules)
    working.remove(a)
    fail_udp = True
    try:
        tick()
        raise AssertionError("expected UDP insertion failure")
    except subprocess.CalledProcessError:
        assert len(rules) == 2 and all(r[-1] == a for r in rules)
    fail_udp = False
    tick()
    assert len(rules) == 2 and all(r[-1] == b for r in rules)
    working.add(src)
    for _ in range(4):
        tick()
    assert len(rules) == 2
    tick()
    assert not rules
    working.clear()
    tick(True)
    assert not rules
    working.add(b)
    tick(True)
    assert len(rules) == 2
    addresses.remove(b)
    tick()
    assert not rules
print("egress OK")
