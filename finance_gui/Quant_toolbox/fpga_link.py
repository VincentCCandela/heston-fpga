"""
Laptop <-> FPGA link for the Monte Carlo pricer in pricer_top.v.

The board is driven through Vivado's hardware manager over JTAG:
  - VIO  : write the parameters, start a run, read payoff sum / path count / cycles
  - ILA  : capture the first few paths, step by step, and export them as CSV

One Vivado process is started in Tcl mode the first time the FPGA is used and
kept open (Vivado takes a while to start), then reused for every run.

Configuration (environment variables):
  VIVADO_BIN      path to vivado / vivado.bat   (default: "vivado" on PATH)
  FPGA_BITFILE    pricer_top.bit  - programmed only if the board doesn't already
                                    have the pricer loaded
  FPGA_LTXFILE    pricer_top.ltx  - debug probes file (required)
  FPGA_HW_SERVER  hw_server URL   (default: localhost:3121)
  FPGA_BACKEND    "vivado" (default) or "emulate" to try the GUI without a board

Timing reported for a run:
  onchip_s : clock cycles counted on the FPGA from start to done / clock rate.
             This is the compute time. The internal oscillator is only roughly
             65 MHz, so the real rate is measured when connecting.
  wall_s   : laptop wall-clock time for the whole run, including JTAG traffic.
"""

import atexit
import csv
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from pathlib import Path

import numpy as np

# Unique to my board through trial and error and reading docs
NUM_LANES = 4
TRACE_DEPTH = 16384
NOMINAL_CLOCK_HZ = 65e6


VIO_IN = ["st_payoff_sum", "st_path_count", "st_cycles", "st_ticks", "st_status", "st_seed"]
VIO_OUT = ["ctl_run", "ctl_s0", "ctl_k", "ctl_mu", "ctl_sigma", "ctl_p", "ctl_nu",
           "ctl_steps", "ctl_paths", "ctl_trace"]
VIO_WIDTH = {"ctl_run": 1, "ctl_steps": 16, "ctl_trace": 16}  
ILA_PROBES = ["trace_valid", "trace_id", "trace_step", "trace_x"]

READY, BUSY, DONE = 1, 2, 4      


class FpgaError(Exception):
    pass


# --------------------------------------------------------------------------- #
# Fixed point
# --------------------------------------------------------------------------- #
def to_fixed(value, frac, name):
    """Signed 32-bit two's complement with `frac` fractional bits, as 8 hex digits."""
    raw = int(round(value * (1 << frac)))
    if not -(1 << 31) <= raw < (1 << 31):
        raise FpgaError(f"{name} = {value} doesn't fit the FPGA's fixed-point range")
    return f"{raw & 0xFFFFFFFF:08X}"


def from_signed(raw, bits):
    return raw - (1 << bits) if raw & (1 << (bits - 1)) else raw


