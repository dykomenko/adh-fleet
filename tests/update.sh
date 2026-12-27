#!/usr/bin/env bash
# Test the updater without a live Docker daemon or changes to the host.
set -euo pipefail
export T=$(mktemp -d)
trap 'rm -rf -- "$T"' EXIT
export PATH="$T/bin:$PATH"
mkdir -p "$T"/{bin,units,app/conf,backups}
sed -e 's/\$EUID == 0/1 == 1/' -e 's|/opt/adguardhome|'"$T"'/app|g;s|/root/adh-backup-|'"$T"'/backups/adh-|g;s|/run/adh-|'"$T"'/adh-|g;s|/usr/local/sbin/|'"$T"'/bin/|g;s|/etc/systemd/system/|'"$T"'/units/|g;s|/etc/resolv.conf|'"$T"'/resolv|g' node/update-replica.sh > "$T/update.sh"
mkdir "$T/node"
cp node/adh-dns-guard.{service,timer} "$T/node/"
sed "s|/etc/resolv.conf|$T/resolv|;s|/run/adh-|$T/adh-|g" node/adh-dns-guard.py > "$T/node/adh-dns-guard.py"
export REPO="file://$T"
echo 'initial' > "$T/app/conf/AdGuardHome.yaml"
printf 'nameserver 127.0.0.2\n' > "$T/resolv"
cp "$T/resolv" "$T/docker-resolv"
cat > "$T/bin/docker" <<'MOCK'
#!/bin/bash
echo "$*" >> "$T/log"
case "$*" in
 "compose ps"*) echo id;;
 "inspect -f "*"Mounts"*) echo "$T/app/conf";;
 "inspect -f "*"Running"*) echo 'true host';;
 "inspect -f "*) echo id;;
 "compose config"*) echo adguard/adguardhome:latest;;
 "network inspect"*) echo 172.17.0.1;;
 "ps -q") echo rw;;
 "inspect rw") echo '[{"HostConfig":{"NetworkMode":"host","Dns":[]},"Config":{"Image":"remnawave/node:latest"},"ResolvConfPath":"'"$T"'/docker-resolv"}]';;
 "compose up"*) if [[ "$FAIL" == 1 && ! -e "$T/once" ]]; then touch "$T/once"; echo broken > "$T/app/conf/AdGuardHome.yaml"; exit 1; fi;;
esac
MOCK
printf '#!/bin/sh\necho 1.1.1.1\n' > "$T/bin/dig"
printf '#!/bin/sh\nexit 0\n' > "$T/bin/systemctl"
printf '#!/bin/sh\nexit 0\n' > "$T/bin/iptables"
echo '{"dev":"eth0","prefsrc":"10.0.0.2"}' > "$T/route"
printf '#!/bin/sh\necho "[ $(cat "$T/route") ]"\n' > "$T/bin/ip"
chmod +x "$T/bin/"{ip,iptables}
cat > "$T/bin/curl" <<'MOCK'
#!/bin/bash
[[ "$4" == file://"$T"/node/* && "$5" == -o ]] || exit 1
cp "${4#file://}" "$6"
MOCK
chmod +x "$T/bin/"{docker,systemctl,dig,curl}
bash "$T/update.sh" --latest
grep -q 'nameserver 1.1.1.1' "$T/docker-resolv"
grep -q 'compose up -d --no-deps --force-recreate --pull never adguardhome' "$T/log"
rm -r "$T"/backups/adh-*
if FAIL=1 bash "$T/update.sh" --latest; then exit 1; fi
grep -q 'image tag id adguard/adguardhome:latest' "$T/log"
grep -qx initial "$T/app/conf/AdGuardHome.yaml"
echo 'updater OK'
