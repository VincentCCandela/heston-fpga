"""
fpga_signals.py - the trading GUI's link to the signals engine on the FPGA.

Two links, picked with FPGA_LINK:
  jtag (default)  Vivado's "JTAG to AXI Master" block reads and writes the
                  signals_axi registers through the JTAG cable. Vivado runs in
                  Tcl mode in the background, like your other FPGA windows.
                  Needs only the JTAG cable. A few ms per call, so calls are
                  sent in batches.
  uart            through the ARM program (fw/main.c), described below. Needs a
                  real serial connection to the Zynq's UART.

Built on the live-quote link in fpga_quote.py: same UART (find_port() knows the
HamGeek's FT4232H layout), same 921600 baud, same low-latency mode. The
trading window's frames start with 0xB5-0xB7, so they never collide with the
live-quote packets (0xA5): one ARM program (fw/main.c + signals_bridge.c)
answers both windows.

connect() pings the board. If it doesn't answer (or only your quote-only
program answers), it loads the combined bitstream + ARM program through xsdb,
then pings again.
FpgaMirror runs in the background: the GUI queues every call it makes to an
hft_signals function, the mirror sends the same call to the board, and
compares the board's answer with Python's.

Settings (environment variables, all optional):
  FPGA_LINK      "jtag" (default) or "uart"
  FPGA_AXI_BASE  signals_axi's address as jtag_axi_0 sees it (Vivado's Address
                 Editor, under jtag_axi_0), default 0x40000000
  FPGA_LTX       debug probes file (.ltx) from the Vivado run, if Vivado asks for one
  VIVADO         path to vivado (default: search PATH and the usual install folders)
  FPGA_PORT      serial port, e.g. /dev/ttyUSB2 or COM5 (default: fpga_quote.find_port())
  FPGA_LOAD_SCRIPT  loader to run if the board doesn't answer (default: run_board.sh
                 next to this file)
  XSDB           path to xsdb (default: search PATH and the usual install folders)
  FPGA_BACKEND   "emulate" runs a Python copy of the board instead (no hardware)
"""
import glob
import os
import queue
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import zipfile

import fpga_quote                    # your live-quote link: port detection, low latency, PING

HERE = os.path.dirname(os.path.abspath(__file__))
BAUD = fpga_quote.BAUD_RATE          # 921600, same as fw/main.c
SIG_CMD, SIG_CFG, SIG_PING, SIG_REPLY = 0xB5, 0xB6, 0xB7, 0x5B   # signals_bridge.c

# opcodes (signals_core.v)
QUOTE, TRADE, TICK, FLOW_CLR, PAIR, ETF_W, ETF, OPT, KD, CHK, CLEAR = 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 15
OP_NAMES = {QUOTE: "quote", TRADE: "trade", TICK: "tick", PAIR: "pair", ETF: "etf", CHK: "chain"}

# config registers (signals_axi.v)
T_Q16, FLOW_TH, BETA, ZIN2, ZOUT2, ETF_DIV = 0x40, 0x44, 0x48, 0x4C, 0x50, 0x54
CASH_LO, TH_LO = 0x58, 0x60          # 64-bit: low word here, high word at +4
GS2, CLOG, QMAX, AS_Q, AS_TAU, TOL = 0x68, 0x6C, 0x70, 0x74, 0x78, 0x7C

M32 = 0xFFFFFFFF


def _s32(x):
    return x - (1 << 32) if x & 0x80000000 else x


def _s64(lo, hi):
    v = lo | hi << 32
    return v - (1 << 64) if v >> 63 else v


