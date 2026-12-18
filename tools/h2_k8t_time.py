"""One-shot K8T-V3 clock check, with explicit opt-in for HEQ 0x030e time sync."""
import argparse
import datetime
import os
import subprocess
import time
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from teleop_web.k8t import K8T

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sync", action="store_true", help="将已同步的盒子时间发送给 K8T-V3")
    args = parser.parse_args()
    g = K8T(os.getenv("HEQ_K8T_IP", "192.168.144.64"))
    try:
        g.start()
        limit = time.monotonic() + 5
        while time.monotonic() < limit:
            s = g.snapshot()
            if s.get("ready") and s.get("version"):
                break
            time.sleep(.1)
        else:
            raise SystemExit("未确认 K8T-V3 状态，未授时")
        now = datetime.datetime.now().astimezone()
        print("K8T-V3", s["host"], s["version"], "盒子时间", now.isoformat())
        if not args.sync:
            return
        if subprocess.check_output(["timedatectl", "show", "-p", "NTPSynchronized", "--value"], text=True).strip() != "yes":
            raise SystemExit("盒子尚未同步 NTP，未授时")
        g.synchronize_clock(int(now.utcoffset().total_seconds() / 60))
        while True:
            s = g.snapshot()
            if not s.get("pending"):
                print(s.get("ack"))
                if s.get("ack") != "设备已应答":
                    raise SystemExit(1)
                break
            time.sleep(.05)
    finally:
        g.close()


if __name__ == "__main__":
    main()
