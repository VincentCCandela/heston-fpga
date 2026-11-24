#!/usr/bin/env python3
"""Flashes the module's firmware through the C5G with nobody at its switches: the FPGA is configured as the way to the
module (esp01s/quartus esp_flash_c5g: what SW1 up does), flash.py --firmware-only writes the firmware (its settings stay),
the module is restarted (esp_restart_c5g), and the FPGA gets the build it is to have.

    python3 esp01s/scripts/flash_remote.py [--then lsv/quartus/output_files/lsv_soc_c5g.sof] [--module http://<address>]
"""
import argparse
import os
import shutil
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PGM = shutil.which("quartus_pgm") or os.path.expanduser("~/intelFPGA_lite/24.1std/quartus/bin/quartus_pgm")


def program(sof):
    r = subprocess.run([PGM, "-c", "1", "-m", "jtag", "-o", f"p;{os.path.basename(sof)}"], cwd=os.path.dirname(os.path.join(ROOT, sof)),
                       capture_output=True, text=True)
    if "Configuration succeeded" not in r.stdout:
        sys.exit(f"could not configure the FPGA with {sof}:\n{r.stdout[-800:]}")


def status(url):
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/", timeout=3) as f:
            return f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--then", default="lsv/quartus/output_files/lsv_soc_c5g.sof", help="the FPGA's build afterwards")
    ap.add_argument("--module", help="the module's status page, to see it come back")
    a = ap.parse_args()
    if subprocess.run(["fuser", "/dev/ttyUSB0"], capture_output=True).returncode == 0:
        sys.exit("/dev/ttyUSB0 is in use")
    out = "esp01s/quartus/output_files/"
    program(out + "esp_flash_c5g.sof")
    time.sleep(1)
    r = subprocess.run([sys.executable, os.path.join(ROOT, "esp01s", "scripts", "flash.py"), "--firmware-only", "--port", "/dev/ttyUSB0"])
    program(out + "esp_restart_c5g.sof")                         # the module restarted whatever happened
    if a.module and r.returncode == 0:
        for _ in range(40):
            time.sleep(1)
            s = status(a.module)
            if s:
                print(s[0] + "\n" + s[1])
                break
        else:
            print("the module's status page has not come back")
    time.sleep(1)
    program(a.then)
    sys.exit(r.returncode)


if __name__ == "__main__":
    main()