def decode(op, w):
    """Result words from the board -> the same numbers the Python functions return."""
    if op == QUOTE:          # obi (imb, micro, lean) + as_quote (bid, ask, bid_ok, ask_ok), changed
        return [_s32(w[0]), _s64(w[1], w[2]), _s32(w[3]), _s32(w[4]), _s32(w[5]),
                w[6] & 1, w[6] >> 1 & 1, w[6] >> 2 & 1]
    if op in (TRADE, TICK):  # trade_flow: flow, up, down
        return [_s64(w[0], w[1]), w[2] & 1, w[2] >> 1 & 1]
    if op == PAIR:           # pairs_z: d, var, short, long, flat
        var = w[2] | w[3] << 32 | w[4] << 64
        var = var - (1 << 96) if var >> 95 else var
        return [_s64(w[0], w[1]), var, w[5] & 1, w[5] >> 1 & 1, w[5] >> 2 & 1]
    if op == ETF:            # etf_arb: basis, buy, sell
        return [_s64(w[0], w[1]), w[2] & 1, w[2] >> 1 & 1]
    if op == CHK:            # chain_check: parity, strike order, butterfly masks
        return [w[0] & 0xFF, w[0] >> 8 & 0xFF, w[1] & 0xFF]
    return []


# --------------------------------------------------------------------------- #
# Serial link to signals_app.c
# --------------------------------------------------------------------------- #
class SerialBoard:
    """Opens the port through fpga_quote.SerialTransport, so it gets the same
    settings as the Live Quotes window, including FTDI low-latency mode
    (without it every reply waits up to 16 ms in the USB chip)."""

    def __init__(self, port=None, baud=BAUD, timeout=1.0):
        self.transport = fpga_quote.SerialTransport(port, baud, timeout)
        self.ser = self.transport.ser
        self.port = self.transport.label
        self.name = f"{self.port} @ {baud}"

    def _read(self, n):
        data = self.ser.read(n)
        if len(data) != n:
            raise TimeoutError(f"board stopped answering on {self.port}")
        return data

    def ping(self):
        """True if the signals bridge answers (combined program running)."""
        self.ser.reset_input_buffer()
        self.ser.write(bytes([SIG_PING]))
        data = self.ser.read(9)
        return len(data) == 9 and data[0] == SIG_PING

    def quote_program_running(self):
        """True if your live-quote program answers its own PING (0xA5 packet)."""
        self.ser.reset_input_buffer()
        try:
            self.ser.write(fpga_quote.make_packet(fpga_quote.PING, 0))
            ptype, value, _ = fpga_quote.parse_reply(self.ser.read(11))
            return ptype == fpga_quote.PING and value == fpga_quote.BOARD_ID
        except Exception:
            return False

    def config(self, addr, value):
        self.ser.write(struct.pack("<BBI", SIG_CFG, addr, value & M32))

    def command(self, op, args=()):
        a = (list(args) + [0, 0, 0, 0])[:4]
        self.ser.write(struct.pack("<BB4I", SIG_CMD, op, *(x & M32 for x in a)))
        head = self._read(5)
        if head[0] != SIG_REPLY or head[1] != op:
            raise IOError(f"bad reply {head.hex()} to op {op}")
        cycles, n = head[2] | head[3] << 8, head[4]
        words = list(struct.unpack(f"<{n}I", self._read(4 * n))) if n else []
        return cycles, words

    def close(self):
        self.transport.close()


def find_board(port=None):
    """Open the board's UART (fpga_quote.find_port() unless `port` is given) and
    ping it. Returns (board or None, what's running: "signals", "quote", "nothing")."""
    try:
        b = SerialBoard(port, timeout=0.3)
    except fpga_quote.QuoteError as e:
        raise RuntimeError(str(e))
    try:
        if b.ping():
            b.ser.timeout = 1.0
            return b, "signals"
        running = "quote" if b.quote_program_running() else "nothing"
    except Exception:
        running = "nothing"
    b.close()
    return None, running


