"""Print the dynamic range of every quantity the datapath touches."""
import numpy as np
import adi_float as af
from grid import Grid
from exp_common import SETS, EXPIRIES_D

g = Grid(x_conc=0.15)
T = np.array(EXPIRIES_D) / 365.0
sched = af.schedule_for(T)
print("schedule (days):", [(round(s.dt*365,3), s.nsteps, s.mode) for s in sched])
print("grid weights: l,r max %.1f  gm,gp max %.1f  v*hm max %.2f" % (
    max(g.l.max(), g.r.max()), max(abs(g.gm).max(), g.gp.max()), (g.v*abs(g.hm)).max()))

R = {}
def rec(k, a):
    a = np.abs(np.asarray(a))
    R[k] = max(R.get(k, 0.0), float(a.max()))

EXTRA = {"extreme": (dict(kappa=10.0, theta=1.5, sigma=4.0, rho=-0.9), [])}
for name, (pd, _) in {**SETS, **EXTRA}.items():
    p = af.Params(**pd)
    U = g.payoff()
    for seg in sched:
        ex = af.explicit_tables(g, p, seg.dt)
        xt = af.thomas_x_tables(g, seg.theta*seg.dt)
        vt = af.pcr_v_tables(g, p, seg.theta*seg.dt)
        for k, t in zip(("vdt","Ea","Ec","Mm","Mp"), ex): rec(k, t)
        for k, t in zip(("P","Q","CP"), xt): rec(k, t)
        for k, t in zip(("N0","KC","K1","K2"), vt): rec(k, t)
        for _ in range(seg.nsteps):
            def expl(V):
                Dm = np.zeros_like(V); Dp = np.zeros_like(V)
                Dm[1:] = V[:-1]-V[1:]; Dp[:-1] = V[1:]-V[:-1]
                rec("dU_x", Dm); rec("dU_x", Dp)
                X = g.l[:,None]*Dm + g.r[:,None]*Dp; rec("X", X)
                G = g.gm[:,None]*Dm + g.gp[:,None]*Dp; rec("G", G)
                rec("dG", np.diff(G, axis=1)); rec("dU_v", np.diff(V, axis=1))
                return af.explicit(g, V, ex)
            def sx(D):
                P,Q,CP = xt
                F = np.zeros_like(D); f = np.zeros(g.NV)
                for i in range(g.NX):
                    f = P[i]*D[i] + Q[i]*f; F[i] = f
                rec("fwd", F)
                return af.solve_x(g, D, xt)
            def sv(D):
                N0,KC,K1,K2 = vt
                de = D*N0[None,:]; rec("pcr", de)
                for lev in range(KC.shape[0]):
                    s = 1<<lev
                    dm = np.zeros_like(de); dp = np.zeros_like(de)
                    dm[:, s:] = de[:, :-s]; dp[:, :-s] = de[:, s:]
                    de = KC[lev][None,:]*de + K1[lev][None,:]*dm + K2[lev][None,:]*dp
                    rec("pcr", de)
                return de
            D0 = expl(U); rec("D0", D0)
            D1 = sx(D0); rec("D1", D1)
            D2 = sv(D1); rec("D2", D2)
            Y = U + D2
            if seg.mode == "hv":
                E0 = -D2 + 0.5*D0 + 0.5*expl(Y); rec("E0", E0)
                E2 = sv(sx(E0)); rec("E2", E2)
                U = Y + E2
            else:
                U = Y
            rec("U", U); rec("Umin", -U.min())
    print(f"--- after {name}")
    for k in sorted(R): print(f"   {k:6s} max|.| = {R[k]:.6g}")
