#!/bin/bash
# Node 3 receiver: signed + age-encrypted subscription archive from trust.
set -euo pipefail
. /etc/sub-pull.conf
exec 9>/var/lock/sub-pull.lock; flock -n 9 || exit 0
CFG=/usr/local/etc/xray/config.json
DRY=${DRY:-0}
P=$(printf %s "$AGE_PUB" | sha256sum | cut -c1-32)
W=$(mktemp -d /var/tmp/pull.XXXXXX); trap 'rm -rf "$W"' EXIT
curl -sf --connect-timeout 10 -m 20 -o "$W/a.sig" "$BASE/$P/sub.tar.age.sig"
S=/var/lib/sub-pull.sig
if [ "${FORCE:-0}" != 1 ] && cmp -s "$W/a.sig" "$S"; then exit 0; fi
curl -sf --connect-timeout 10 -m 60 -o "$W/a.age" "$BASE/$P/sub.tar.age"
ssh-keygen -Y verify -f /etc/sub-pull.allowed -I pull -n pull -s "$W/a.sig" < "$W/a.age" >/dev/null
age -d -i /root/pull.key "$W/a.age" | tar -xzf - --no-same-owner -C "$W"
[ -d "$W/s" ] && [ -d "$W/json" ]
new=$(ls "$W/s" | wc -l); old=$(ls /var/www/sub/s | wc -l)
[ "$new" -ge 10 ] && [ $((new*2)) -ge "$old" ]
if [ "$DRY" != 1 ]; then
  rsync -rlt --delete --chmod=D755,F644 --chown=sub:sub "$W/s/" /var/www/sub/s/
  rsync -rlt --delete --chmod=D755,F644 --chown=sub:sub "$W/json/" /var/www/sub/json/
fi
echo "pull ok: s=$new json=$(ls "$W/json" | wc -l) dry=$DRY"
if [ -f "$W/clients.json" ]; then
  jq -e 'type=="array" and length>=10 and all(.[]; (.id|type=="string" and test("^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")) and (.email|type=="string"))' "$W/clients.json" >/dev/null
  oldids=$(jq -c --argjson p "$XRAY_PORT" '[.inbounds[]|select(.port==$p)|.settings.clients[].id]|sort' "$CFG")
  newids=$(jq -c '[.[].id]|sort' "$W/clients.json")
  oldn=$(jq length <<<"$oldids"); newn=$(jq length <<<"$newids")
  [ $((newn*2)) -ge "$oldn" ]
  if [ "$oldids" = "$newids" ]; then
    echo "clients: unchanged ($newn)"
  else
    echo "clients: $oldn -> $newn (в новом, но не в конфиге: $(jq -n --argjson a "$oldids" --argjson b "$newids" '($b-$a)|length'); в конфиге, но не в новом: $(jq -n --argjson a "$oldids" --argjson b "$newids" '($a-$b)|length'))"
    if [ "$DRY" != 1 ]; then
      cp -a "$CFG" "$CFG.bak-sync"
      T=$(mktemp --suffix=.json /var/tmp/xcfg.XXXXXX)
      jq --argjson p "$XRAY_PORT" --slurpfile n "$W/clients.json" '.inbounds |= map(if .port==$p then .settings.clients=($n[0]|map({id,email})) else . end)' "$CFG" > "$T"
      out=$(/usr/local/bin/xray run -test -config "$T" 2>&1) || { echo "$out" | tail -5 >&2; exit 1; }
      install -o root -g xray -m 640 "$T" "$CFG"; rm -f "$T"
      systemctl restart xray; sleep 2
      if ! systemctl is-active --quiet xray; then
        install -o root -g xray -m 640 "$CFG.bak-sync" "$CFG"; systemctl restart xray
        echo "clients: xray не поднялся, откат" >&2; exit 1
      fi
      echo "clients: применено"
    fi
  fi
fi
[ "$DRY" = 1 ] || cp -f "$W/a.sig" "$S"
