"""Persist Wi-Fi power saving off on H2 boxes without reconnecting the network."""

import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

# Ubuntu ships default-wifi-powersave-on.conf. Our override must sort after it.
CONF = Path("/etc/NetworkManager/conf.d/zz-wifi-powersave-off.conf")
DEFAULT = "[connection]\nwifi.powersave=2\n"


def run(*args):
    return subprocess.check_output(args, text=True, env=dict(os.environ, LC_ALL="C")).strip()


def set_default(check):
    if CONF.is_symlink():
        raise RuntimeError(f"refusing to follow symlink {CONF}")
    if CONF.exists():
        if CONF.read_text() != DEFAULT:
            raise RuntimeError(f"conflicting configuration in {CONF}")
    elif check:
        raise RuntimeError(f"missing {CONF}")
    else:
        with CONF.open("x") as stream:
            stream.write(DEFAULT)
    if not re.search(r"(?m)^wifi\.powersave=2$", run("NetworkManager", "--print-config")):
        raise RuntimeError("NetworkManager has a conflicting wifi.powersave default")
    if not check:
        run("nmcli", "general", "reload", "conf")


def disable_on(device, uuid, check):
    query = ("nmcli", "-g", "802-11-wireless.powersave", "connection", "show", "uuid", uuid)

    def saved():
        return run(*query).split(" ", 1)[0] in ("disable", "2")

    if not saved() and not check:
        run("nmcli", "connection", "modify", "uuid", uuid, "802-11-wireless.powersave", "2")
    if not saved():
        raise RuntimeError(f"{device}: profile power saving is not disabled")

    if shutil.which("iw"):
        if not check:
            run("iw", "dev", device, "set", "power_save", "off")
        off = "Power save: off" in run("iw", "dev", device, "get", "power_save")
    else:
        if not check:
            run("iwconfig", device, "power", "off")
        off = "Power Management:off" in run("iwconfig", device)
    if not off:
        raise RuntimeError(f"{device}: could not confirm power saving is off")
    print(f"{device}: profile wifi.powersave=2, live power saving off")


def configure(check=False):
    if not shutil.which("nmcli") or subprocess.call(
            ["systemctl", "is-active", "--quiet", "NetworkManager"]) != 0:
        print("Skipping Wi-Fi setup: NetworkManager unavailable")
        return
    rows = run("nmcli", "-t", "-e", "no", "-f", "DEVICE,TYPE", "device", "status")
    devices = [line.rsplit(":", 1)[0] for line in rows.splitlines() if line.endswith(":wifi")]
    if not devices:
        print("Skipping Wi-Fi setup: no Wi-Fi device")
        return
    set_default(check)
    print("NetworkManager default wifi.powersave=2")
    for device in devices:
        uuid = run("nmcli", "-g", "GENERAL.CON-UUID", "device", "show", device)
        if not uuid or uuid == "--":
            print(f"{device}: no active profile, default applies on connection")
            continue
        disable_on(device, uuid, check)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="only check, do not modify settings")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("run with sudo")
    try:
        configure(args.check)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(f"H2 Wi-Fi setup failed: {error}")