# --------------------------------------------------------------------------- #
# Loading the board
# --------------------------------------------------------------------------- #
def find_xsdb():
    if os.environ.get("XSDB"):
        return os.environ["XSDB"]
    for name in ("xsdb", "xsdb.bat"):
        if shutil.which(name):
            return shutil.which(name)
    home = os.path.expanduser("~")
    patterns = [f"{home}/*/Vitis/bin/xsdb", f"{home}/*/Vivado/bin/xsdb",
                "/tools/Xilinx/*/Vitis/bin/xsdb", "/tools/Xilinx/Vitis/*/bin/xsdb",
                "/opt/Xilinx/*/Vitis/bin/xsdb", "/opt/Xilinx/Vitis/*/bin/xsdb",
                "C:/Xilinx/*/Vitis/bin/xsdb.bat", "C:/Xilinx/Vitis/*/bin/xsdb.bat",
                "C:/AMDDesignTools/*/Vitis/bin/xsdb.bat"]
    for pat in patterns:
        hits = sorted(glob.glob(pat))
        if hits:
            return hits[-1]                    # newest version
    raise RuntimeError("xsdb not found: set XSDB to its full path")


def load_script():
    """Your run_board.sh (next to this file, or FPGA_LOAD_SCRIPT): the same loader
    you use by hand, so the GUI loads exactly what build_quote_app.py built."""
    path = os.environ.get("FPGA_LOAD_SCRIPT", os.path.join(HERE, "run_board.sh"))
    return path if os.path.exists(path) else None


def board_files():
    """Fallback when there's no run_board.sh: an .xsa and .elf to load with xsdb.
    FPGA_XSA / FPGA_ELF, or the build_quote_app.py layout next to this file."""
    candidates = [
        (os.environ.get("FPGA_XSA"), os.environ.get("FPGA_ELF")),
        (os.path.join(HERE, "signals", "signals.xsa"),
         os.path.join(HERE, "vitis_ws", "quote_app", "build", "quote_app.elf")),
        (os.path.join(HERE, "fpga", "vivado", "signals.xsa"),
         os.path.join(HERE, "fpga", "vitis", "signals_app", "build", "signals_app.elf")),
    ]
    for xsa, elf in candidates:
        if xsa and elf and os.path.exists(xsa) and os.path.exists(elf):
            return xsa, elf
    raise RuntimeError("no run_board.sh next to fpga_signals.py and no built .xsa/.elf found: "
                       "load the board with run_board.sh, or set FPGA_LOAD_SCRIPT")


LOAD_TCL = """connect
targets -set -nocase -filter {{name =~ "APU*"}}
rst -system
after 1000
targets -set -nocase -filter {{name =~ "xc7z*"}}
fpga -file {{{bit}}}
targets -set -nocase -filter {{name =~ "APU*"}}
source {{{ps7}}}
ps7_init
ps7_post_config
targets -set -nocase -filter {{name =~ "*A9*#0"}}
dow {{{elf}}}
con
after 500
disconnect
exit
"""


def _check(r, what):
    out = (r.stdout + r.stderr).strip()
    if r.returncode != 0 or "error" in out.lower():
        tail = out.splitlines()[-3:] if out else []
        hint = (" Is another program (Vivado, Vitis, another FPGA window) holding the JTAG cable?"
                if "target" in out.lower() else "")
        raise RuntimeError(f"{what} failed: " + " | ".join(tail) + hint)


def load_board(log=print):
    """Program the bitstream and start the ARM program. Uses your run_board.sh
    when it's there; xsdb is put on its PATH, so no `source settings64.sh` needed."""
    xsdb = find_xsdb()
    env = dict(os.environ, PATH=os.path.dirname(xsdb) + os.pathsep + os.environ.get("PATH", ""))
    script = load_script()
    if script:
        log(f"FPGA: loading the board with {os.path.basename(script)}...")
        r = subprocess.run(["bash", script], capture_output=True, text=True, timeout=240,
                           cwd=os.path.dirname(script), env=env)
        _check(r, os.path.basename(script))
        return
    xsa, elf = board_files()
    tmp = tempfile.mkdtemp(prefix="signals_")
    with zipfile.ZipFile(xsa) as z:                  # the .xsa is a zip
        names = z.namelist()
        bit = next(n for n in names if n.endswith(".bit"))
        ps7 = next(n for n in names if n.endswith("ps7_init.tcl"))
        z.extract(bit, tmp)
        z.extract(ps7, tmp)
    tcl = os.path.join(tmp, "load.tcl")
    with open(tcl, "w") as f:
        f.write(LOAD_TCL.format(bit=os.path.join(tmp, bit).replace("\\", "/"),
                                ps7=os.path.join(tmp, ps7).replace("\\", "/"),
                                elf=elf.replace("\\", "/")))
    log("FPGA: loading the board (bitstream + ARM program)...")
    r = subprocess.run([xsdb, tcl], capture_output=True, text=True, timeout=240, env=env)
    _check(r, "xsdb")


