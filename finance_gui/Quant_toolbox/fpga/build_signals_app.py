"""
build_signals_app.py - build the ARM program for the combined bitstream.

    FW_DIR=/path/to/fw vitis -s build_signals_app.py     # recommended: your fw/main.c + signals_bridge.c
    vitis -s build_signals_app.py                        # stand-alone signals_app.c (trading window only)

Needs vivado/signals.xsa and sw/signals_addr.h from build_signals.tcl.
With FW_DIR, fw/main.c must already call signals_handle() (2 lines, see
sw/signals_bridge.h). Output: vitis/signals_app/build/signals_app.elf

If your Vitis version rejects a call here, your build_quote_app.py already
works on this board: point it at vivado/signals.xsa and add
sw/signals_bridge.c, sw/signals_bridge.h and sw/signals_addr.h to its sources.
"""
import glob
import os
import shutil

import vitis

HERE = os.path.dirname(os.path.abspath(__file__))
XSA = os.path.join(HERE, "vivado", "signals.xsa")
SW = os.path.join(HERE, "sw")
WS = os.path.join(HERE, "vitis")
DOMAIN = "standalone_ps7_cortexa9_0"
FW_DIR = os.environ.get("FW_DIR")

shutil.rmtree(WS, ignore_errors=True)          # fresh workspace every build
client = vitis.create_client()
client.set_workspace(path=WS)

platform = client.create_platform_component(
    name="signals_plat", hw_design=XSA, os="standalone",
    cpu="ps7_cortexa9_0", domain_name=DOMAIN)
platform.build()

xpfm = os.path.join(WS, "signals_plat", "export", "signals_plat", "signals_plat.xpfm")
app = client.create_app_component(
    name="signals_app", platform=xpfm, domain=DOMAIN, template="empty_application")

bridge = ["signals_bridge.c", "signals_bridge.h", "signals_addr.h"]
if FW_DIR:                                     # your quote program + the bridge
    fw_files = [os.path.basename(f) for f in glob.glob(os.path.join(FW_DIR, "*.[ch]"))]
    app.import_files(from_loc=FW_DIR, files=fw_files, dest_dir_in_cmp="src")
    app.import_files(from_loc=SW, files=bridge, dest_dir_in_cmp="src")
else:                                          # trading window only
    app.import_files(from_loc=SW, files=["signals_app.c"] + bridge, dest_dir_in_cmp="src")
app.build()

print("ELF:", os.path.join(WS, "signals_app", "build", "signals_app.elf"))
vitis.dispose()
