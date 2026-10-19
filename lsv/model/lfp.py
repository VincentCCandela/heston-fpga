"""The LSV engine's LF processor (lsv/rtl/lsv_lfp.v): a small sequential machine that runs the Dupire unit's and
the combiner's arithmetic as straight-line programs, one operation a clock.

Both computations work row by row (256 rows, about 20 to 30 LF operations each) and run between the passes of a
step or under them; one adder, multiplier, divider and square root shared by every operation of a program take
a fraction of the area of a pipeline with one unit per operation.

Execution.  A program is a prologue (run once: per-run scalars such as the interpolation point or vbar), LOOP,
and a body run for the rows in groups of 32: each body instruction is issued for the 32 rows of the group, one
a clock, then the next instruction.  Every result is written back exactly C = 16 clocks after its issue, and the
same row's next instruction comes 32 clocks later, so a program never waits.  A body of n instructions takes
32 n clocks per group, 256 n per run, plus the prologue's 32 per instruction.

Operands (6 bits): 0..31 the row's registers v0..v31, 32..39 the scalars s0..s7 (the prologue's results),
40..43 the run's inputs in0..in3 (LF words from the engine), 44 the load port (the word read with this
instruction), 48..56 the constants (CONSTS).  Destinations: 0..31, 32..39 (a scalar: slot 0's result), 63
none.  Load ports name what the engine reads at the row's address; store ports what it writes there.

    run(prog, ports, ins) -> (stores, flag)     the interpreter: every operation as lsv/model/lfloat.py does it
    rom_words()                                   the program ROM (gen_rtl.py writes it for the RTL)
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence

import numpy as np

import lfloat as lfl
import lsv_fixed as fx

I64 = np.int64
R = 32                      # rows in flight (slots)
C = 16                      # clocks from an instruction's issue to its result's write-back

OPS = ["END", "LOOP", "ADD", "SUB", "MUL", "DIV", "SQRT", "MAX", "MIN", "MAXF", "MINF", "SC2", "MOV", "NORM", "NORMM"]
OP = {n: k for k, n in enumerate(OPS)}
LOADS = ["-", "WLO", "WHI", "W1LO", "W1HI", "W2LO", "W2HI", "XH", "NFIX", "S0", "S1", "TOT0", "TOT1", "EB", "SG",
         "R", "L", "GP", "GM", "SVA", "SVB", "SVR", "SVM", "SVS", "TJ", "P0", "P1", "P2", "P3", "EX", "SA", "SB"]
LD = {n: k for k, n in enumerate(LOADS)}
STORES = ["-", "SG", "E", "LR", "LL", "GP", "GM", "W", "W1", "W2", "SN", "PAY"]
ST = {n: k for k, n in enumerate(STORES)}
CONSTS = ["ONE", "ZERO", "EPS", "G_FLOOR", "LV_CAP", "LAM_MIN", "LAM_MAX", "EX_LO", "EX_HI"]
CONST_LF = dict(ONE=fx.ONE, ZERO=fx.LF_ZERO, EPS=fx.EPS, G_FLOOR=fx.G_FLOOR, LV_CAP=fx.LV_CAP, LAM_MIN=fx.LAM_MIN,
                LAM_MAX=fx.LAM_MAX, EX_LO=fx.EX_LO, EX_HI=fx.EX_HI)
PORT = 44
NONE = 63


def opnd(x) -> int:
    """'v3', 's1', 'in2', 'PORT', a constant's name -> the 6-bit operand code."""
    if isinstance(x, int):
        return x
    if x == "PORT":
        return PORT
    if x in CONSTS:
        return 48 + CONSTS.index(x)
    if x.startswith("in"):
        return 40 + int(x[2:])
    if x.startswith("s"):
        return 32 + int(x[1:])
    if x.startswith("v"):
        return int(x[1:])
    raise ValueError(x)


