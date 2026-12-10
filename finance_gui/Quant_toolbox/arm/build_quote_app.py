"""
Builds the ARM program without the Vitis window.

Run from a terminal (after `source /home/kit/2026.1/Vitis/settings64.sh`):
    vitis -s build_quote_app.py /path/to/quote.xsa /path/to/main.c

Creates  vitis_ws/  next to this script containing:
    quote_platform/   board support (drivers, xparameters.h) made from the XSA
    quote_app/        the program; the result is quote_app/build/quote_app.elf
and  quote_hw/  next to it: the XSA unpacked (bitstream + ps7_init.tcl, for run_board.sh)
"""

import os
import shutil
import sys
import zipfile

import vitis

xsa = os.path.abspath(sys.argv[1])
main_c = os.path.abspath(sys.argv[2])
ws = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vitis_ws")
DOMAIN = "standalone_ps7_cortexa9_0"

hw_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "quote_hw")

# Start clean so re-running after a hardware change just works. Vitis wants
# the workspace folder to be new (or one it made itself), so delete it whole.
shutil.rmtree(ws, ignore_errors=True)
shutil.rmtree(hw_dir, ignore_errors=True)

# The XSA is a zip: unpack it (outside the workspace) for the bitstream and
# the ARM setup script that run_board.sh uses
with zipfile.ZipFile(xsa) as z:
    z.extractall(hw_dir)

client = vitis.create_client()
client.set_workspace(path=ws)

# ---- 1. platform: drivers + startup code for this hardware, bare-metal on ARM core 0
def show_logs():
    """Vitis hides the real error in log files: print the end of each one."""
    for root, _, files in os.walk(ws):
        for f in files:
            if f.endswith(".log"):
                path = os.path.join(root, f)
                lines = open(path, errors="replace").read().splitlines()
                print(f"\n===== {path} (last 40 lines) =====")
                print("\n".join(lines[-40:]))


print("Creating platform...")
try:
    # processor + OS in the same call (works in most versions)
    platform = client.create_platform_component(
        name="quote_platform", hw_design=xsa, os="standalone",
        cpu="ps7_cortexa9_0", domain_name=DOMAIN)
except Exception as first:
    print(f"  one-step create failed ({first}); trying name + hardware, then domain")
    shutil.rmtree(os.path.join(ws, "quote_platform"), ignore_errors=True)
    try:
        platform = client.create_platform_component(name="quote_platform", hw_design=xsa)
        platform.add_domain(name=DOMAIN, cpu="ps7_cortexa9_0", os="standalone")
    except Exception:
        show_logs()
        raise
try:
    platform.build()
except Exception:
    show_logs()
    raise

xpfm = os.path.join(ws, "quote_platform", "export", "quote_platform", "quote_platform.xpfm")

# ---- 2. application: Hello World template, with main.c's code in helloworld.c
print("Creating application...")
app = client.create_app_component(name="quote_app", platform=xpfm,
                                  domain=DOMAIN, template="hello_world")
src = os.path.join(ws, "quote_app", "src")
# The template's CMakeLists.txt names helloworld.c directly (Vitis 2024+), so a
# deleted helloworld.c breaks the build. Put main.c's code into that file instead:
# same build, one main().
shutil.copyfile(main_c, os.path.join(src, "helloworld.c"))
print(f"  {os.path.basename(main_c)} -> quote_app/src/helloworld.c")

print("Building application...")
try:
    app.build()
except Exception:
    show_logs()
    raise

elf = os.path.join(ws, "quote_app", "build", "quote_app.elf")
print("\nDONE" if os.path.isfile(elf) else "\nBuild finished but no ELF found; check the log above")
print("program:", elf)
vitis.dispose()