def fpga_inputs(params, M, trace_paths):
    """Convert option_gui params to what the FPGA needs, and check the ranges."""
    S0, K, n = params["S0"], params["K"], int(params["n"])
    sigma = math.exp(params["h_bar"])
    if not 0 < S0 < 30000 or not 0 <= K < 30000:
        raise FpgaError("S0 and K must be below $30,000 (Q16.16 prices on the FPGA)")
    if not 1 <= n <= 65535:
        raise FpgaError("Steps n must be 1..65535 on the FPGA")
    if not 1 <= M < 2**32:
        raise FpgaError("Simulations M must be below 2^32 on the FPGA")
    lane0 = math.ceil(M / NUM_LANES)                 # paths simulated by lane 0 (traced)
    trace = max(0, min(int(trace_paths), TRACE_DEPTH // n, lane0, 65534))
    return {
        "ctl_s0": to_fixed(S0, 16, "S0"),
        "ctl_k": to_fixed(K, 16, "K"),
        "ctl_mu": to_fixed(params["mu"], 24, "mu"),
        "ctl_sigma": to_fixed(sigma, 24, "sigma"),
        "ctl_p": to_fixed(params["p"], 24, "p"),
        "ctl_nu": to_fixed(params["nu"], 24, "nu"),
        "ctl_steps": f"{n:04X}",
        "ctl_paths": f"{M:08X}",
        "ctl_trace": f"{trace:04X}",
    }, trace


def range_warning(params):
    """exp() on the FPGA is a table over [-4, 4): warn if log-returns could leave it."""
    spread = math.exp(params["h_bar"]) * math.sqrt(params["n"])
    if spread > 0.9 or abs(params["mu"]) * params["n"] > 2:
        return ("FPGA: log-returns may exceed the exp() table range [-4, 4), "
                "so extreme paths get clipped.")
    return None


# --------------------------------------------------------------------------- #
# Vivado Tcl session
# --------------------------------------------------------------------------- #
class VivadoTcl:
    """A long-running `vivado -mode tcl` process we send Tcl to and read results from."""

    def __init__(self, argv):
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            self.proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, bufsize=1, creationflags=flags,
            )
        except OSError as e:
            raise FpgaError(f"Could not start Vivado ({argv[0]}): {e}. "
                            "Set VIVADO_BIN to the vivado executable.") from e
        self.lines = queue.Queue()
        self.log = deque(maxlen=60)
        self.lock = threading.Lock()
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        for line in self.proc.stdout:
            self.lines.put(line.rstrip("\r\n"))
        self.lines.put(None)

    def call(self, script, timeout=120):
        """Run Tcl, return its result as text. Tcl errors raise FpgaError."""
        with self.lock:
            tok = uuid.uuid4().hex[:12]
            # One top-level command, so no prompt gets printed in the middle of the output
            self.proc.stdin.write(
                "if 1 {\n"
                f"set __rc [catch {{\n{script}\n}} __res]\n"
                f'puts "\\n@@{tok}@@BEGIN"\n'
                "puts $__res\n"
                f'puts "@@{tok}@@END $__rc"\n'
                "flush stdout\n"
                "}\n"
            )
            self.proc.stdin.flush()

            deadline = time.monotonic() + timeout
            out, collecting = [], False
            while True:
                try:
                    line = self.lines.get(timeout=max(0.01, deadline - time.monotonic()))
                except queue.Empty:
                    raise FpgaError(f"Vivado did not answer within {timeout} s") from None
                if line is None:
                    raise FpgaError("Vivado exited:\n" + "\n".join(self.log))
                if f"@@{tok}@@BEGIN" in line:
                    collecting = True
                elif f"@@{tok}@@END" in line:
                    rc = int(line.split()[-1])
                    break
                elif collecting:
                    out.append(line)
                else:
                    self.log.append(line)

            text = "\n".join(out).strip()
            if rc not in (0, 2):          # 0 = ok, 2 = `return`
                raise FpgaError(text or "Tcl error")
            return text

    def close(self):
        if self.proc.poll() is None:
            try:
                self.proc.stdin.write("exit\n")
                self.proc.stdin.flush()
                self.proc.wait(timeout=10)
            except Exception:
                self.proc.kill()


def _base(name):
    """'core_i/st_cycles[63:0]' -> 'st_cycles'"""
    return re.sub(r"\[.*\]$", "", name).split("/")[-1]


def resolve(wanted, available, kind):
    """Map wire names to the probe indexes Vivado reports (tolerates renamed nets)."""
    bases = [_base(a) for a in available]
    found = {}
    for w in wanted:
        hits = [i for i, b in enumerate(bases) if b == w]
        if not hits:
            short = w.split("_", 1)[1]                  # st_payoff_sum -> payoff_sum
            hits = [i for i, b in enumerate(bases) if b == short or b.endswith("_" + short)]
        if len(hits) != 1:
            raise FpgaError(f"{kind} probe '{w}' not found (or ambiguous). "
                            f"Probes on the board: {', '.join(available)}")
        found[w] = hits[0]
    return found


# --------------------------------------------------------------------------- #
# The FPGA pricer
# --------------------------------------------------------------------------- #
class FpgaPricer:
    name = "FPGA"
    emulated = False

    def __init__(self):
        self.tcl = None
        self.clock_hz = None
        self.seed = None

    # ---------------- connection
    def connect(self, progress=lambda s: None):
        if self.tcl is not None and self.tcl.proc.poll() is None:
            return
        vivado = os.environ.get("VIVADO_BIN") or shutil.which("vivado") or "vivado"
        ltx = os.environ.get("FPGA_LTXFILE", "pricer_top.ltx")
        bit = os.environ.get("FPGA_BITFILE", "pricer_top.bit")
        if not Path(ltx).is_file():
            raise FpgaError(f"Debug probes file not found: {ltx} (set FPGA_LTXFILE)")

        progress("FPGA: starting Vivado (first run only, ~20 s)...")
        self.tcl = VivadoTcl([vivado, "-mode", "tcl", "-nolog", "-nojournal"])
        atexit.register(self.close)
        try:
            self._open_device(Path(ltx).resolve().as_posix(),
                              Path(bit).resolve().as_posix() if Path(bit).is_file() else "",
                              os.environ.get("FPGA_HW_SERVER", "localhost:3121"), progress)
            progress("FPGA: waiting for the random number generators to be seeded...")
            self._wait_status(READY, timeout=30, what="seeding (status.ready)")
            self.seed = self._read(["st_seed"])[0]
            progress("FPGA: measuring the clock...")
            self.clock_hz = self._measure_clock()
        except Exception:
            self.close()
            raise

    def _open_device(self, ltx, bit, server, progress):
        progress("FPGA: opening the JTAG target...")
        self.tcl.call(f"""
            open_hw_manager
            if {{[llength [get_hw_servers -quiet]] == 0}} {{ connect_hw_server -url {server} }}
            if {{[llength [get_hw_targets -quiet]] == 0}} {{ error "No JTAG target found" }}
            catch {{ open_hw_target }}
            set dev [lindex [get_hw_devices -quiet xc7z020*] 0]
            if {{$dev eq ""}} {{ error "No xc7z020 on the JTAG chain: [get_hw_devices]" }}
            current_hw_device $dev
            set_property PROBES.FILE {{{ltx}}} $dev
            set_property FULL_PROBES.FILE {{{ltx}}} $dev
            refresh_hw_device $dev
            # Is the pricer loaded? (the live-quote design has a VIO too)
            set have 0
            foreach v [get_hw_vios -quiet -of_objects $dev] {{
                foreach p [get_hw_probes -quiet -of_objects $v] {{
                    if {{[string match "*payoff_sum*" [get_property NAME $p]]}} {{ set have 1 }}
                }}
            }}
            if {{!$have}} {{
                if {{"{bit}" eq ""}} {{ error "Board isn't programmed with the pricer and no bitfile was given (FPGA_BITFILE)" }}
                puts "@@programming"
                set_property PROGRAM.FILE {{{bit}}} $dev
                program_hw_devices $dev
                refresh_hw_device $dev
            }}
            set ::mc_vio [lindex [get_hw_vios -of_objects $dev] 0]
            set ::mc_ila [lindex [get_hw_ilas -of_objects $dev] 0]
            if {{$::mc_ila eq ""}} {{ error "No ILA found in the design" }}
            set ::mc_vp [get_hw_probes -of_objects $::mc_vio]
            set ::mc_ip [get_hw_probes -of_objects $::mc_ila]
            return ""
        """, timeout=300)

        names = lambda var: self.tcl.call(
            f"set r {{}}; foreach p ${var} {{ lappend r [get_property NAME $p] }}; join $r \\n"
        ).splitlines()
        vio_names, ila_names = names("::mc_vp"), names("::mc_ip")
        self.vp = resolve(VIO_IN + VIO_OUT, vio_names, "VIO")
        self.ip = resolve(ILA_PROBES, ila_names, "ILA")

        radix = [f"set_property INPUT_VALUE_RADIX HEX [lindex $::mc_vp {self.vp[n]}]" for n in VIO_IN]
        radix += [f"set_property OUTPUT_VALUE_RADIX HEX [lindex $::mc_vp {self.vp[n]}]" for n in VIO_OUT]
        radix += [f"catch {{set_property DISPLAY_RADIX HEX [lindex $::mc_ip {i}]}}" for i in self.ip.values()]
        self.tcl.call("\n".join(radix))

    def close(self):
        if self.tcl is not None:
            self.tcl.close()
            self.tcl = None

    # ---------------- VIO helpers
    def _probe(self, name):
        return f"[lindex $::mc_vp {self.vp[name]}]"

    def _write(self, values):
        lines = [f"set_property OUTPUT_VALUE {v} {self._probe(k)}" for k, v in values.items()]
        lines.append("commit_hw_vio $::mc_vio")
        self.tcl.call("\n".join(lines))

    def _read(self, names):
        script = "refresh_hw_vio $::mc_vio\nset r {}\n"
        script += "\n".join(f"lappend r [get_property INPUT_VALUE {self._probe(n)}]" for n in names)
        script += "\nreturn $r"
        return [int(v, 16) for v in self.tcl.call(script).split()]

    def _wait_status(self, mask, timeout, what, want=True):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = self._read(["st_status"])[0]
            if bool(status & mask) == want:
                return status
            time.sleep(0.005)
        raise FpgaError(f"FPGA timed out waiting for {what}")

    def _measure_clock(self, seconds=1.5):
        """Real clock rate from a free-running counter read twice, `seconds` apart."""
        def sample():
            t0 = time.perf_counter()
            ticks = self._read(["st_ticks"])[0]
            return ticks, (t0 + time.perf_counter()) / 2
        a, ta = sample()
        time.sleep(seconds)
        b, tb = sample()
        hz = (b - a) / (tb - ta)
        if not 1e6 < hz < 1e9:
            raise FpgaError(f"Clock measurement gave {hz / 1e6:.1f} MHz, which can't be right")
        return hz

    # ---------------- ILA
    def _arm_ila(self):
        v = f"[lindex $::mc_ip {self.ip['trace_valid']}]"
        self.tcl.call(f"""
            # Read-only (already BASIC_ONLY) when the ILA has no advanced trigger
            if {{[get_property CONTROL.TRIGGER_MODE $::mc_ila] ne "BASIC_ONLY"}} {{
                catch {{ set_property CONTROL.TRIGGER_MODE BASIC_ONLY $::mc_ila }}
            }}
            set_property CONTROL.CAPTURE_MODE BASIC $::mc_ila
            set_property CONTROL.TRIGGER_POSITION 0 $::mc_ila
            set_property CONTROL.DATA_DEPTH {TRACE_DEPTH} $::mc_ila
            set_property TRIGGER_COMPARE_VALUE eq1'b1 {v}
            set_property CAPTURE_COMPARE_VALUE eq1'b1 {v}
            run_hw_ila $::mc_ila
        """)

    def _read_ila(self):
        path = Path(tempfile.gettempdir()) / f"fpga_paths_{os.getpid()}.csv"
        for p in (path, Path(str(path) + ".csv")):
            p.unlink(missing_ok=True)
        self.tcl.call(f"""
            wait_on_hw_ila -timeout 1 $::mc_ila
            write_hw_ila_data -force -csv_file {{{path.as_posix()}}} [upload_hw_ila_data $::mc_ila]
        """, timeout=180)
        for p in (path, Path(str(path) + ".csv")):
            if p.is_file():
                return p.read_text()
        raise FpgaError("ILA data file was not written")

    # ---------------- pricing
    def price(self, params, M, trace_paths, progress=lambda s: None):
        self.connect(progress)
        values, trace = fpga_inputs(params, M, trace_paths)

        progress("FPGA: sending parameters...")
        self._write({"ctl_run": "0", **values})
        self._wait_status(BUSY | DONE, timeout=10, what="idle", want=False)
        self._arm_ila()

        progress(f"FPGA: simulating {M:,} paths...")
        start = time.perf_counter()
        self._write({"ctl_run": "1"})
        self._wait_status(DONE, timeout=600, what="the run to finish")
        wall = time.perf_counter() - start

        payoff_sum, count, cycles = self._read(["st_payoff_sum", "st_path_count", "st_cycles"])

        # Keep run high until the ILA is full: the padding samples that finish
        # the capture are only sent while the core is in its DONE state.
        progress("FPGA: downloading the traced paths...")
        x = parse_trace_csv(self._read_ila(), trace, int(params["n"]))
        self._write({"ctl_run": "0"})

        payoff_mean = from_signed(payoff_sum, 64) / 65536 / count
        return finish_result(self, params, M, count, payoff_mean, cycles, self.clock_hz, wall, x)


def finish_result(backend, params, M, count, payoff_mean, cycles, clock_hz, wall, x):
    n = int(params["n"])
    disc = params["beta"] ** n
    paths = params["S0"] * np.exp(x) if x is not None else None
    return {
        "price": disc * payoff_mean,
        "simulations": count,
        "cycles": int(cycles),
        "clock_hz": clock_hz,
        "onchip_s": cycles / clock_hz,
        "wall_s": wall,
        "lanes": NUM_LANES,
        "steps_per_s": count * n / (cycles / clock_hz),
        "paths": paths,                 # (k, n+1) prices, or None
        "emulated": backend.emulated,
        "warning": range_warning(params),
    }


def parse_trace_csv(text, k, n):
    """
    Vivado ILA CSV -> (k, n+1) array of log-returns x (x[:, 0] = 0).
    Row 1 is the header, row 2 the radix of each column, then one row per sample.
    """
    if k == 0:
        return None
    rows = list(csv.reader(text.splitlines()))
    header = [h.strip() for h in rows[0]]
    body = rows[1:]
    radix = None
    if body and body[0][0].lower().startswith("radix"):
        radix = [r.split("-")[-1].strip().upper() for r in body[0]]
        body = body[1:]

    def col(name):
        hits = [i for i, h in enumerate(header) if _base(h) == name or _base(h).endswith(name)]
        if len(hits) != 1:
            raise FpgaError(f"ILA CSV has no unique column for {name}: {header}")
        return hits[0]

    ci, cs, cx = col("trace_id"), col("trace_step"), col("trace_x")

    def val(row, c, bits):
        r = (radix[c] if radix else "HEX")
        v = row[c].strip()
        if r.startswith("HEX"):
            return int(v, 16)
        if r.startswith("BIN"):
            return int(v, 2)
        v = int(v)
        return v & ((1 << bits) - 1)

    x = np.full((k, n + 1), np.nan)
    x[:, 0] = 0.0
    for row in body:
        if len(row) <= max(ci, cs, cx):
            continue
        pid, step = val(row, ci, 16), val(row, cs, 16)
        if pid < k and 1 <= step <= n:
            x[pid, step] = from_signed(val(row, cx, 32), 32) / 2**24
    missing = np.isnan(x).sum()
    if missing:
        raise FpgaError(f"ILA capture is missing {missing} of {k * n} path samples")
    return x


# --------------------------------------------------------------------------- #
# Emulator: same interface, no hardware. Float maths and an estimated cycle
# count, so the GUI can be tried without the board. Clearly labelled as such.
# --------------------------------------------------------------------------- #
class EmulatedFpga:
    name = "FPGA (emulated)"
    emulated = True
    clock_hz = NOMINAL_CLOCK_HZ

    def price(self, params, M, trace_paths, progress=lambda s: None):
        _, trace = fpga_inputs(params, M, trace_paths)
        n, S0, K = int(params["n"]), params["S0"], params["K"]
        sigma, mu, p, nu = math.exp(params["h_bar"]), params["mu"], params["p"], params["nu"]
        rng = np.random.default_rng()
        progress(f"FPGA (emulated): simulating {M:,} paths...")
        start = time.perf_counter()
        total, x_trace = 0.0, None
        chunk = 100_000
        for first in range(0, M, chunk):
            m = min(chunk, M - first)
            x, dh = np.zeros(m), np.zeros(m)
            keep = np.zeros((min(trace, m), n + 1)) if first == 0 else None
            for t in range(n):
                x += mu + sigma * np.exp(dh) * rng.standard_normal(m)
                dh = p * dh + nu * rng.standard_normal(m)
                if keep is not None:
                    keep[:, t + 1] = x[: len(keep)]
            total += np.maximum(S0 * np.exp(np.clip(x, -4, 4)) - K, 0).sum()
            if keep is not None:
                x_trace = keep
        wall = time.perf_counter() - start
        cycles = math.ceil(M / NUM_LANES) * n + 10
        return finish_result(self, params, M, M, total / M, cycles, self.clock_hz, wall,
                             x_trace if trace else None)

    def close(self):
        pass


def make_fpga():
    if os.environ.get("FPGA_BACKEND", "vivado").lower().startswith("emu"):
        return EmulatedFpga()
    return FpgaPricer()