@dataclass
class Ins:
    op: int
    dst: int = NONE
    a: int = 0
    b: int = 0
    ld: int = 0
    st: int = 0
    imm: int = 0

    def word(self) -> int:
        """{op[39:35], dst[34:29], a[28:23], b[22:17], ld[16:12], st[11:8], imm[6:0]} (40 bits)."""
        return ((self.op << 35) | (self.dst << 29) | (self.a << 23) | (self.b << 17) | (self.ld << 12)
                | (self.st << 8) | (self.imm & 0x7F))


def I(op, dst=None, a=0, b=0, ld="-", st="-", imm=0) -> Ins:
    return Ins(OP[op], NONE if dst is None else opnd(dst), opnd(a), opnd(b), LD[ld], ST[st], imm)


# ---- the programs -------------------------------------------------------------------------------------------
# lsv_fixed.dupire, op for op: in0 = a0, in1 = da, in2 = 1 / (T_k - T_(k-1)); the load port NFIX gives the step n
DUPIRE = [
    I("NORM", "s0", ld="NFIX", imm=0),                  # n
    I("MUL", "s1", "s0", "in1"),                        # n da
    I("ADD", "s2", "in0", "s1"),                        # a = a0 + n da
    I("LOOP"),
    I("MOV", "v0", "PORT", ld="WLO"),
    I("MOV", "v1", "PORT", ld="W1LO"),
    I("MOV", "v2", "PORT", ld="W2LO"),
    I("SUB", "v3", "PORT", "v0", ld="WHI"),             # dW
    I("MUL", "v4", "s2", "v3"),
    I("ADD", "v4", "v0", "v4"),                         # w
    I("SUB", "v5", "PORT", "v1", ld="W1HI"),
    I("MUL", "v5", "s2", "v5"),
    I("ADD", "v5", "v1", "v5"),                         # w'
    I("SUB", "v6", "PORT", "v2", ld="W2HI"),
    I("MUL", "v6", "s2", "v6"),
    I("ADD", "v6", "v2", "v6"),                         # w''
    I("MUL", "v7", "v3", "in2"),                        # wT
    I("DIV", "v8", "v5", "v4"),                         # q = w' / w
    I("MUL", "v9", "PORT", "v8", ld="XH"),
    I("SUB", "v9", "ONE", "v9"),                        # u = 1 - (x/2) q
    I("MUL", "v10", "v9", "v9"),
    I("MUL", "v11", "v5", "v8"),
    I("SC2", "v11", "v11", imm=-2),
    I("SUB", "v10", "v10", "v11"),
    I("MUL", "v11", "v5", "v5"),
    I("SC2", "v11", "v11", imm=-4),
    I("SUB", "v10", "v10", "v11"),
    I("SC2", "v11", "v6", imm=-1),
    I("ADD", "v10", "v10", "v11"),                      # g
    I("MAX", "v10", "v10", "G_FLOOR"),
    I("MAX", "v11", "v7", "ZERO"),
    I("DIV", "v11", "v11", "v10"),
    I("MIN", "v11", "v11", "LV_CAP", st="SG"),          # sigma^2
    I("END"),
]

