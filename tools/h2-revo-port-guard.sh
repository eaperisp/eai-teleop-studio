#!/bin/sh
# Run the original peripheral process unless this H2's Revo adapter owns its configured port.
set -eu
case "$1" in
    /nav/jluwb_node)
        port=$(rosparam get /uwb_node/port 2>/dev/null || echo /dev/ttyUSB0)
        ;;
    roslaunch)
        cfg=/root/ros_ws/src/ultrasound/config/config.yaml
        port=$(awk '$1=="port:" {gsub(/"/,"",$2); print $2; exit}' "$cfg" 2>/dev/null || true)
        port=${port:-/dev/ttyUSB0}
        ;;
    *) echo "H2 port guard: unsupported command" >&2; exit 2;;
esac
if [ "$port" = /dev/ttyUSB0 ]; then
    usb=/sys/class/tty/ttyUSB0/device/../..
    if [ "$(cat "$usb/idVendor" 2>/dev/null)" = 0403 ] &&
       [ "$(cat "$usb/idProduct" 2>/dev/null)" = 6010 ] &&
       [ "$(cat "$usb/product" 2>/dev/null)" = "Dual RS232-HS" ]; then
        echo "H2: skipping $* because $port belongs to the Revo pair" >&2
        exit 0
    fi
fi
if [ "${H2_REVO_CHECK_ONLY:-0}" = 1 ]; then echo "would launch $*"; exit 0; fi
exec "$@"
