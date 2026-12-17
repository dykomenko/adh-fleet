#!/usr/bin/env bash
set -euo pipefail
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export PATH="$tmp:$PATH"
for name in sync-now gen-sync; do
  sed "s|^DIR=/opt/agh-sync$|DIR=$tmp|" "origin/$name.sh" > "$tmp/$name.sh"
done
printf 'test' > "$tmp/admin.pass"
cat > "$tmp/netbird" <<'NB'
#!/bin/bash
echo '{"peers":{"details":[{"ip":"100.64.1.2/24"}]}}'
NB
cat > "$tmp/docker" <<'DOCKER'
#!/bin/bash
echo "$*" >> "$(dirname "$0")/calls"
DOCKER
chmod +x "$tmp"/*.sh "$tmp/netbird" "$tmp/docker"
if "$tmp/sync-now.sh" HK01; then exit 1; fi
test ! -f "$tmp/calls"
"$tmp/gen-sync.sh"
grep -A1 '^  dns:$' "$tmp/sync.yaml" | grep -q '^    serverConfig: false$'
grep -q '100.64.1.2:3000' "$tmp/sync.yaml"
"$tmp/gen-sync.sh"
test "$(wc -l < "$tmp/calls")" = 1
"$tmp/sync-now.sh"
test "$(wc -l < "$tmp/calls")" = 2
echo 'sync OK'