_CMB_HEAD = [
    I("NORM", "s0", ld="TOT1", imm=fx.SF),
    I("NORM", "s1", ld="TOT0", imm=fx.DF),
    I("DIV", "s2", "s0", "s1"),                         # vbar
    I("MUL", "s3", "EPS", "s2"),                        # ev = eps vbar
    I("LOOP"),
    I("NORMM", "v0", ld="S0", imm=fx.DF),               # s0 (and the row's mass flag)
    I("NORM", "v1", ld="S1", imm=fx.SF),                # s1
    I("ADD", "v1", "v1", "s3"),
    I("ADD", "v0", "v0", "EPS"),
    I("DIV", "v2", "v1", "v0", st="E"),                 # E
]
_CMB_TREND = [
    I("SUB", "v3", "v2", "PORT", ld="EB"),
    I("MUL", "v3", "in0", "v3"),
    I("ADD", "v3", "v2", "v3"),                         # E + f (E - E_back)
    I("MUL", "v4", "v2", "EX_LO"),
    I("MAX", "v3", "v3", "v4"),
    I("MUL", "v4", "v2", "EX_HI"),
    I("MIN", "v3", "v3", "v4", st="SN"),                # Em (a snapshot for a backward march, when the step keeps one)
]
_CMB_TAIL = [
    I("MAXF", "v5", "v5", "LAM_MIN"),                   # the clamps (flags where the row holds mass)
    I("MINF", "v5", "v5", "LAM_MAX"),
    I("SQRT", "v6", "v5"),                              # L
    I("MUL", "v7", "v5", "PORT", ld="R", st="LR"),
    I("MUL", "v7", "v5", "PORT", ld="L", st="LL"),
    I("MUL", "v7", "PORT", "v6", ld="GP", st="GP"),
    I("MUL", "v7", "PORT", "v6", ld="GM", st="GM"),
    I("END"),
]
# lsv_fixed.Leverage.combine: without the trend (f = 0) and with it (in0 = f); Em to the snapshot store
CMB = _CMB_HEAD + [I("MOV", "v3", "v2", st="SN"), I("DIV", "v5", "PORT", "v2", ld="SG")] + _CMB_TAIL
CMB_F = _CMB_HEAD + _CMB_TREND + [I("DIV", "v5", "PORT", "v3", ld="SG")] + _CMB_TAIL
# lsv_fixed.Leverage.unit: lam = in0 in every row (1, or 1/c with the variance scaled by c)
UNIT = [
    I("LOOP"),
    I("SQRT", "v0", "in0"),
    I("MUL", "v1", "in0", "PORT", ld="R", st="LR"),
    I("MUL", "v1", "in0", "PORT", ld="L", st="LL"),
    I("MUL", "v1", "PORT", "v0", ld="GP", st="GP"),
    I("MUL", "v1", "PORT", "v0", ld="GM", st="GM"),
    I("END"),
]
# lsv_fixed.Leverage.combine_B, the backward march's: E between the snapshots SA and SB (in0 = w0, in1 = dw: the
# step's place w = w0 + n dw), the leverage clamped without a flag, the row coefficients
CMB_B = [
    I("NORM", "s0", ld="NFIX", imm=0),                  # n
    I("MUL", "s1", "s0", "in1"),
    I("ADD", "s2", "in0", "s1"),                        # w
    I("LOOP"),
    I("MOV", "v0", "PORT", ld="SA"),
    I("SUB", "v1", "PORT", "v0", ld="SB"),
    I("MUL", "v1", "s2", "v1"),
    I("ADD", "v2", "v0", "v1"),                         # E
    I("DIV", "v5", "PORT", "v2", ld="SG"),
    I("MAX", "v5", "v5", "LAM_MIN"),
    I("MIN", "v5", "v5", "LAM_MAX"),
] + _CMB_TAIL[2:]
# lsv_fixed.payoff_row: the exercise value A_n + B_n e^x (in0 = A0, in1 = dA, in2 = B0, in3 = dB)
PAY = [
    I("NORM", "s0", ld="NFIX", imm=0),                  # n
    I("MUL", "s1", "s0", "in1"),
    I("ADD", "s2", "in0", "s1"),                        # A_n
    I("MUL", "s3", "s0", "in3"),
    I("ADD", "s4", "in2", "s3"),                        # B_n
    I("LOOP"),
    I("MUL", "v0", "s4", "PORT", ld="EX"),
    I("ADD", "v1", "s2", "v0", st="PAY"),
    I("END"),
]
# an expiry's smile at the rows: w, w', w'' = raw SVI (the ports SVA .. SVS: a, b, rho, m, sigma) plus the
# correction's cubic piece of the row (TJ: its knot, P0 .. P3: its coefficients), at x = 2 (x/2)
SMILE = [
    I("MOV", "s0", "PORT", ld="SVA"),
    I("MOV", "s1", "PORT", ld="SVB"),
    I("MOV", "s2", "PORT", ld="SVR"),
    I("MOV", "s3", "PORT", ld="SVM"),
    I("MOV", "s4", "PORT", ld="SVS"),
    I("MUL", "s5", "s4", "s4"),                         # sigma^2
    I("MUL", "s6", "s1", "s5"),                         # b sigma^2
    I("LOOP"),
    I("SC2", "v0", "PORT", ld="XH", imm=1),             # x
    I("SUB", "v1", "v0", "s3"),                         # y = x - m
    I("MUL", "v2", "v1", "v1"),
    I("ADD", "v2", "v2", "s5"),
    I("SQRT", "v2", "v2"),                              # d = sqrt(y^2 + sigma^2)
    I("MUL", "v3", "s2", "v1"),
    I("ADD", "v3", "v3", "v2"),
    I("MUL", "v3", "s1", "v3"),
    I("ADD", "v3", "s0", "v3"),                         # SVI: a + b (rho y + d)
    I("DIV", "v4", "v1", "v2"),
    I("ADD", "v4", "s2", "v4"),
    I("MUL", "v4", "s1", "v4"),                         # its slope: b (rho + y/d)
    I("MUL", "v5", "v2", "v2"),
    I("MUL", "v5", "v5", "v2"),
    I("DIV", "v5", "s6", "v5"),                         # its curvature: b sigma^2 / d^3
    I("SUB", "v6", "v0", "PORT", ld="TJ"),              # u = x - t_j
    I("MUL", "v7", "v6", "PORT", ld="P3"),              # p3 u
    I("ADD", "v8", "v7", "PORT", ld="P2"),
    I("MUL", "v8", "v8", "v6"),
    I("ADD", "v8", "v8", "PORT", ld="P1"),
    I("MUL", "v8", "v8", "v6"),
    I("ADD", "v8", "v8", "PORT", ld="P0"),              # the correction
    I("ADD", "v8", "v3", "v8", st="W"),                 # w
    I("SC2", "v9", "v7", imm=1),
    I("ADD", "v9", "v9", "v7"),                         # 3 p3 u
    I("SC2", "v10", "PORT", ld="P2", imm=1),            # 2 p2
    I("ADD", "v10", "v10", "v9"),
    I("MUL", "v10", "v10", "v6"),
    I("ADD", "v10", "v10", "PORT", ld="P1"),            # the correction's slope
    I("ADD", "v10", "v4", "v10", st="W1"),              # w'
    I("ADD", "v11", "PORT", "v9", ld="P2"),
    I("SC2", "v11", "v11", imm=1),                      # the correction's curvature: 2 p2 + 6 p3 u
    I("ADD", "v11", "v5", "v11", st="W2"),              # w''
    I("END"),
]
PROGRAMS = dict(DUPIRE=DUPIRE, CMB=CMB, CMB_F=CMB_F, UNIT=UNIT, SMILE=SMILE, CMB_B=CMB_B, PAY=PAY)

