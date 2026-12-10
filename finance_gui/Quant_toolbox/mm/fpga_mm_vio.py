"""
Run the market maker replay on the board over JTAG (VIO), and check the result
against the Python model. Same connection as the Monte Carlo pricer and the
live-quote VIO design (uses VivadoTcl from fpga_link.py).

    python mm_model.py               # writes itch_replay.mem, fills.mem, run_config.json
    (build the bitstream with those two .mem files, see README)
    MM_BITFILE=mm_vio_top.bit MM_LTXFILE=mm_vio_top.ltx python fpga_mm_vio.py

Prints the board's result next to the model's, and the tick-to-order latency
in clocks and in nanoseconds at the measured clock rate.
"""

import json
import os
import shutil
import sys
import time
from pathlib import Path

from fpga_link import FpgaError, VivadoTcl, resolve

OUTS = {"ctl_start": 1, "ctl_nbytes": 32, "ctl_symbol": 64, "ctl_locate": 16, "ctl_s_ref": 32,
        "ctl_c_ref": 32, "ctl_delta": 32, "ctl_gamma": 32, "ctl_enable": 1, "ctl_half_spread": 32,
        "ctl_skew": 32, "ctl_quote_size": 16, "ctl_max_inv": 16, "ctl_hedge_thresh": 32,
        "ctl_kill": 1, "ctl_max_qty_opt": 16, "ctl_max_qty_stk": 16, "ctl_max_pos_opt": 16,
        "ctl_max_pos_stk": 32, "ctl_band_opt": 32, "ctl_band_stk": 32, "ctl_max_notional": 48,
        "ctl_burst": 8, "ctl_refill": 32}
INS = {"st_done": 1, "st_stream_cycles": 32, "st_fills": 32, "st_msgs": 32, "st_matched": 32,
       "st_bid_px": 32, "st_ask_px": 32, "st_fair": 32, "st_delta_now": 32, "st_inv": 16,
       "st_stock_pos": 32, "st_opt_pos_risk": 32, "st_stk_pos_risk": 32, "st_n_acc": 32,
       "st_n_rej": 32, "st_rej_seen": 6, "st_n_miss": 32, "st_n_collide": 32, "st_n_dropped": 32,
       "st_n_pend": 32, "st_hash": 32, "st_lat_min": 32, "st_lat_max": 32, "st_lat_sum": 48,
       "st_lat_count": 32, "st_trades": 32, "st_ticks": 32}
SIGNED = {"st_inv", "st_stock_pos", "st_opt_pos_risk", "st_stk_pos_risk"}


def hexw(value, width):
    return f"{value & ((1 << width) - 1):0{(width + 3) // 4}X}"


def signed(v, width):
    return v - (1 << width) if v & (1 << (width - 1)) else v


