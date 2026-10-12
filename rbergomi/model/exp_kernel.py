"""How well do NF exponentials fit the rough kernel?

Worst relative error of kernel.soe_fit over [tau_min, tau_max], by H, the
number of factors and the range tau_max / tau_min (the last expiry over the
shortest step: about 1e3 for a chain of a day to a few months at 32 steps
per expiry, about 1e4 out to a year).

    python3 rbergomi/model/exp_kernel.py
"""
from __future__ import annotations

from kernel import soe_fit

if __name__ == "__main__":
    nfs = (4, 6, 8, 10, 12)
    for R in (1e2, 1e3, 1e4):
        print(f"tau_max / tau_min = {R:g}: worst relative error of the fit")
        print("    H     " + "".join(f"  nf = {n:<4d}" for n in nfs))
        for H in (0.02, 0.05, 0.1, 0.2, 0.3, 0.45, 0.5):
            print(f"   {H:4.2f}   " + "".join(f"  {soe_fit(H, 1.0 / R, 1.0, n).max_rel_err:9.1e}" for n in nfs))