# ---- an expiry's smile as the host sends it: 256 words, address {expiry, w} --------------------------------
#   w 0..4 raw SVI a, b, rho, m, sigma;  5 the number of pieces n (<= 48);  8 + 5 j + 0..4 piece j: its knot t_j
#   and the cubic's coefficients p0 .. p3 at it (host float words; pieces ascending, the first one holding the
#   lowest row)
SMILE_WORDS = 256
MAX_PIECES = 48


def _host_words(v) -> np.ndarray:
    """lfloat.host_word(lfloat.from_float_host(v)) for an array of floats."""
    m, e = lfl.from_float_host(np.asarray(v, dtype=np.float64))
    m = np.asarray(m, dtype=I64) >> (lfl.MB - (lfl.HMW - 1))
    e = np.where(m != 0, np.asarray(e, dtype=I64) + (lfl.MB - (lfl.HMW - 1)), -128)
    return ((m & 0xFFFFFF) << 8) | (e & 0xFF)


def smile_words(sm, lo: float, hi: float) -> List[int]:
    """The 256 words of a smiles.Smile for rows in [lo, hi]: each piece's knot rounded to a host word, and its
    cubic re-centred there (exact in float64), then rounded."""
    P = sm.pieces(lo, hi)
    if len(P) > MAX_PIECES:
        raise ValueError(f"{len(P)} pieces: the engine holds {MAX_PIECES} per expiry")
    w = np.zeros(SMILE_WORDS, dtype=I64)
    w[:5] = _host_words(sm.svi)
    w[5] = len(P)
    t, p0, p1, p2, p3 = P.T
    tr = lfl.to_float(lfl.from_float_host(t))
    dl = tr - t                                         # Taylor shift to the rounded knot
    q = np.stack([tr, p0 + dl * (p1 + dl * (p2 + dl * p3)), p1 + dl * (2.0 * p2 + 3.0 * p3 * dl),
                  p2 + 3.0 * p3 * dl, p3], axis=1)
    w[8:8 + 5 * len(P)] = _host_words(q.reshape(-1))
    return [int(x) for x in w]


