"""Does the fixed-point distributed filter track as well as a float64
textbook filter with the same number of particles?  Synthetic Heston bars,
truth known.  Error metric: RMS error of ln(v) estimated from the posterior
mean of l."""
import sys, time
import numpy as np
import pf_fixed as pf
from pf_float import FloatPF, simulate_heston

par = dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.2)

def run(n_bars, dt, label, cfg=pf.PfConfig(), burn=500, seed=11):
    r, v = simulate_heston(n_bars, dt, 0.36, seed=seed, **par)
    true_lnv = np.log(v)
    eng = pf.PfEngine(cfg)
    eng.init(pf.to_l(0.45), int(0.25 * 2**32))
    ref = FloatPF(cfg.P * cfg.NPE, **par)
    ref.init(0.45, 0.25 * 2 * np.log(2))
    est_fx = np.zeros(n_bars); est_fl = np.zeros(n_bars); gspread = np.zeros(n_bars)
    t0 = time.time()
    for k in range(n_bars):
        o = eng.step(pf.make_obs(r[k], dt, **par))
        est_fx[k] = -2.0 * np.log(2.0) * o.mean / 2**26          # ln v from mean l
        est_fl[k] = -2.0 * np.log(2.0) * ref.step(r[k], dt)
        gspread[k] = eng.G.max() / max(eng.G.min(), 1)
    el = time.time() - t0
    e_fx = est_fx[burn:] - true_lnv[burn:]; e_fl = est_fl[burn:] - true_lnv[burn:]
    print(f"{label}: {n_bars} bars, {cfg.P}x{cfg.NPE} particles, exchange {cfg.M}/step")
    print(f"   RMS error of ln v : fixed-point distributed {np.sqrt(np.mean(e_fx**2)):.4f} | float reference {np.sqrt(np.mean(e_fl**2)):.4f}")
    print(f"   bias              : fixed-point distributed {e_fx.mean():+.4f} | float reference {e_fl.mean():+.4f}")
    print(f"   RMS (fixed - float) {np.sqrt(np.mean((est_fx[burn:] - est_fl[burn:])**2)):.4f};  true ln v ranged {true_lnv.min():.2f}..{true_lnv.max():.2f}")
    print(f"   group-weight spread max/min: median {np.median(gspread):.2f}, worst {gspread.max():.2f}   ({el:.0f}s)")
    return est_fx, est_fl, true_lnv

if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 6000
    run(n, 1.0 / (365 * 1440), "1-minute bars")
    run(n, 1.0 / (365 * 86400), "1-second bars")
