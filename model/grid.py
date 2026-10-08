"""Grids and finite-difference weights shared by the float model, the
fixed-point model, the table generator and the host tools.

Layout convention used everywhere (models, RTL, memory images):

    U[i, j]     i = 0..NX-1 indexes x = ln(F/K)   (slow index in the raster)
                j = 0..NV-1 indexes variance v    (fast index in the raster)
    address     = i * NV + j

Operators are always written in *difference form* so every stencil row sums
to zero exactly, e.g.

    (L1 u)_i = l_i (u_{i-1} - u_i) + r_i (u_{i+1} - u_i)

which is what lets boundary conditions live entirely in the tables.

Two x grids are built into the hardware and selected per solve (PROFILES):

    wide    x_conc = 0.15   the whole surface, one week to a year and more
    short   x_conc = 0.02   the front end, a few hours to about two months

Both have 128 nodes on [-3, 3]; "short" puts five times as many of them
around the strike, which is what an option with a day to live needs.  The v
grid is the same for both.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

# x-grid profiles held in the ROMs, in ROM order (the index is the GRID register)
PROFILES = {
    "wide": dict(x_conc=0.15),
    "short": dict(x_conc=0.02),
}
PROFILE_NAMES = list(PROFILES)


@dataclass
class Grid:
    NX: int = 128
    NV: int = 64
    x_max: float = 3.0      # x in [-x_max, x_max]
    x_conc: float = 0.15    # sinh concentration scale around x = 0
    v_max: float = 8.0      # v in [0, v_max]
    v_conc: float = 0.10    # sinh concentration scale around v = 0
    name: str = ""          # profile name; filled in ("wide", "short" or "custom") if left empty

    x: np.ndarray = field(init=False, repr=False)
    v: np.ndarray = field(init=False, repr=False)
    # x-direction weights (zero at the two Dirichlet columns)
    l: np.ndarray = field(init=False, repr=False)   # L1 = (1/2)(d_xx - d_x), lower
    r: np.ndarray = field(init=False, repr=False)   # L1 upper
    gm: np.ndarray = field(init=False, repr=False)  # d_x lower
    gp: np.ndarray = field(init=False, repr=False)  # d_x upper
    # v-direction geometry
    dvm: np.ndarray = field(init=False, repr=False)  # v_j - v_{j-1}
    dvp: np.ndarray = field(init=False, repr=False)  # v_{j+1} - v_j
    hm: np.ndarray = field(init=False, repr=False)   # d_v lower (central)
    hp: np.ndarray = field(init=False, repr=False)   # d_v upper (central)
    # x-direction geometry for the jump operator (model/bates_float.py)
    xmid: np.ndarray = field(init=False, repr=False)   # (x_m + x_{m+1}) / 2   (last entry unused)
    idm: np.ndarray = field(init=False, repr=False)    # 1 / (x_m - x_{m-1}), zero in rows 0 and NX-1
    idp: np.ndarray = field(init=False, repr=False)    # 1 / (x_{m+1} - x_m), zero in row NX-1
    omega: np.ndarray = field(init=False, repr=False)  # 2 dm / (dm + dp), zero in rows 0 and NX-1

    @classmethod
    def profile(cls, name: str = "wide") -> "Grid":
        """One of the grids built into the hardware."""
        if name not in PROFILES:
            raise ValueError(f"unknown grid profile {name!r}; choose from {PROFILE_NAMES}")
        return cls(name=name, **PROFILES[name])

    @property
    def index(self) -> int:
        """Value of the GRID register that selects this profile."""
        if self.name not in PROFILES:
            raise ValueError("this grid is not one of the profiles built into the hardware")
        return PROFILE_NAMES.index(self.name)

    def __post_init__(self):
        NX, NV = self.NX, self.NV
        if not self.name:
            ref = Grid.__dataclass_fields__
            base = all(getattr(self, k) == ref[k].default for k in ("NX", "NV", "x_max", "v_max", "v_conc"))
            match = [n for n, kw in PROFILES.items() if base and kw["x_conc"] == self.x_conc]
            self.name = match[0] if match else "custom"
        # --- x: sinh grid, symmetric, x = 0 sits midway between two nodes ---
        xi_max = np.arcsinh(self.x_max / self.x_conc)
        xi = np.linspace(-xi_max, xi_max, NX)
        self.x = self.x_conc * np.sinh(xi)
        # --- v: sinh grid starting at exactly 0 ---
        eta_max = np.arcsinh(self.v_max / self.v_conc)
        eta = np.linspace(0.0, eta_max, NV)
        self.v = self.v_conc * np.sinh(eta)
        self.v[0] = 0.0

        x, v = self.x, self.v
        self.l = np.zeros(NX)
        self.r = np.zeros(NX)
        self.gm = np.zeros(NX)
        self.gp = np.zeros(NX)
        dm = x[1:-1] - x[:-2]
        dp = x[2:] - x[1:-1]
        self.l[1:-1] = (1.0 + 0.5 * dp) / (dm * (dm + dp))
        self.r[1:-1] = (1.0 - 0.5 * dm) / (dp * (dm + dp))
        self.gm[1:-1] = -dp / (dm * (dm + dp))
        self.gp[1:-1] = dm / (dp * (dm + dp))
        assert (self.l[1:-1] > 0).all() and (self.r[1:-1] > 0).all()

        self.xmid = np.zeros(NX)
        self.xmid[:-1] = 0.5 * (x[:-1] + x[1:])
        self.idm = np.zeros(NX)
        self.idp = np.zeros(NX)
        self.omega = np.zeros(NX)
        self.idm[1:-1] = 1.0 / dm
        self.idp[1:-1] = 1.0 / dp
        self.idp[0] = 1.0 / (x[1] - x[0])       # row 0 carries the first slope
        self.omega[1:-1] = 2.0 * dm / (dm + dp)

        self.dvm = np.zeros(NV)
        self.dvp = np.zeros(NV)
        self.dvm[1:] = v[1:] - v[:-1]
        self.dvp[:-1] = v[1:] - v[:-1]
        self.hm = np.zeros(NV)
        self.hp = np.zeros(NV)
        a, b = self.dvm[1:-1], self.dvp[1:-1]
        self.hm[1:-1] = -b / (a * (a + b))
        self.hp[1:-1] = a / (b * (a + b))

    # ------------------------------------------------------------------
    def payoff(self) -> np.ndarray:
        """Initial condition p(x, v, 0) = (1 - e^x)^+ as an NX x NV array."""
        p = np.maximum(1.0 - np.exp(self.x), 0.0)
        return np.repeat(p[:, None], self.NV, axis=1)

    def v_operator(self, kappa: float, theta: float, sigma: float):
        """Rows of A2 = (sigma^2 v / 2) d_vv + kappa (theta - v) d_v.

        Returned in difference form (a2, c2):
            (A2 u)_j = a2_j (u_{j-1} - u_j) + c2_j (u_{j+1} - u_j)
        Central differences where they keep both weights non-negative,
        first-order upwind for the drift otherwise, so I - theta*dt*A2 is
        always an M-matrix and PCR needs no pivoting.
        """
        v, dm, dp = self.v, self.dvm, self.dvp
        NV = self.NV
        a2 = np.zeros(NV)
        c2 = np.zeros(NV)
        s2 = sigma * sigma
        for j in range(1, NV - 1):
            drift = kappa * (theta - v[j])
            ac = (s2 * v[j] - drift * dp[j]) / (dm[j] * (dm[j] + dp[j]))
            cc = (s2 * v[j] + drift * dm[j]) / (dp[j] * (dm[j] + dp[j]))
            if ac >= 0.0 and cc >= 0.0:
                a2[j], c2[j] = ac, cc
            else:
                diff_a = s2 * v[j] / (dm[j] * (dm[j] + dp[j]))
                diff_c = s2 * v[j] / (dp[j] * (dm[j] + dp[j]))
                if drift >= 0.0:
                    a2[j], c2[j] = diff_a, diff_c + drift / dp[j]
                else:
                    a2[j], c2[j] = diff_a - drift / dm[j], diff_c
        # v = 0: the PDE degenerates to u_t = kappa*theta*u_v (forward difference)
        c2[0] = kappa * theta / dp[0]
        # v = v_max: Neumann u_v = 0 through a ghost node
        a2[NV - 1] = s2 * v[NV - 1] / (dm[NV - 1] ** 2)
        return a2, c2


def lagrange4(xs: np.ndarray, x: float) -> np.ndarray:
    """Weights of the cubic Lagrange interpolant through 4 nodes xs at x."""
    w = np.ones(4)
    for a in range(4):
        for b in range(4):
            if a != b:
                w[a] *= (x - xs[b]) / (xs[a] - xs[b])
    return w


def bracket(nodes: np.ndarray, x: float) -> int:
    """First index i0 of the 4-node window used to interpolate at x."""
    n = len(nodes)
    k = int(np.searchsorted(nodes, x)) - 1      # nodes[k] <= x < nodes[k+1]
    return int(min(max(k - 1, 0), n - 4))


def interp2(grid: Grid, U: np.ndarray, x: float, v: float) -> float:
    """Bicubic (4x4 Lagrange) interpolation of an NX x NV field."""
    i0 = bracket(grid.x, x)
    j0 = bracket(grid.v, v)
    wx = lagrange4(grid.x[i0:i0 + 4], x)
    wv = lagrange4(grid.v[j0:j0 + 4], v)
    return float(wx @ U[i0:i0 + 4, j0:j0 + 4] @ wv)