def gather(words: Sequence[int], xh) -> Dict[str, tuple]:
    """The engine's walk (lsv_engine.v): for each row, the last piece whose knot is at or below x = 2 (x/2)
    (LF comparison); its knot and coefficients as LF arrays."""
    W = lfl.from_host_word
    n = int(words[5])
    t = [W(words[8 + 5 * j]) for j in range(n)]
    out = {k: (np.zeros(256, dtype=I64), np.zeros(256, dtype=I64)) for k in ("TJ", "P0", "P1", "P2", "P3")}
    j = 0
    for i in range(256):
        x = (I64(xh[0][i]), I64(xh[1][i] + 1)) if xh[0][i] != 0 else (I64(0), I64(lfl.EZ))
        while j + 1 < n and not bool(lfl.lt(x, t[j + 1])):
            j += 1
        for k, name in enumerate(("TJ", "P0", "P1", "P2", "P3")):
            m, e = W(words[8 + 5 * j + k])
            out[name][0][i], out[name][1][i] = m, e
    return out


def gather_moves(words: Sequence[int], xh) -> int:
    """How often the engine's walk moves to a next piece (its clock count: lsv_gather.v)."""
    n = int(words[5])
    t = [lfl.from_host_word(words[8 + 5 * j]) for j in range(n)]
    j = 0
    for i in range(256):
        x = (I64(xh[0][i]), I64(xh[1][i] + 1)) if xh[0][i] != 0 else (I64(0), I64(lfl.EZ))
        while j + 1 < n and not bool(lfl.lt(x, t[j + 1])):
            j += 1
    return j


def smile_slices(words_by_expiry: Sequence[Sequence[int]], rom):
    """The slices the engine makes: the SMILE program for each expiry (lsv_fixed.SlicesLF)."""
    Ws, W1s, W2s = [], [], []
    for words in words_by_expiry:
        ports = gather(words, rom.xh)
        ports.update(XH=rom.xh)
        for k, name in enumerate(("SVA", "SVB", "SVR", "SVM", "SVS")):
            m, e = lfl.from_host_word(words[k])
            ports[name] = (np.full(256, m, dtype=I64), np.full(256, e, dtype=I64))
        st, _ = run(SMILE, ports, [fx.LF_ZERO] * 4)
        Ws.append(st["W"])
        W1s.append(st["W1"])
        W2s.append(st["W2"])
    return fx.SlicesLF(Ws, W1s, W2s)


def layout():
    """The ROM: the programs one after the other; returns (words, entry address of each)."""
    words, entry = [], {}
    for name, prog in PROGRAMS.items():
        entry[name] = len(words)
        words += [ins.word() for ins in prog]
    return words, entry


