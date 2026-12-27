#!/usr/bin/env bash
# Existing replicas only. No setup keys, NetBird or VPN restarts.
set -euo pipefail
umask 077
[[ $EUID == 0 && ! -d /opt/agh-sync ]] || { echo "Только для реплики, от root" >&2; exit 1; }
[[ $# == 0 || ( $# == 1 && $1 == --latest ) ]] || exit 2
cd /opt/adguardhome
exec 9>/run/adh-update.lock
flock -n 9 || exit 1
for cmd in python3 dig docker curl systemctl; do command -v "$cmd" >/dev/null; done
[[ $(docker compose ps -q adguardhome) == "$(docker inspect -f '{{.Id}}' adguardhome)" ]]
[[ $(docker inspect -f '{{.State.Running}} {{.HostConfig.NetworkMode}}' adguardhome) == 'true host' ]]
[[ -f conf/AdGuardHome.yaml && ! -L conf/AdGuardHome.yaml ]]
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
repo="${REPO:-https://raw.githubusercontent.com/dykomenko/adh-fleet/main}"
for ext in py service timer; do
  curl -fsSL --retry 2 "$repo/node/adh-dns-guard.$ext" -o "$tmp/adh-dns-guard.$ext"
done
cp "$tmp/adh-dns-guard.py" "$tmp/guard.py"
stamp=$(date -u +%Y%m%dT%H%M%SZ)
backup="/root/adh-backup-$stamp"
mkdir -m 700 "$backup"
echo "Резервная копия: $backup"
cp -a conf "$backup/"
old=$(docker inspect -f '{{.Image}}' adguardhome)
echo "$old" > "$backup/image"
if [[ ${1:-} == --latest ]]; then
  [[ $(docker compose config --images adguardhome) == adguard/adguardhome:latest ]]
  [[ $(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/opt/adguardhome/conf"}}{{.Source}}{{end}}{{end}}' adguardhome) == "$PWD/conf" ]]
  docker image tag "$old" "adh-local-backup:$stamp"
  docker compose pull -q adguardhome
fi
# Validate all files before writing. Only the known local AGH pair is supported.
cat > "$tmp/prepare.py" <<'PY'
import re, sys, shutil
from pathlib import Path
import guard as g
backup = Path(sys.argv[1])
bridge = g.run("docker","network","inspect","bridge","-f","{{(index .IPAM.Config 0).Gateway}}").strip()
host = g.HOST
if host.is_symlink() or not host.is_file():
    sys.exit("Ожидался обычный /etc/resolv.conf")
def servers(raw):
    return re.findall(r"^\s*nameserver\s+(\S+)",raw,re.M)
text = host.read_text()
ns = servers(text)
if not ns or len(ns)>2:
    sys.exit("Нестандартные DNS, остановка")
gw = next((x for x in ns if x in (bridge,"127.0.0.2")),None)
if not gw:
    sys.exit("Не найден локальный адрес AGH, настройки оставлены без изменений")
fb = next((x for x in ns if x!=gw),"1.1.1.1")
if fb == gw or fb in (bridge,'127.0.0.2') or not g.ip_address(fb).is_global:
    sys.exit("Недопустимый резервный DNS")
fb_ok = g.healthy(fb)
if not fb_ok and len(ns) != 2:
    sys.exit("Не добавляю недоступный резервный DNS")
if not fb_ok:
    print("Резервный DNS недоступен. Сохраняю пару и включаю проверку исходящего IP.", file=sys.stderr)
marker = g.MARK + gw + " " + fb
if g.MARK in text and not text.startswith(marker+"\n"):
    sys.exit("Другая конфигурация защиты")
bypass = fb_ok and (not g.healthy(gw) or ns[0]==fb)
order = [fb,gw] if bypass else [gw,fb]
paths = list(g.targets())
if len(paths)<2:
    sys.exit("Не найден запущенный remnawave/node в host-сети без явного DNS")
changes = []
for i,path in enumerate(paths):
    if path.is_symlink() or not path.is_file():
        sys.exit("Неожиданный тип файла DNS")
    raw = path.read_text()
    if servers(raw) not in ([gw],[gw,fb],[fb,gw]) or (not fb_ok and servers(raw)!=ns):
        sys.exit("В контейнере другие DNS, остановка")
    lines = raw.splitlines()
    ix = [n for n,s in enumerate(lines) if re.fullmatch(r"nameserver +\S+",s)]
    if len(ix)!=len(servers(raw)) or ix[-1]-ix[0]+1 != len(ix):
        sys.exit("Нестандартный формат DNS")
    lines[ix[0]:ix[-1]+1] = ["nameserver "+x for x in order]
    if path==host and not raw.startswith(marker+"\n"):
        lines.insert(0,marker)
    if not any(s.startswith("options ") for s in lines):
        lines.append("options timeout:1 attempts:1")
    elif any("rotate" in s.split() for s in lines if s.startswith("options ")):
        sys.exit("Включена ротация DNS, остановка")
    shutil.copy2(path,backup/("resolv."+str(i)))
    new = "\n".join(lines)+"\n"
    if new!=raw:
        changes.append((path,raw,new))
for path,raw,new in changes:
    with path.open("r+") as f:
        if f.read()!=raw:
            sys.exit("DNS изменился во время проверки")
        f.seek(0)
        f.write(new)
        f.truncate()
print(gw)
PY
gw=$(python3 "$tmp/prepare.py" "$backup")
install -m 755 "$tmp/adh-dns-guard.py" /usr/local/sbin/
install -m 644 "$tmp"/adh-dns-guard.{service,timer} /etc/systemd/system/
rm -f /run/adh-dns-guard
systemctl daemon-reload
systemctl enable --now adh-dns-guard.timer
systemctl is-active --quiet adh-dns-guard.timer
try_egress() {
  local fb
  fb=$(awk 'NR==1 && $2=="managed-by:" {print $5}' /etc/resolv.conf)
  [[ -z "$fb" ]] || python3 -I /usr/local/sbin/adh-dns-guard.py --try-egress "$fb" || true
}
if [[ ${1:-} == --latest ]]; then
  # Only AGH is recreated. Do not start dependencies or change the VPN stack.
  ok=0
  if docker compose up -d --no-deps --force-recreate --pull never adguardhome; then
    for attempt in {1..15}; do
      if [[ $attempt == 4 ]]; then try_egress; fi
      if (cd "$tmp" && python3 -c 'import guard,sys; sys.exit(not guard.healthy(sys.argv[1]))' "$gw"); then
        ok=1; break
      fi
      sleep 2
    done
  fi
  if [[ $ok != 1 ]]; then
    echo "DNS не восстановился. Возвращаю старый образ и конфигурацию." >&2
    docker compose stop adguardhome
    cp -a "$backup/conf/AdGuardHome.yaml" conf/AdGuardHome.yaml
    docker image tag "$old" adguard/adguardhome:latest
    docker compose up -d --no-deps --pull never --force-recreate adguardhome
    try_egress
    exit 1
  fi
fi
docker exec adguardhome /opt/adguardhome/AdGuardHome --version
grep '^nameserver' /etc/resolv.conf
echo "Таймер DNS включён"
