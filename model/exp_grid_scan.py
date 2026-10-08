import numpy as np
from grid import Grid, interp2
from adi_float import Params, schedule_for, solve
from exp_common import lattice, SETS, EXPIRIES_D

PTS = lattice()
T = np.array(EXPIRIES_D) / 365.0

def errs(g, steps=50, damping=2):
    sched = schedule_for(T, total_steps=steps, damping_steps=damping)
    out = {}
    for name, (pd, _) in SETS.items():
        taus, snaps = solve(g, Params(**pd), sched)
        e = []
        for (n, tau, v0, x, ref) in PTS:
            if n != name: continue
            k = int(np.argmin(abs(T - tau)))
            e.append((abs(interp2(g, snaps[k + 1], x, v0) - ref), tau * 365, v0, x))
        out[name] = e
    return out

def show(tag, g, steps=50, damping=2, detail=False):
    res = errs(g, steps, damping)
    s = " ".join(f"{k}:{max(v)[0]:.1e}/{np.sqrt(np.mean([q[0]**2 for q in v])):.1e}" for k, v in res.items())
    print(f"{tag:40s} {s}", flush=True)
    if detail:
        for k, v in res.items():
            print("   ", k, " worst:", ["%.1e@%dd,v0=%.2f,x=%+.2f" % q for q in sorted(v, reverse=True)[:4]])

if __name__ == "__main__":
    print("columns: max / rms price error per parameter set")
    show("base (xc=.10 vc=.10 vmax=8 xmax=3)", Grid(), detail=True)
    show("base, 400 steps", Grid(), 400)
    for xc in (0.05, 0.2, 0.3):
        show(f"x_conc={xc}", Grid(x_conc=xc))
    for vc in (0.05, 0.2):
        show(f"v_conc={vc}", Grid(v_conc=vc))
    for vm in (5.0, 12.0):
        show(f"v_max={vm}", Grid(v_max=vm))
    for xm in (2.0, 2.5, 4.0):
        show(f"x_max={xm}", Grid(x_max=xm))
    show("256x128, 200 steps", Grid(NX=256, NV=128), 200)