def clocks(name: str) -> int:
    """The processor's busy clocks for a run (lsv_lfp.v): 32 per prologue instruction, the LOOP word, then per
    group of 32 rows 32 per body instruction and the END word, then 18 to write the last results back."""
    prog = PROGRAMS[name]
    k = next(i for i, ins in enumerate(prog) if ins.op == OP["LOOP"])
    body = len(prog) - k - 2
    return R * k + 1 + 8 * (R * body + 1) + 18


# ---- the interpreter ------------------------------------------------------------------------------------------
def run(prog: Sequence[Ins], ports: Dict[str, object], ins: Sequence[tuple]):
    """Every row at once (numpy): ports maps a load port's name to its 256 LF words (a pair of arrays) or fixed
    words (one array); scalars (NFIX, TOT0, TOT1) to one value.  Returns the stores {name: LF pair} and the flag."""
    regs: Dict[int, tuple] = {}
    sc: Dict[int, tuple] = {}
    stores: Dict[str, tuple] = {}
    flag = False
    mass = np.zeros(256, dtype=bool)
    k_loop = next(i for i, x in enumerate(prog) if x.op == OP["LOOP"])

    def full(v, n):
        m, e = v
        return np.full(n, m, dtype=I64), np.full(n, e, dtype=I64)

    def get(code, port, n):
        if code < 32:
            return regs[code]
        if code < 40:
            return full(sc[code - 32], n)
        if code < 44:
            return full(ins[code - 40], n)
        if code == PORT:
            v = ports[LOADS[port]]
            return v if n == 256 else (np.array([v[0][0]]), np.array([v[1][0]]))
        return full(CONST_LF[CONSTS[code - 48]], n)

    for phase, part in (("pro", prog[:k_loop]), ("body", prog[k_loop + 1:])):
        n = 1 if phase == "pro" else 256
        for x in part:
            if x.op == OP["END"]:
                break
            name = OPS[x.op]
            if name in ("NORM", "NORMM"):
                raw = ports[LOADS[x.ld]]
                v = np.asarray(raw, dtype=object if isinstance(raw, int) else I64).reshape(-1)[:n] \
                    if n == 256 else np.array([int(np.asarray(raw).reshape(-1)[0])], dtype=object)
                if n == 1:
                    r = lfl.from_fix(int(v[0]), x.imm)
                    r = (np.array([r[0]], dtype=I64), np.array([r[1]], dtype=I64))
                else:
                    r = lfl.from_fix(np.asarray(v, dtype=I64), x.imm)
                if name == "NORMM":
                    mass = np.asarray(v, dtype=I64) > (1 << (fx.DF - 30))
            else:
                a = get(x.a, x.ld, n)
                b = get(x.b, x.ld, n) if name not in ("SQRT", "SC2", "MOV") else None
                if name == "ADD":
                    r = lfl.add(a, b)
                elif name == "SUB":
                    r = lfl.sub(a, b)
                elif name == "MUL":
                    r = lfl.mul(a, b)
                elif name == "DIV":
                    r = lfl.div(a, b)
                elif name == "SQRT":
                    r = lfl.sqrt(a)
                elif name in ("MAX", "MAXF"):
                    c = lfl.lt(a, b)
                    r = lfl.select(c, b, a)
                    if name == "MAXF":
                        flag |= bool(np.any(c & mass))
                elif name in ("MIN", "MINF"):
                    c = lfl.lt(b, a)
                    r = lfl.select(c, b, a)
                    if name == "MINF":
                        flag |= bool(np.any(c & mass))
                elif name == "SC2":
                    r = lfl.scale2(a, x.imm)
                elif name == "MOV":
                    r = a
                else:
                    raise ValueError(name)
            r = (np.asarray(r[0], dtype=I64).reshape(-1), np.asarray(r[1], dtype=I64).reshape(-1))
            if x.dst < 32:
                regs[x.dst] = r
            elif x.dst < 40:
                sc[x.dst - 32] = (I64(r[0][0]), I64(r[1][0]))
            if x.st:
                stores[STORES[x.st]] = r
    return stores, flag


