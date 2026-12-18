#!/usr/bin/env bash
# Prepare the H2 camera box before USB discovery, without restarting services.
set -euo pipefail

if [[ "$EUID" -ne 0 ]]; then
  echo "Run with sudo: sudo bash scripts/init_h2_box.sh" >&2
  exit 1
fi
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
groups="$(id -nG robot)"
if [[ " ${groups} " != *" video "* ]]; then
  usermod -aG video robot
  echo "Added robot to video. Reconnect existing SSH sessions before listing cameras."
fi
/usr/bin/python3 -I -B "${script_dir}/h2_wifi.py"
