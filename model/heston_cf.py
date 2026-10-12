"""Closed-form Heston reference prices.

Everything in this project is priced in *forward-moneyness* coordinates:

    x   = ln(F / K)            log forward moneyness (F = forward to expiry)
    p   = E[(K - F_T)^+] / K   undiscounted put, in units of strike

so rates and dividends never appear.  A discounted call in currency is

    C = D * K * (p + exp(x) - 1)        (put-call parity, D = discount factor)

The characteristic function uses the "little trap" form (Albrecher et al.),
the price uses the Lewis (2000) single integral, and an independent P1/P2
(Heston 1993 / Gil-Pelaez) implementation is kept as a cross-check.

The Bates model (Heston plus lognormal jumps) is further down; its jump
part is cross-checked against Merton's series.
"""
from __future__ import annotations

import numpy as np
from scipy import integrate
from scipy.stats import norm


def heston_cf(u, tau, v0, kappa, theta, sigma, rho):
    """E[exp(i u X_tau)], X = ln(F_tau / F_0), forward measure (zero drift)."""
    u = np.asarray(u, dtype=complex)
    iu = 1j * u
    beta = kappa - rho * sigma * iu
    d = np.sqrt(beta * beta + sigma * sigma * (iu + u * u))
    g = (beta - d) / (beta + d)
    e = np.exp(-d * tau)
    C = (kappa * theta / sigma**2) * ((beta - d) * tau - 2.0 * np.log((1.0 - g * e) / (1.0 - g)))
    D = ((beta - d) / sigma**2) * (1.0 - e) / (1.0 - g * e)
    return np.exp(C + D * v0)


def put_lewis(x, tau, v0, kappa, theta, sigma, rho):
    """Normalised undiscounted put p(x, v0, tau) by the Lewis formula."""
    if tau <= 0.0:
        return max(1.0 - np.exp(x), 0.0)

    def integrand(u):
        z = u - 0.5j
        return (np.exp(1j * u * x) * heston_cf(z, tau, v0, kappa, theta, sigma, rho)).real / (u * u + 0.25)

    val, _ = integrate.quad(integrand, 0.0, np.inf, limit=400, epsabs=1e-13, epsrel=1e-11)
    call = np.exp(x) - np.exp(0.5 * x) / np.pi * val
    return call - np.exp(x) + 1.0


# ----------------------------------------------------------------------
# Bates (1996): Heston plus lognormal jumps in the price
# ----------------------------------------------------------------------
# Jumps arrive at rate lam per year; a jump multiplies F by e^Y with
# Y ~ N(mu_j, delta^2).  On the forward the drift is compensated, so with
#
#     kbar = E[e^Y - 1] = exp(mu_j + delta^2 / 2) - 1
#
# the log-forward has the characteristic function of Heston times
#
#     exp( lam * tau * ( exp(i u mu_j - delta^2 u^2 / 2) - 1 - i u kbar ) ).
#
# lam = 0 is Heston.
def jump_kbar(mu_j, delta):
    return float(np.expm1(mu_j + 0.5 * delta * delta))


def jump_cf(u, tau, lam, mu_j, delta):
    """The jump factor of the Bates characteristic function."""
    u = np.asarray(u, dtype=complex)
    iu = 1j * u
    return np.exp(lam * tau * (np.exp(iu * mu_j - 0.5 * delta * delta * u * u) - 1.0 - iu * jump_kbar(mu_j, delta)))


def bates_cf(u, tau, v0, kappa, theta, sigma, rho, lam, mu_j, delta):
    return heston_cf(u, tau, v0, kappa, theta, sigma, rho) * jump_cf(u, tau, lam, mu_j, delta)


def put_bates(x, tau, v0, kappa, theta, sigma, rho, lam=0.0, mu_j=0.0, delta=0.1):
    """Normalised undiscounted put under Bates (Lewis formula)."""
    if lam <= 0.0:
        return put_lewis(x, tau, v0, kappa, theta, sigma, rho)
    if tau <= 0.0:
        return max(1.0 - np.exp(x), 0.0)

    def integrand(u):
        z = u - 0.5j
        return (np.exp(1j * u * x) * bates_cf(z, tau, v0, kappa, theta, sigma, rho, lam, mu_j, delta)).real / (u * u + 0.25)

    val, _ = integrate.quad(integrand, 0.0, np.inf, limit=600, epsabs=1e-13, epsrel=1e-11)
    call = np.exp(x) - np.exp(0.5 * x) / np.pi * val
    return call - np.exp(x) + 1.0


def puts_bates(xs, tau, v0, kappa, theta, sigma, rho, lam=0.0, mu_j=0.0, delta=0.1):
    """put_bates for an array of x at one expiry: one adaptive integration
    with a vector integrand (the characteristic function is evaluated once
    per abscissa for all strikes).  Agrees with put_bates to 1e-9."""
    xs = np.asarray(xs, dtype=float)
    if tau <= 0.0:
        return np.maximum(1.0 - np.exp(xs), 0.0)

    def integrand(u):
        z = u - 0.5j
        cf = heston_cf(z, tau, v0, kappa, theta, sigma, rho)
        if lam > 0.0:
            cf = cf * jump_cf(z, tau, lam, mu_j, delta)
        return (np.exp(1j * u * xs) * cf).real / (u * u + 0.25)

    val, _ = integrate.quad_vec(integrand, 0.0, np.inf, epsabs=1e-12, epsrel=1e-10, limit=2000)
    return 1.0 - np.exp(0.5 * xs) / np.pi * val