# --------------------------------------------------------------------------- #
# JTAG link: Vivado Tcl -> JTAG to AXI Master -> signals_axi
# --------------------------------------------------------------------------- #
def find_vivado():
    if os.environ.get("VIVADO"):
        return os.environ["VIVADO"]
    for name in ("vivado", "vivado.bat"):
        if shutil.which(name):
            return shutil.which(name)
    home = os.path.expanduser("~")
    for pat in (f"{home}/*/Vivado/bin/vivado", "/tools/Xilinx/*/Vivado/bin/vivado",
                "/tools/Xilinx/Vivado/*/bin/vivado", "/opt/Xilinx/*/Vivado/bin/vivado",
                "C:/Xilinx/*/Vivado/bin/vivado.bat", "C:/Xilinx/Vivado/*/bin/vivado.bat",
                "C:/AMDDesignTools/*/Vivado/bin/vivado.bat"):
        hits = sorted(glob.glob(pat))
        if hits:
            return hits[-1]
    raise RuntimeError("vivado not found: set VIVADO to its full path")


# Tcl procs loaded once into the background Vivado.
JTAG_PROCS = r"""
proc sig_open {ltx} {
    if {[catch {
        catch {open_hw_manager}
        if {[catch {connect_hw_server -url localhost:3121}]} { connect_hw_server }
        open_hw_target
        set dev [lindex [get_hw_devices xc7z*] 0]
        current_hw_device $dev
        if {$ltx ne ""} {
            set_property PROBES.FILE $ltx $dev
            set_property FULL_PROBES.FILE $ltx $dev
        }
        refresh_hw_device $dev
    } msg]} { puts "@@E [string map {"\n" " "} $msg]" }
    puts "@@N [llength [get_hw_axis -quiet]]"
}
proc sig_close {} {
    catch {close_hw_target}
    catch {disconnect_hw_server}
}
"""

# result registers per opcode: (first address, number of words), see signals_axi.v
RESULT_REGS = {QUOTE: (0x80, 7), TRADE: (0x9C, 3), TICK: (0x9C, 3), PAIR: (0xA8, 6),
               ETF: (0xC0, 3), CHK: (0xCC, 3)}