def check(verbose: bool = True) -> bool:
    """The programs against lsv_fixed.dupire and Leverage.combine / unit on the saved surfaces."""
    import os
    import smiles
    here = os.path.dirname(os.path.abspath(__file__))
    ok = True
    rng = np.random.default_rng(3)
    for prof in ("fine", "coarse"):
        rom = fx.Rom.build(prof)
        g = rom.g
        surf = smiles.load(os.path.join(here, "..", "data", "surface_btc_2026-10-11.json"))
        sll = fx.SlicesLF.from_slices(surf.slices(g.x))
        H = lfl.from_float_host
        for k, frac, n in ((0, 0.3, 0), (0, 0.6, 7), (2, 0.1, 3), (len(surf.T) - 1, 0.9, 40)):
            Tlo = surf.T[k - 1] if k else 0.0
            a0, da, invdT = H(frac * 0.5), H(0.01), H(1.0 / (surf.T[k] - Tlo))
            aa = lfl.add(a0, lfl.mul(lfl.from_fix(I64(n), 0), da))
            want = fx.dupire(rom, sll, k, aa, invdT)
            z = (np.zeros(256, dtype=I64), np.full(256, lfl.EZ, dtype=I64))
            ports = dict(WLO=sll.W[k - 1] if k else z, WHI=sll.W[k], W1LO=sll.W1[k - 1] if k else z, W1HI=sll.W1[k],
                         W2LO=sll.W2[k - 1] if k else z, W2HI=sll.W2[k], XH=rom.xh, NFIX=n)
            got, _ = run(DUPIRE, ports, [a0, da, invdT, fx.LF_ZERO])
            good = np.array_equal(got["SG"][0], want[0]) and np.array_equal(got["SG"][1], want[1])
            ok &= good
            if verbose:
                print(f"  DUPIRE {prof} k={k} n={n}: {'=' if good else '!='} lsv_fixed.dupire")
        # the combiner: a density, E two steps back, sigma^2 of the surface
        X, V = np.meshgrid(g.x, g.v, indexing="ij")
        for wd, f in ((0.1, 0.0), (0.12, 0.25), (0.05, 0.5)):
            d = np.exp(-0.5 * (X / (wd * np.sqrt(0.2 + V))) ** 2 - 0.5 * ((V - 0.25) / 0.2) ** 2)
            d[np.abs(X) > 1.2] = 0.0
            m = np.floor(d / d.sum() * 2.0 ** fx.DF + 0.5).astype(I64)
            dp = fx.Datapath(rom)
            S0, S1 = dp.row_sums(m)
            lev = fx.Leverage(rom, 0)
            Eb = lfl.from_float(0.2 + 0.05 * rng.random(256))
            sig2 = fx.dupire(rom, sll, 2, H(0.4), H(365.0))
            fw = H(f) if f else fx.LF_ZERO
            sc = fx.Sat()
            co, E, Em = lev.combine(S0, S1, sig2, [Eb, Eb], fw, sc)
            ports = dict(S0=S0, S1=S1, TOT0=int(S0.sum()), TOT1=int(S1.sum()), EB=Eb, SG=sig2, R=rom.r, L=rom.l,
                         GP=rom.gp, GM=rom.gm)
            got, flag = run(CMB_F if f else CMB, ports, [fw, fx.LF_ZERO, fx.LF_ZERO, fx.LF_ZERO])
            good = all(np.array_equal(got[n_][0], w[0]) and np.array_equal(got[n_][1], w[1])
                       for n_, w in (("E", E), ("LR", co.lr), ("LL", co.ll), ("GP", co.gpL), ("GM", co.gmL),
                                     ("SN", Em)))
            good &= flag == (sc.lev > 0)
            ok &= good
            if verbose:
                print(f"  {'CMB_F' if f else 'CMB'} {prof} f={f}: {'=' if good else '!='} Leverage.combine "
                      f"(flag {int(flag)}, model {int(sc.lev > 0)})")
        # the smiles: the SMILE program from the host's words against the float64 surface
        words = [smile_words(sm, g.x[0], g.x[-1]) for sm in surf.smiles]
        sl = smile_slices(words, rom)
        ref = surf.slices(g.x)
        worst = max(float(np.abs(lfl.to_float(got_[n]) - want_[n]).max() / np.abs(want_[n]).max())
                    for got_, want_ in ((sl.W, ref.W), (sl.W1, ref.W1), (sl.W2, ref.W2)) for n in range(len(surf.T)))
        good = worst < 5e-7
        ok &= good
        if verbose:
            print(f"  SMILE {prof}: w, w', w'' of {len(surf.T)} expiries within {worst:.1e} of the float64 surface "
                  f"(relative to each slice's largest value)")
        for lu in (1.0, 0.1):
            lam_u = lfl.from_float_host(lu)
            un = fx.Leverage(rom, 0).unit(lam_u)
            got, _ = run(UNIT, dict(R=rom.r, L=rom.l, GP=rom.gp, GM=rom.gm), [lam_u] + [fx.LF_ZERO] * 3)
            good = all(np.array_equal(got[n_][0], w[0]) and np.array_equal(got[n_][1], w[1])
                       for n_, w in (("LR", un.lr), ("LL", un.ll), ("GP", un.gpL), ("GM", un.gmL)))
            ok &= good
            if verbose:
                print(f"  UNIT {prof} lam {lu}: {'=' if good else '!='} Leverage.unit")
        # the backward march's combiner and exercise value
        H = lfl.from_float_host
        Ea = lfl.from_float(0.2 + 0.05 * rng.random(256))
        Eb = lfl.from_float(0.2 + 0.05 * rng.random(256))
        sig2 = fx.dupire(rom, sll, 3, H(0.7), H(52.0))
        for n, w0, dw in ((0, 0.9, -0.1), (5, 0.95, -0.17), (3, 0.0, 0.0)):
            ww = lfl.add(H(w0), lfl.mul(lfl.from_fix(I64(n), 0), H(dw)))
            co = fx.Leverage(rom, 0).combine_B(Ea, Eb, ww, sig2)
            got, _ = run(CMB_B, dict(NFIX=n, SA=Ea, SB=Eb, SG=sig2, R=rom.r, L=rom.l, GP=rom.gp, GM=rom.gm),
                         [H(w0), H(dw), fx.LF_ZERO, fx.LF_ZERO])
            good = all(np.array_equal(got[n_][0], w[0]) and np.array_equal(got[n_][1], w[1])
                       for n_, w in (("LR", co.lr), ("LL", co.ll), ("GP", co.gpL), ("GM", co.gmL)))
            ok &= good
            if verbose:
                print(f"  CMB_B {prof} n={n}: {'=' if good else '!='} Leverage.combine_B")
        for n, A0, dA, B0, dB in ((0, 0.06, 0.0, -0.0625, 0.0), (7, 0.0631, -1e-6, -0.0626, 2e-7),
                                  (3, -0.0625, 1e-6, 0.0624, -3e-7)):
            want = fx.payoff_row(rom, H(A0), H(dA), H(B0), H(dB), n)
            got, _ = run(PAY, dict(NFIX=n, EX=rom.ex), [H(A0), H(dA), H(B0), H(dB)])
            v, _ = lfl.to_fix(got["PAY"], fx.DF, fx.DW)
            good = np.array_equal(v, want)
            ok &= good
            if verbose:
                print(f"  PAY {prof} n={n}: {'=' if good else '!='} lsv_fixed.payoff_row")
    return ok


if __name__ == "__main__":
    ok = check()
    words, entry = layout()
    print(f"ROM {len(words)} words, entries {entry}; clocks: " + ", ".join(f"{n} {clocks(n)}" for n in PROGRAMS))
    print("PASS" if ok else "FAIL")
