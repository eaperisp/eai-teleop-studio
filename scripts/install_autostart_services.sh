#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
SERVICES=(
  "can0.service"
  "xr-teleop-web.service"
  "hand-web.service"
  "teleimager-camera-capture.service"
  "h2-scene-relay.service"
  "robot-sync-tool.service"
  "h2-switch-flip-api.service"
)
LOGROTATE_SRC="${PROJECT_ROOT}/config/eai-teleop-studio.logrotate"
LOGROTATE_DST="/etc/logrotate.d/eai-teleop-studio"

if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
  cat <<EOF
Usage: bash scripts/install_autostart_services.sh [service ...]

Install and enable project systemd services. If no service is provided, all
services are installed:
  ${SERVICES[*]}

H2 video services run a WebRTC self-test before installation. Camera capture
also adds robot to the video group and disables NetworkManager Wi-Fi power saving.

Project root is detected as:
  ${PROJECT_ROOT}
EOF
  exit 0
fi

if [[ "$(id -u)" -ne 0 ]]; then
  echo "ERROR: run this script with sudo." >&2
  exit 1
fi

if [[ "$#" -gt 0 ]]; then
  SERVICES=("$@")
fi

check_video=false
init_box=false
for service in "${SERVICES[@]}"; do
  if [[ ! -f "${PROJECT_ROOT}/systemd/${service}" ]]; then
    echo "ERROR: service file not found: ${service}" >&2
    exit 1
  fi
  case "$service" in
    teleimager-camera-capture.service) check_video=true; init_box=true ;;
    h2-scene-relay.service) check_video=true ;;
  esac
done

# Fail before touching any running units. Use the same user and interpreter
# as the H2 systemd templates, without inheriting the caller's Python packages.
if [[ "$check_video" == true ]]; then
  runuser -u robot -- /home/robot/miniconda3/envs/teleimager/bin/python -I -B \
    "${SCRIPT_DIR}/check_h2_webrtc.py"
fi
if [[ "$init_box" == true ]]; then
  bash "${SCRIPT_DIR}/init_h2_box.sh"
fi

install -d -o robot -g robot -m 775 \
  "${PROJECT_ROOT}/logs/app" \
  "${PROJECT_ROOT}/logs/system" \
  "${PROJECT_ROOT}/logs/tasks" \
  "${PROJECT_ROOT}/config"

for service in "${SERVICES[@]}"; do
  src="${PROJECT_ROOT}/systemd/${service}"
  dst="/etc/systemd/system/${service}"
  sed "s#@PROJECT_ROOT@#${PROJECT_ROOT}#g" "${src}" > "${dst}"
  chmod 0644 "${dst}"
  echo "Installed ${dst}"
done

if [[ -f "${LOGROTATE_SRC}" ]]; then
  sed "s#@PROJECT_ROOT@#${PROJECT_ROOT}#g" "${LOGROTATE_SRC}" > "${LOGROTATE_DST}"
  chmod 0644 "${LOGROTATE_DST}"
  echo "Installed ${LOGROTATE_DST}"
else
  echo "WARN: logrotate template not found: ${LOGROTATE_SRC}" >&2
fi

systemctl daemon-reload
for service in "${SERVICES[@]}"; do
  systemctl enable "${service}"
  systemctl restart "${service}"
  systemctl --no-pager --lines=0 status "${service}" || true
done

echo "Done. View logs with:"
for service in "${SERVICES[@]}"; do
  echo "  ${service}:"
  echo "    journalctl -u ${service} -f"
  echo "    tail -f ${PROJECT_ROOT}/logs/app/${service}.log"
done
echo "Log rotation:"
echo "  logrotate -d ${LOGROTATE_DST}"
