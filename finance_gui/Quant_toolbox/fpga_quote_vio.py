"""
Live quotes over JTAG (VIO), same connection the Monte Carlo pricer uses.
No ARM program, no UART, nothing board-specific.

Same interface as FpgaQuoter in fpga_quote.py:
    q = FpgaQuoterVIO(progress=print)   # starts Vivado, programs the board if needed
    q.set_reference(S_ref, C_ref, delta, gamma)
    quote = q.quote(S)                   # quote.call, quote.board_ns, quote.round_trip_s
    q.close()

Configuration (environment variables):
    QUOTE_BITFILE   quote_vio_top.bit   (programmed if the board doesn't have it)
    QUOTE_LTXFILE   quote_vio_top.ltx   (required)
    VIVADO_BIN, FPGA_HW_SERVER          same as for the pricer
"""

import os
import shutil
import time
from pathlib import Path

from fpga_link import FpgaError, VivadoTcl, resolve
from fpga_quote import Quote

OUTS = ["qctl_s", "qctl_s_ref", "qctl_c_ref", "qctl_delta", "qctl_gamma", "qctl_tag"]
INS = ["qst_c_now", "qst_tag", "qst_id"]
BOARD_ID = 0x51554F54            # "QUOT"
PIPELINE_CYCLES = 4              # quote_core.v
NOMINAL_CLOCK_HZ = 65e6          # internal oscillator (approximate)


def hex32(raw):
    return f"{raw & 0xFFFFFFFF:08X}"


def to_q(value, frac):
    raw = int(round(value * (1 << frac)))
    if not -(1 << 31) <= raw < (1 << 31):
        raise FpgaError(f"{value} doesn't fit in Q{32 - frac}.{frac}")
    return raw


def signed32(v):
    return v - (1 << 32) if v & 0x80000000 else v


class FpgaQuoterVIO:
    port = "JTAG (VIO)"

    def __init__(self, progress=lambda s: None):
        vivado = os.environ.get("VIVADO_BIN") or shutil.which("vivado") or "vivado"
        ltx = os.environ.get("QUOTE_LTXFILE", "quote_vio_top.ltx")
        bit = os.environ.get("QUOTE_BITFILE", "quote_vio_top.bit")
        if not Path(ltx).is_file():
            raise FpgaError(f"Probes file not found: {ltx} (set QUOTE_LTXFILE)")
        bit = Path(bit).resolve().as_posix() if Path(bit).is_file() else ""
        ltx = Path(ltx).resolve().as_posix()
        server = os.environ.get("FPGA_HW_SERVER", "localhost:3121")

        progress("Starting Vivado (~20 s)...")
        self.tcl = VivadoTcl([vivado, "-mode", "tcl", "-nolog", "-nojournal"])
        self.tag = 0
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
                # Is the quote design loaded? (the pricer design has a VIO too)
                set have 0
                foreach v [get_hw_vios -quiet -of_objects $dev] {{
                    foreach p [get_hw_probes -quiet -of_objects $v] {{
                        if {{[string match "*qst_c_now*" [get_property NAME $p]]}} {{ set have 1 }}
                    }}
                }}
                if {{!$have}} {{
                    if {{"{bit}" eq ""}} {{ error "Board doesn't have the quote design and QUOTE_BITFILE isn't set" }}
                    set_property PROGRAM.FILE {{{bit}}} $dev
                    program_hw_devices $dev
                    refresh_hw_device $dev
                }}
                set ::q_vio [lindex [get_hw_vios -of_objects $dev] 0]
                set ::q_p [get_hw_probes -of_objects $::q_vio]
                return ""
            """, timeout=300)

            names = self.tcl.call(
                "set r {}; foreach p $::q_p { lappend r [get_property NAME $p] }; join $r \\n"
            ).splitlines()
            idx = resolve(OUTS + INS, names, "VIO")

            # Name each probe once, set hex radix, and define the per-quote command
            lines = [f"set ::q_{n} [lindex $::q_p {idx[n]}]" for n in OUTS + INS]
            lines += [f"set_property OUTPUT_VALUE_RADIX HEX $::q_{n}" for n in OUTS]
            lines += [f"set_property INPUT_VALUE_RADIX HEX $::q_{n}" for n in INS]
            lines.append("""
                proc ::q_quote {s tag} {
                    set_property OUTPUT_VALUE $s $::q_qctl_s
                    set_property OUTPUT_VALUE $tag $::q_qctl_tag
                    commit_hw_vio $::q_vio
                    refresh_hw_vio $::q_vio
                    return [list [get_property INPUT_VALUE $::q_qst_c_now] [get_property INPUT_VALUE $::q_qst_tag]]
                }
                proc ::q_read {} {
                    refresh_hw_vio $::q_vio
                    return [list [get_property INPUT_VALUE $::q_qst_c_now] [get_property INPUT_VALUE $::q_qst_tag] [get_property INPUT_VALUE $::q_qst_id]]
                }
            """)
            self.tcl.call("\n".join(lines))

            ident = int(self.tcl.call("::q_read").split()[2], 16)
            if ident != BOARD_ID:
                raise FpgaError(f"Quote design ID is {ident:#x}, expected {BOARD_ID:#x}")
        except Exception:
            self.close()
            raise

    def set_reference(self, S_ref, C_ref, delta, gamma):
        vals = {"qctl_s_ref": to_q(S_ref, 16), "qctl_c_ref": to_q(C_ref, 16),
                "qctl_delta": to_q(delta, 24), "qctl_gamma": to_q(gamma, 24)}
        lines = [f"set_property OUTPUT_VALUE {hex32(v)} $::q_{n}" for n, v in vals.items()]
        lines.append("commit_hw_vio $::q_vio")
        self.tcl.call("\n".join(lines))

    def quote(self, S):
        self.tag = (self.tag + 1) & 0xFFFF
        t0 = time.perf_counter()
        c, tag = self.tcl.call(f"::q_quote {hex32(to_q(S, 16))} {self.tag:04X}").split()
        # The answer is ready 4 clocks after the commit, long before the read
        # arrives, but check the tag anyway; re-read if it's ever behind.
        for _ in range(3):
            if int(tag, 16) == self.tag:
                break
            c, tag, _id = self.tcl.call("::q_read").split()
        else:
            raise FpgaError("FPGA result didn't match the request")
        board_ns = int(PIPELINE_CYCLES / NOMINAL_CLOCK_HZ * 1e9)
        return Quote(S, signed32(int(c, 16)) / 65536, board_ns, time.perf_counter() - t0)

    def close(self):
        if getattr(self, "tcl", None) is not None:
            self.tcl.close()
            self.tcl = None
