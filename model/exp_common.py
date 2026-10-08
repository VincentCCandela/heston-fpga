"""Shared helpers for the accuracy experiments: cached closed-form lattice."""
import os, pickle, warnings
warnings.filterwarnings("ignore")
import numpy as np
from heston_cf import put_lewis

EXPIRIES_D = [1, 2, 3, 7, 14, 28, 56, 91, 182, 273, 364]
SETS = {
    "btc-mid":   (dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.20), [0.20, 0.36, 0.60]),
    "btc-wild":  (dict(kappa=6.0, theta=0.80, sigma=3.0, rho=0.15),  [0.30, 0.64, 1.20]),
    "btc-calm":  (dict(kappa=1.5, theta=0.25, sigma=0.8, rho=-0.35), [0.10, 0.20, 0.35]),
    "equity":    (dict(kappa=1.5, theta=0.04, sigma=0.4, rho=-0.70), [0.02, 0.04, 0.09]),
}
MONEY = (-1.5, -1.0, -0.5, -0.25, 0.0, 0.25, 0.5, 1.0, 1.5)
CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "build", "ref_lattice.pkl")

def lattice():
    """list of (set, tau, v0, x, ref_price) with |x| <= 1.2"""
    if os.path.exists(CACHE):
        return pickle.load(open(CACHE, "rb"))
    pts = []
    for name, (pd, v0s) in SETS.items():
        for d in EXPIRIES_D:
            tau = d / 365.0
            for v0 in v0s:
                sd = np.sqrt(max(v0, pd["theta"]) * tau)
                for m in MONEY:
                    x = m * sd
                    if abs(x) > 1.2:
                        continue
                    pts.append((name, tau, v0, x, put_lewis(x, tau, v0, **pd)))
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    pickle.dump(pts, open(CACHE, "wb"))
    return pts