class FpgaMarketMakerVIO:
    def __init__(self, progress=print):
        vivado = os.environ.get("VIVADO_BIN") or shutil.which("vivado") or "vivado"
        ltx = os.environ.get("MM_LTXFILE", "mm_vio_top.ltx")
        bit = os.environ.get("MM_BITFILE", "mm_vio_top.bit")
        if not Path(ltx).is_file():
            raise FpgaError(f"Probes file not found: {ltx} (set MM_LTXFILE)")
        bit = Path(bit).resolve().as_posix() if Path(bit).is_file() else ""
        ltx = Path(ltx).resolve().as_posix()
        server = os.environ.get("FPGA_HW_SERVER", "localhost:3121")

        progress("Starting Vivado (~20 s)...")
        self.tcl = VivadoTcl([vivado, "-mode", "tcl", "-nolog", "-nojournal"])
        try:
            progress("Opening the JTAG target...")
            self.tcl.call(f"""
                open_hw_manager
                if {{[llength [get_hw_servers -quiet]] == 0}} {{ connect_hw_server -url {server} }}
                if {{[llength [get_hw_targets -quiet]] == 0}} {{ error "No JTAG target found. Is the board plugged in?" }}
                catch {{ open_hw_target }}
                set dev [lindex [get_hw_devices -quiet xc7z020*] 0]
                if {{$dev eq ""}} {{ error "No xc7z020 on the JTAG chain: [get_hw_devices]" }}
                current_hw_device $dev
                set_property PROBES.FILE {{{ltx}}} $dev
                set_property FULL_PROBES.FILE {{{ltx}}} $dev
                refresh_hw_device $dev
                set have 0
                foreach v [get_hw_vios -quiet -of_objects $dev] {{
                    foreach p [get_hw_probes -quiet -of_objects $v] {{
                        if {{[string match "*st_lat_sum*" [get_property NAME $p]]}} {{ set have 1 }}
                    }}
                }}
                if {{!$have}} {{
                    if {{"{bit}" eq ""}} {{ error "Board doesn't have the market maker design and MM_BITFILE isn't set" }}
                    set_property PROGRAM.FILE {{{bit}}} $dev
                    program_hw_devices $dev
                    refresh_hw_device $dev
                }}
                set ::mm_vio [lindex [get_hw_vios -of_objects $dev] 0]
                set ::mm_p [get_hw_probes -of_objects $::mm_vio]
                return ""
            """, timeout=300)

            names = self.tcl.call(
                "set r {}; foreach p $::mm_p { lappend r [get_property NAME $p] }; join $r \\n"
            ).splitlines()
            idx = resolve(list(OUTS) + list(INS), names, "VIO")
            lines = [f"set ::mm_{n} [lindex $::mm_p {idx[n]}]" for n in list(OUTS) + list(INS)]
            lines += [f"set_property OUTPUT_VALUE_RADIX HEX $::mm_{n}" for n in OUTS]
            lines += [f"set_property INPUT_VALUE_RADIX HEX $::mm_{n}" for n in INS]
            self.tcl.call("\n".join(lines))
        except Exception:
            self.close()
            raise

    def write(self, values):
        lines = [f"set_property OUTPUT_VALUE {hexw(v, OUTS[n])} $::mm_{n}" for n, v in values.items()]
        lines.append("commit_hw_vio $::mm_vio")
        self.tcl.call("\n".join(lines))

    def read(self, names):
        script = "refresh_hw_vio $::mm_vio\nset r {}\n"
        script += "\n".join(f"lappend r [get_property INPUT_VALUE $::mm_{n}]" for n in names)
        script += "\nreturn $r"
        out = {}
        for n, v in zip(names, self.tcl.call(script).split()):
            v = int(v, 16)
            out[n] = signed(v, INS[n]) if n in SIGNED else v
        return out

    def clock_hz(self, seconds=1.5):
        def sample():
            t0 = time.perf_counter()
            ticks = self.read(["st_ticks"])["st_ticks"]
            return ticks, (t0 + time.perf_counter()) / 2
        a, ta = sample()
        time.sleep(seconds)
        b, tb = sample()
        return ((b - a) % (1 << 32)) / (tb - ta)

    def run(self, run_config, timeout=10):
        cfg = run_config["config"]
        sym = int.from_bytes(cfg["symbol"].encode().ljust(8)[:8], "big")
        vals = {"ctl_start": 0, "ctl_nbytes": run_config["nbytes"], "ctl_symbol": sym,
                "ctl_locate": cfg["locate"]}
        for k in OUTS:
            short = k[4:]
            if k not in vals and short in cfg:
                vals[k] = int(cfg[short])
        self.write(vals)
        self.write({"ctl_start": 1})                 # rising edge starts the replay
        deadline = time.monotonic() + timeout
        while not self.read(["st_done"])["st_done"]:
            if time.monotonic() > deadline:
                raise FpgaError("replay didn't finish")
            time.sleep(0.01)
        self.write({"ctl_start": 0})
        return self.read([n for n in INS if n != "st_ticks"])

    def close(self):
        if getattr(self, "tcl", None) is not None:
            self.tcl.close()
            self.tcl = None


def main():
    rc = json.loads(Path(sys.argv[1] if len(sys.argv) > 1 else "run_config.json").read_text())
    exp = rc["expected"]
    board = FpgaMarketMakerVIO()
    try:
        hz = board.clock_hz()
        got = board.run(rc)
    finally:
        board.close()

    print(f"\nclock {hz / 1e6:.2f} MHz\n")
    print(f"{'':16}{'board':>14}{'model':>14}")
    bad = 0
    for k, v in exp.items():
        b = got.get("st_" + k)
        if b is None:
            continue
        if k in ("fair", "delta_now", "hash"):
            b &= 0xFFFFFFFF
        mark = "" if b == v else "   <-- differs"
        bad += b != v
        print(f"{k:16}{b:>14}{v:>14}{mark}")
    ns = 1e9 / hz
    n = max(1, got["st_lat_count"])
    print(f"\ntick-to-order on the FPGA: min {got['st_lat_min']} / avg {got['st_lat_sum'] / n:.1f} / "
          f"max {got['st_lat_max']} clocks = {got['st_lat_min'] * ns:.0f} / "
          f"{got['st_lat_sum'] / n * ns:.0f} / {got['st_lat_max'] * ns:.0f} ns")
    print(f"throughput: {rc['nbytes']} bytes, {got['st_msgs']} messages in {got['st_stream_cycles']} "
          f"clocks = {got['st_msgs'] / (got['st_stream_cycles'] * ns) * 1e3:.1f} M messages/s")
    print("\nALL MATCH" if not bad else f"\n{bad} values differ from the model")


if __name__ == "__main__":
    main()