class JtagBoard:
    """signals_axi over JTAG. Every call becomes AXI transactions; a whole batch
    of calls goes to Vivado as one Tcl script and one run_hw_axi."""

    def __init__(self, log=print):
        self.log = log
        self.base = int(os.environ.get("FPGA_AXI_BASE", "0x40000000"), 16)
        self.ltx = os.environ.get("FPGA_LTX", "")
        self.name = f"JTAG to AXI @ {self.base:#010x}"
        self.wr_high_first = True        # burst data order in create_hw_axi_txn (checked in ping)
        self.rd_high_first = True        # ... and in a read's DATA property
        self.p = subprocess.Popen([find_vivado(), "-mode", "tcl", "-nojournal", "-nolog", "-notrace"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, bufsize=1)
        self.lines = queue.Queue()
        self.tail = []
        threading.Thread(target=self._reader, daemon=True).start()
        self.tcl(JTAG_PROCS, timeout=180)                     # also waits for Vivado to start

    def _reader(self):
        for line in self.p.stdout:
            self.lines.put(line.rstrip("\n"))
        self.lines.put(None)

    def tcl(self, script, timeout=120):
        """Run Tcl, return the "@@..." lines it printed (without the @@)."""
        self.p.stdin.write(script + '\nputs "@@DONE"\n')
        self.p.stdin.flush()
        out, end = [], time.monotonic() + timeout
        while True:
            try:
                line = self.lines.get(timeout=max(0.1, end - time.monotonic()))
            except queue.Empty:
                raise TimeoutError("Vivado didn't answer")
            if line is None:
                raise RuntimeError("Vivado exited: " + " | ".join(self.tail[-3:]))
            self.tail = (self.tail + [line])[-20:]
            k = line.find("@@")                               # prompts may come first
            if k < 0:
                continue
            msg = line[k + 2:].strip()
            if msg == "DONE":
                return out
            out.append(msg)

    def open(self):
        """Connect to the board; True if a JTAG-to-AXI core is there."""
        res = self.tcl("sig_open {%s}" % self.ltx.replace("\\", "/"), timeout=120)
        errs = [m[2:] for m in res if m.startswith("E ")]
        n = next((int(m.split()[1]) for m in res if m.startswith("N ")), 0)
        if errs and not n:
            self.log("FPGA: " + errs[0][:200])
        return n > 0

    def close_target(self):
        self.tcl("sig_close")

    # ---- building a batch ----
    def _hex(self, words, high_first):
        ws = list(reversed(words)) if high_first else list(words)
        return "_".join(f"{w & M32:08x}" for w in ws)

    def _words(self, data, n):
        h = "".join(c for c in data if c in "0123456789abcdefABCDEF")
        ws = [int(h[i:i + 8], 16) for i in range(0, len(h), 8)]
        if len(ws) != n:
            raise IOError(f"AXI read returned {data!r}, expected {n} words")
        return list(reversed(ws)) if self.rd_high_first else ws

    def _script(self, ops):
        """ops: ("w", addr, [words]) or ("r", addr, n). Returns (tcl, read names)."""
        lines = ["catch {delete_hw_axi_txn [get_hw_axi_txns -quiet]}",
                 "set ax [lindex [get_hw_axis] 0]", "set T {}"]
        reads = []
        for k, op in enumerate(ops):
            name = f"t{k:05d}"                               # names sort in run order
            if op[0] == "w":
                lines.append(f"create_hw_axi_txn -force {name} $ax -type write "
                             f"-address {op[1]:08x} -len {len(op[2])} "
                             f"-data {self._hex(op[2], self.wr_high_first)}")
            else:
                lines.append(f"create_hw_axi_txn -force {name} $ax -type read "
                             f"-address {op[1]:08x} -len {op[2]}")
                reads.append((name, op[2]))
            lines.append(f"lappend T {name}")
        lines.append("run_hw_axi -quiet $T")
        for name, _ in reads:
            lines.append(f'puts "@@R {name} [get_property DATA [get_hw_axi_txns {name}]]"')
        body = "\n".join(lines)
        return ('if {[catch {\n' + body + '\n} msg]} '
                '{puts "@@E [string map {"\\n" " "} $msg]"}'), reads

    def _run(self, ops):
        tcl, reads = self._script(ops)
        res = self.tcl(tcl, timeout=300)
        errs = [m[2:] for m in res if m.startswith("E ")]
        if errs:
            raise IOError("Vivado: " + errs[0][:300])
        data = {}
        for m in res:
            if m.startswith("R "):
                _, name, *rest = m.split(" ", 2)
                data[name] = rest[0] if rest else ""
        return [self._words(data.get(name, ""), n) for name, n in reads]

    # ---- the board interface ----
    def ping(self):
        """Check the AXI path and work out Vivado's burst data order."""
        b = self.base
        pat = [0x11111111, 0x22222222, 0x33333333, 0x44444444]
        r_single, r_burst = self._run([("w", b + 0x04, pat), ("r", b + 0x04, 1), ("r", b + 0x04, 4)])
        a0 = r_single[0]
        if a0 not in (pat[0], pat[3]):
            raise IOError(f"signals_axi didn't hold what was written (read {a0:#x}): "
                          "check FPGA_AXI_BASE against the Address Editor (jtag_axi_0)")
        self.wr_high_first = (a0 == pat[0])
        # r_burst came back assuming high-first; the true A0 must come out first
        if r_burst[0] != a0:
            self.rd_high_first = not self.rd_high_first
        return True

    def run_batch(self, items):
        """items: ("cfg", addr, value) / ("cmd", op, args). Returns, for each cmd,
        (cycles, words, status)."""
        b, ops, plan = self.base, [], []
        for it in items:
            if it[0] == "cfg":
                ops.append(("w", b + it[1], [it[2]]))
                continue
            op, args = it[1], (list(it[2]) + [0, 0, 0, 0])[:4]
            ops.append(("w", b + 0x04, args))
            ops.append(("w", b + 0x00, [op]))
            ops.append(("r", b + 0x00, 6))                    # STATUS, A0-A3, CYCLES
            reg = RESULT_REGS.get(op)
            if reg:
                ops.append(("r", b + reg[0], reg[1]))
            plan.append(reg is not None)
        if not ops:
            return []
        reads = iter(self._run(ops))
        out = []
        for has_result in plan:
            st = next(reads)
            words = next(reads) if has_result else []
            out.append((st[5] & 0xFFFF, words, st[0]))
        return out

    def config(self, addr, value):
        self.run_batch([("cfg", addr, value)])

    def command(self, op, args=()):
        cycles, words, _ = self.run_batch([("cmd", op, args)])[0]
        return cycles, words

    def close(self):
        try:
            self.tcl("sig_close", timeout=20)
            self.p.stdin.write("exit\n")
            self.p.stdin.flush()
            self.p.wait(timeout=20)
        except Exception:
            self.p.kill()


def connect_jtag(log=print):
    log("FPGA: starting Vivado for the JTAG link (about 20 s)...")
    board = JtagBoard(log)
    try:
        if not board.open():
            log("FPGA: no JTAG-to-AXI block on the board; loading it with run_board.sh...")
            board.close_target()
            load_board(log)
            if not board.open():
                raise RuntimeError("still no JTAG-to-AXI block after loading: is jtag_axi_0 in the "
                                   "bitstream run_board.sh loads (vitis_ws/hw/*.bit)?")
        board.ping()
        return board
    except Exception:
        board.close()
        raise


def connect(log=print):
    """Return a link to the board, loading it first if nothing answers."""
    if os.environ.get("FPGA_BACKEND") == "emulate":
        return EmulatedBoard()
    if os.environ.get("FPGA_LINK", "jtag").lower() != "uart":
        return connect_jtag(log)
    port = os.environ.get("FPGA_PORT") or None
    log("FPGA: looking for the board...")
    board, running = find_board(port)
    if board:
        return board
    log({"quote": "FPGA: the board is running the quote-only program; loading the combined one...",
         "nothing": "FPGA: no answer from the board; loading it..."}[running])
    load_board(log)
    for _ in range(5):                               # the ARM program needs a moment
        time.sleep(1.0)
        board, running = find_board(port)
        if board:
            return board
    raise RuntimeError("board loaded but the trading-window bridge doesn't answer "
                       f"({'only the quote program does' if running == 'quote' else 'nothing does'}). "
                       "Check that fw/main.c calls signals_handle(), or set FPGA_PORT.")


# --------------------------------------------------------------------------- #
# Python copy of the board (FPGA_BACKEND=emulate): same commands, same replies
# --------------------------------------------------------------------------- #
class EmulatedBoard:
    name = "emulated board"
    CYCLES = {QUOTE: 9, TRADE: 3, TICK: 3, PAIR: 6, ETF: 4, CHK: 4}

    def __init__(self):
        from hft_signals import as_quote, chain_check, etf_arb, obi, pairs_z, trade_flow
        self.f = dict(obi=obi, as_quote=as_quote, trade_flow=trade_flow, pairs_z=pairs_z,
                      etf_arb=etf_arb, chain_check=chain_check)
        self.reg = {T_Q16: 19661, FLOW_TH: 2000, BETA: 65536, ZIN2: 1024, ZOUT2: 64,
                    ETF_DIV: 1000, CASH_LO: 0, CASH_LO + 4: 0, TH_LO: 0, TH_LO + 4: 0,
                    GS2: 671089, CLOG: 340, QMAX: 5, AS_Q: 0, AS_TAU: 60, TOL: 25}
        self._clear()

    def _clear(self):
        self.last = None
        self.flow = {"b": [0] * 16, "head": 0, "flow": 0}
        self.pair = {"mean": 0, "var": 0, "seeded": False}
        self.etf = {"w": [0] * 16, "mid": [0] * 16, "nav": 0, "etf": 0}
        self.C, self.P, self.KD = [0] * 8, [0] * 8, [0] * 8

    def ping(self):
        return True

    def config(self, addr, value):
        self.reg[addr] = value & M32

    def command(self, op, args=()):
        a = (list(args) + [0, 0, 0, 0])[:4]
        r, f, s = self.reg, self.f, _s32
        r64 = lambda lo: _s64(r[lo], r[lo + 4])
        if op == CLEAR:
            self._clear()
        elif op == FLOW_CLR:
            self.flow = {"b": [0] * 16, "head": 0, "flow": 0}
        elif op == ETF_W:
            self.etf["w"][a[0] & 15] = a[1]
        elif op == OPT:
            self.C[a[0] & 7], self.P[a[0] & 7] = s(a[1] & M32), s(a[2] & M32)
        elif op == KD:
            self.KD[a[0] & 7] = s(a[1] & M32)
        res = None
        if op == QUOTE:
            imb, micro, lean = f["obi"](*a, s(r[T_Q16]))
            q, ch = f["as_quote"](micro, s(r[AS_Q]), r[AS_TAU], self.last, s(r[GS2]), s(r[CLOG]), s(r[QMAX]))
            if ch:
                self.last = q
            res = [imb, micro, lean, *q, ch]
        elif op in (TRADE, TICK):
            res = f["trade_flow"](self.flow, op == TICK, op == TRADE, a[0] if op == TRADE else 0,
                                  bool(a[1] & 1) if op == TRADE else False, s(r[FLOW_TH]))
        elif op == PAIR:
            d, sh, lo, fl = f["pairs_z"](self.pair, a[0], a[1], s(r[BETA]), 6, s(r[ZIN2]), s(r[ZOUT2]))
            res = [d, self.pair["var"], sh, lo, fl]
        elif op == ETF:
            res = f["etf_arb"](self.etf, bool(a[0] & 1), a[1] & 15, a[2], s(r[ETF_DIV]),
                               r64(CASH_LO), r64(TH_LO))
        elif op == CHK:
            res = f["chain_check"](s(a[0] & M32), self.C, self.P, self.KD, s(r[TOL]))
        return self.CYCLES.get(op, 1), self._encode(op, [int(x) for x in res] if res else [])

    @staticmethod
    def _encode(op, v):
        """Numbers -> the register words the real board would send."""
        if op == QUOTE:
            return [v[0] & M32, v[1] & M32, (v[1] >> 32) & M32, v[2] & M32, v[3] & M32, v[4] & M32,
                    v[5] | v[6] << 1 | v[7] << 2]
        if op in (TRADE, TICK, ETF):
            return [v[0] & M32, (v[0] >> 32) & M32, v[1] | v[2] << 1]
        if op == PAIR:
            return [v[0] & M32, (v[0] >> 32) & M32, v[1] & M32, (v[1] >> 32) & M32,
                    (v[1] >> 64) & M32, v[2] | v[3] << 1 | v[4] << 2]
        if op == CHK:
            return [v[0] | v[1] << 8, v[2], 0]
        return []

    def close(self):
        pass


# --------------------------------------------------------------------------- #
# Background mirror: send every queued call, compare with Python
# --------------------------------------------------------------------------- #
class FpgaMirror:
    def __init__(self, board):
        self.board = board
        self.q = queue.Queue()
        self.running = True
        self.lock = threading.Lock()
        self.stats = {}           # op -> [count, mismatches, min cycles, max cycles]
        self.first_mismatch = ""
        self.link_s = 0.0         # total round-trip time
        self.sent = 0
        self.error = ""
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    # ---- called by the GUI (any thread, in the order the Python calls happened) ----
    def config(self, addr, value):
        self.q.put(("cfg", addr, value, None))

    def config64(self, lo_addr, value):
        self.q.put(("cfg", lo_addr, value & M32, None))
        self.q.put(("cfg", lo_addr + 4, (value >> 32) & M32, None))

    def command(self, op, args=(), expect=None):
        """expect: the Python function's result (a flat list of numbers), or None to skip the check."""
        self.q.put(("cmd", op, tuple(args), None if expect is None else [int(x) for x in expect]))

    def stop(self):
        self.running = False
        self.q.put(None)

    # ---- worker ----
    BATCH = 64                    # calls per Vivado round trip on the JTAG link

    def _record(self, op, expect, cycles, words, dt):
        with self.lock:
            self.sent += 1
            self.link_s += dt
            if expect is not None and op in OP_NAMES:
                got = decode(op, words)
                s = self.stats.setdefault(op, [0, 0, cycles, cycles])
                s[0] += 1
                s[2], s[3] = min(s[2], cycles), max(s[3], cycles)
                if got != expect:
                    s[1] += 1
                    if not self.first_mismatch:
                        self.first_mismatch = f"{OP_NAMES[op]}: board {got} vs Python {expect}"

    def _run(self):
        try:
            batched = hasattr(self.board, "run_batch")
            while self.running:
                item = self.q.get()
                if item is None:
                    break
                if batched:                                   # JTAG: many calls per round trip
                    items = [item]
                    while len(items) < self.BATCH:
                        try:
                            nxt = self.q.get_nowait()
                        except queue.Empty:
                            break
                        if nxt is None:
                            self.running = False
                            break
                        items.append(nxt)
                    t0 = time.perf_counter()
                    results = self.board.run_batch([(k, a, b) for k, a, b, _ in items])
                    cmds = [(a, e) for k, a, b, e in items if k == "cmd"]
                    dt = (time.perf_counter() - t0) / max(1, len(cmds))
                    for (op, expect), (cycles, words, _) in zip(cmds, results):
                        self._record(op, expect, cycles, words, dt)
                    continue
                kind, a, b, expect = item
                if kind == "cfg":
                    self.board.config(a, b)
                    continue
                t0 = time.perf_counter()
                cycles, words = self.board.command(a, b)
                self._record(a, expect, cycles, words, time.perf_counter() - t0)
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
        finally:
            try:
                self.board.close()
            except Exception:
                pass

    def summary(self):
        with self.lock:
            if self.error:
                return f"FPGA stopped: {self.error}"
            n = sum(s[0] for s in self.stats.values())
            bad = sum(s[1] for s in self.stats.values())
            parts = []
            for op, (cnt, mis, lo, hi) in sorted(self.stats.items()):
                lat = f"{lo}" if lo == hi else f"{lo}-{hi}"
                parts.append(f"{OP_NAMES[op]} {cnt:,}{'' if not mis else f' ({mis} differ)'} @ {lat} clk")
            link = f"{self.link_s / self.sent * 1000:.2f} ms" if self.sent else "-"
            head = (f"FPGA ({self.board.name}): {n:,} checked, "
                    + ("all match" if not bad else f"{bad:,} DIFFER") +
                    f"  |  link {link} per call  |  queue {self.q.qsize():,}")
            text = head + ("\n" + "   ".join(parts) if parts else "")
            if self.first_mismatch:
                text += "\nfirst difference: " + self.first_mismatch
            return text