#!/bin/sh
# Installs delve-wake (D-69) on the waking device - a Raspberry Pi wired to the same LAN as
# the Delve machine, with Tailscale up in the same tailnet: the program, its settings (a
# new token the first time), the unit, and `tailscale serve` in front of it.
#
# Run as root from a copy of the repository's wake/ directory:
#   sudo sh wake/install.sh [--probe <the machine's LAN address>:22] <the machine's MAC> [<the LAN's broadcast address>]
# The broadcast address defaults to the brd of this device's LAN address. Run again after
# changing the program (no arguments needed): the settings and the token are kept.
# --probe sets DELVE_WAKE_PROBE in the settings (D-70), on the first install or later.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
probe=
if [ "${1:-}" = "--probe" ]; then
  probe=${2:-}
  [ -n "$probe" ] || { echo "install.sh: --probe needs host:port" >&2; exit 1; }
  shift 2
fi
mac=${1:-}
bcast=${2:-}
env=/etc/delve-wake/wake.env
prog=/usr/local/lib/delve-wake/delve-wake

die() { echo "install.sh: $*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root (sudo sh $0 …)"
command -v python3 >/dev/null || die "python3 is missing"
command -v curl >/dev/null || die "curl is missing (apt install curl)"
command -v tailscale >/dev/null || die "tailscale is missing (curl -fsSL https://tailscale.com/install.sh | sh)"
tailscale status --self --peers=false >/dev/null 2>&1 || die "tailscale is not up (sudo tailscale up)"

install -D -m 0755 "$here/delve-wake" "$prog"
install -m 0644 "$here/delve-wake.service" /etc/systemd/system/delve-wake.service

if [ ! -e "$env" ]; then
  [ -n "$mac" ] || die "first install: give the machine's MAC (sudo sh $0 aa:bb:cc:dd:ee:ff)"
  if [ -z "$bcast" ]; then
    # the brd of the first global IPv4 address that is not Tailscale's
    bcast=$(ip -4 -o addr show scope global | awk '$2 !~ /^tailscale/ {
      for (i = 1; i < NF; i++) if ($i == "brd") { print $(i + 1); exit } }')
  fi
  [ -n "$bcast" ] || die "no LAN broadcast address found; give it as the second argument"
  install -d -m 0700 /etc/delve-wake
  token=$(python3 -I -c 'import secrets; print(secrets.token_urlsafe(32))')
  (
    umask 077
    printf 'DELVE_WAKE_TOKEN=%s\nDELVE_WAKE_MAC=%s\nDELVE_WAKE_BROADCAST=%s,255.255.255.255\nDELVE_WAKE_NAME="the computer"\n' \
      "$token" "$mac" "$bcast" > "$env"
  )
  echo "wrote $env (a new token; broadcast $bcast)"
else
  [ -z "$mac" ] || echo "kept $env - the MAC given is not used (edit the file to change it)"
  [ -n "$mac" ] || echo "kept $env"
fi
if [ -n "$probe" ]; then
  case $probe in
    *[!0-9.:]*) die "--probe takes an IPv4 address and a port (192.168.1.10:22)" ;;
  esac
  if grep -q '^DELVE_WAKE_PROBE=' "$env"; then
    sed -i "s/^DELVE_WAKE_PROBE=.*/DELVE_WAKE_PROBE=$probe/" "$env"
  else
    printf 'DELVE_WAKE_PROBE=%s\n' "$probe" >> "$env"
  fi
  echo "set DELVE_WAKE_PROBE=$probe in $env"
fi
chmod 0600 "$env"

# the settings, checked the way the unit reads them (the token is not printed)
(set -a; . "$env"; set +a; python3 -I "$prog" --check) || die "the settings in $env are not valid"

systemctl daemon-reload
systemctl enable --quiet delve-wake.service
systemctl restart delve-wake.service
sleep 1
if ! curl -sf -m 2 http://127.0.0.1:8790/health >/dev/null; then
  journalctl -u delve-wake -n 20 --no-pager
  die "delve-wake does not answer on 127.0.0.1:8790"
fi
echo "delve-wake answers on 127.0.0.1:8790"
if grep -q '^DELVE_WAKE_PROBE=.' "$env"; then
  (set -a; . "$env"; set +a; python3 -I "$prog" --probe) || true
fi

tailscale serve --bg --https=443 http://127.0.0.1:8790 >/dev/null
name=$(tailscale status --json | python3 -I -c 'import json, sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')
curl -sf -m 5 "https://$name/health" >/dev/null && echo "and on https://$name (tailnet)" \
  || echo "https://$name does not answer yet (the first certificate can take a minute)"
echo
echo "For the machine's /etc/delve/env (backend API 33):"
echo "  DELVE_WAKE_URL=https://$name"
echo "  DELVE_WAKE_TOKEN=<the value in $env>"
