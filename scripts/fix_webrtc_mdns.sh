#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "Usage: sudo bash scripts/fix_webrtc_mdns.sh <browser-facing-interface>"
  echo "Example: sudo bash scripts/fix_webrtc_mdns.sh wlp88s0"
  echo "List interfaces: nmcli -f NAME,UUID,TYPE,DEVICE connection show --active"
  echo "Adds only 224.0.0.251/32 to the active NetworkManager profile and live routes."
}

if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
  usage
  exit 0
fi
if [[ $# -ne 1 || -z "$1" || "$1" == -* ]]; then
  usage >&2
  exit 2
fi
if [[ $EUID -ne 0 ]]; then
  echo "ERROR: run with sudo; no changes made." >&2
  exit 1
fi
for dependency in ip nmcli python3; do
  command -v "$dependency" >/dev/null || { echo "ERROR: missing $dependency" >&2; exit 1; }
done

iface="$1"
ip -j -4 address show dev "$iface" | python3 -c '
import json, sys
interfaces = json.load(sys.stdin)
if not interfaces:
    sys.exit("ERROR: interface not found")
interface = interfaces[0]
if not {"UP", "MULTICAST"}.issubset(interface.get("flags", [])):
    sys.exit("ERROR: interface must be UP and support multicast")
if not any(a.get("family") == "inet" and a.get("scope") == "global"
           for a in interface.get("addr_info", [])):
    sys.exit("ERROR: interface has no usable IPv4 address")
'
profile_uuid="$(nmcli -g GENERAL.CON-UUID device show "$iface")"
if [[ ! "$profile_uuid" =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]]; then
  echo "ERROR: no active NetworkManager profile on $iface; no changes made." >&2
  exit 1
fi

echo "Interface: $iface; active profile: $profile_uuid"
nmcli -f connection.id,ipv4.addresses,ipv4.gateway,ipv4.routes connection show uuid "$profile_uuid"
# Append rather than replace the profile's other static routes.
nmcli connection modify uuid "$profile_uuid" +ipv4.routes "224.0.0.251/32"
if ! ip route replace 224.0.0.251/32 dev "$iface"; then
  echo "ERROR: profile saved but live route failed. Re-run after checking the interface." >&2
  exit 1
fi
ip -j -4 route get 224.0.0.251 | python3 -c '
import json, sys
routes = json.load(sys.stdin)
if not routes or routes[0].get("dev") != sys.argv[1]:
    sys.exit("ERROR: routing policy selects a different interface; inspect ip rule / ip route")
print("mDNS route verified on " + sys.argv[1])
' "$iface"
echo "Saved for this connection profile. No IP/gateway changes or service restarts."
echo "Refresh the camera page and click Start. Run again for each new network profile."