def puts_bates_terms(xs, tau, v0, kappa, theta, sigma, rho, terms):
    """puts_bates with a jump term structure: terms is a list of (Lam, mu_j, delta), each a law
    with Lam expected jumps up to this expiry (an interval's lam times its length).  The jumps
    of different intervals are independent of each other and of the variance, so the jump
    factor of the characteristic function is the product of the terms' factors."""
    xs = np.asarray(xs, dtype=float)
    if tau <= 0.0:
        return np.maximum(1.0 - np.exp(xs), 0.0)

    def integrand(u):
        z = u - 0.5j
        cf = heston_cf(z, tau, v0, kappa, theta, sigma, rho)
        for lt, mu_j, delta in terms:
            if lt > 0.0:
                cf = cf * jump_cf(z, 1.0, lt, mu_j, delta)
        return (np.exp(1j * u * xs) * cf).real / (u * u + 0.25)

    val, _ = integrate.quad_vec(integrand, 0.0, np.inf, epsabs=1e-12, epsrel=1e-10, limit=2000)
    return 1.0 - np.exp(0.5 * xs) / np.pi * val


def put_merton(x, tau, vol, lam, mu_j, delta, nmax=250):
    """Merton (1976) jump-diffusion put as a Poisson mixture of Black prices:
    the sigma -> 0, v0 = theta limit of Bates, used as an independent check
    of the jump part."""
    kbar = jump_kbar(mu_j, delta)
    total = 0.0
    w = np.exp(-lam * tau)
    for n in range(nmax):
        if n > 0:
            w *= lam * tau / n
        xn = x - lam * kbar * tau + n * (mu_j + 0.5 * delta * delta)      # log of the conditional forward over K
        total += w * put_black(xn, vol * vol * tau + n * delta * delta)
    return total


def put_p1p2(x, tau, v0, kappa, theta, sigma, rho):
    """Same quantity through the two-probability formula (cross-check only)."""
    if tau <= 0.0:
        return max(1.0 - np.exp(x), 0.0)
    k = -x

    def f2(u):
        return (np.exp(-1j * u * k) * heston_cf(u, tau, v0, kappa, theta, sigma, rho) / (1j * u)).real

    def f1(u):
        return (np.exp(-1j * u * k) * heston_cf(u - 1j, tau, v0, kappa, theta, sigma, rho) / (1j * u)).real

    i1, _ = integrate.quad(f1, 1e-10, 400.0, limit=800, epsabs=1e-12, epsrel=1e-10)
    i2, _ = integrate.quad(f2, 1e-10, 400.0, limit=800, epsabs=1e-12, epsrel=1e-10)
    P1 = 0.5 + i1 / np.pi
    P2 = 0.5 + i2 / np.pi
    call = np.exp(x) * P1 - P2
    return call - np.exp(x) + 1.0


def put_black(x, total_var):
    """Black-76 normalised undiscounted put for total variance w = sigma^2 * tau."""
    if total_var <= 0.0:
        return max(1.0 - np.exp(x), 0.0)
    s = np.sqrt(total_var)
    d1 = x / s + 0.5 * s
    d2 = d1 - s
    return norm.cdf(-d2) - np.exp(x) * norm.cdf(-d1)


def implied_total_var(p, x, lo=1e-10, hi=25.0):
    """Invert put_black for total variance by bisection (robust, not fast)."""
    intrinsic = max(1.0 - np.exp(x), 0.0)
    if p <= intrinsic + 1e-15:
        return 0.0
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        if put_black(x, mid) < p:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def implied_vol(p, x, tau):
    return np.sqrt(implied_total_var(p, x) / tau)


if __name__ == "__main__":
    # self-check: Lewis vs P1/P2 vs the Black limit
    par = dict(v0=0.35, kappa=2.5, theta=0.5, sigma=1.4, rho=-0.25)
    worst = 0.0
    for tau in (2 / 365, 7 / 365, 30 / 365, 0.25, 1.0):
        for x in (-0.6, -0.2, -0.05, 0.0, 0.05, 0.2, 0.6):
            a = put_lewis(x, tau, **par)
            b = put_p1p2(x, tau, **par)
            worst = max(worst, abs(a - b))
    print(f"max |Lewis - P1P2| over 35 points : {worst:.2e}")

    flat = dict(v0=0.25, kappa=1.0, theta=0.25, sigma=1e-4, rho=0.0)
    worst = 0.0
    for tau in (7 / 365, 0.25, 1.0):
        for x in (-0.4, 0.0, 0.3):
            worst = max(worst, abs(put_lewis(x, tau, **flat) - put_black(x, 0.25 * tau)))
    print(f"max |Lewis - Black| (sigma -> 0)    : {worst:.2e}")
    assert worst < 1e-7

    # Bates: the jump part against Merton's series (variance frozen), and lam = 0 against Heston
    worst = 0.0
    for lam, mu_j, delta in ((2.0, -0.08, 0.12), (20.0, -0.02, 0.05), (0.5, 0.10, 0.25), (60.0, -0.01, 0.03)):
        for tau in (1 / 365, 7 / 365, 30 / 365, 0.5):
            for x in (-0.4, -0.1, 0.0, 0.1, 0.4):
                a = put_bates(x, tau, lam=lam, mu_j=mu_j, delta=delta, **flat)
                b = put_merton(x, tau, 0.5, lam, mu_j, delta)
                worst = max(worst, abs(a - b))
    print(f"max |Bates - Merton series| (sigma -> 0), 80 points : {worst:.2e}")
    assert worst < 2e-7
    a = put_bates(0.03, 0.1, lam=0.0, mu_j=-0.1, delta=0.2, **par)
    assert a == put_lewis(0.03, 0.1, **par)
    # martingale check: the jump factor must be 1 at u = 0 and at u = -i
    assert abs(jump_cf(0.0, 0.3, 5.0, -0.1, 0.2) - 1.0) < 1e-14 and abs(jump_cf(-1j, 0.3, 5.0, -0.1, 0.2) - 1.0) < 1e-13
