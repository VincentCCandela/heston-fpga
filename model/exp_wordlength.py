"""Which coefficient family limits accuracy?  Float solve with ONE family
quantised to its design format, difference against the unquantised float
solve; then all families together at the design widths and at 3, 6 and 9
bits fewer."""
import numpy as np
import adi_float as af
import fixed as fx
from grid import Grid
from exp_common import SETS, EXPIRIES_D
from adi_fixed import block_exponent

g = Grid()
T = np.array(EXPIRIES_D) / 365.0
sched = af.schedule_for(T)


def q(a, F, w):
    return fx.to_float(fx.to_fix(a, F, w=w), F)


def solve_q(p, which, d=0):
    """which in {none, grid, expl, thomas, pcr, all}; d = bits added to every design width"""
    gq = Grid()
    cw, tw, kw = fx.CW + d, fx.TW + d, fx.KW + d
    if which in ("grid", "all"):
        gq.l = q(g.l, fx.LF + d, cw); gq.r = q(g.r, fx.LF + d, cw)
        gq.gm = q(g.gm, fx.GF + d, cw); gq.gp = q(g.gp, fx.GF + d, cw)
    U = g.payoff(); snaps = []
    for seg in sched:
        e = block_exponent(seg.dt); sc = float(1 << e)
        ex = list(af.explicit_tables(g, p, seg.dt))
        xt = list(af.thomas_x_tables(g, seg.theta * seg.dt))
        vt = list(af.pcr_v_tables(g, p, seg.theta * seg.dt))
        if which in ("expl", "all"):
            Fs = (fx.VF, fx.EF, fx.EF, fx.MF, fx.MF)
            ex = [q(t * sc, F + d, cw) / sc for t, F in zip(ex, Fs)]
        if which in ("thomas", "all"):
            xt = [q(t, fx.TF + d, tw) for t in xt]
        if which in ("pcr", "all"):
            vt = [q(vt[0], fx.NF + d, kw)] + [q(t, fx.KF + d, kw) for t in vt[1:]]
        for _ in range(seg.nsteps):
            D0 = af.explicit(gq, U, ex)
            D2 = af.solve_v(g, af.solve_x(g, D0, xt), vt)
            Y = U + D2
            if seg.mode == "hv":
                E0 = -D2 + 0.5 * D0 + 0.5 * af.explicit(gq, Y, ex)
                U = Y + af.solve_v(g, af.solve_x(g, E0, xt), vt)
            else:
                U = Y
        snaps.append(U.copy())
    return snaps


if __name__ == "__main__":
    print("max |quantised - exact| over the grid and all 12 snapshots, coefficients only (data in float64)")
    print(f"design widths: explicit and grid {fx.CW} bits, Thomas {fx.TW}, PCR {fx.KW}")
    cols = ("grid", "expl", "thomas", "pcr", "all", "all -3b", "all -6b", "all -9b")
    print(f"{'set':9s} " + " ".join(f"{w:>9s}" for w in cols))
    for name, (pd, _) in SETS.items():
        p = af.Params(**pd)
        ref = solve_q(p, "none")
        row = []
        for which, d in (("grid", 0), ("expl", 0), ("thomas", 0), ("pcr", 0), ("all", 0), ("all", -3), ("all", -6), ("all", -9)):
            try:
                s = solve_q(p, which, d)
                row.append("%9.1e" % max(np.abs(a - b).max() for a, b in zip(s, ref)))
            except OverflowError:
                row.append("%9s" % "ovf")
        print(f"{name:9s} " + " ".join(row))
