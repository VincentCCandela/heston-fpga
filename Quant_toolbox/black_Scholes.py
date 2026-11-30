"""
Implementation of Black Scholes for analytical comparison
"""

import numpy as np 
import scipy

def black_scholes_call(S0, K, sigma, T, r): 

    if T <= 0: 
        return max(S0 - K, 0) 

    volt_sqrt = sigma * np.sqrt(T)

    if volt_sqrt == 0: 
        return max(S0 - K * np.exp(-r * T), 0)

    d1 = (np.log(S0/K) + (r + sigma**2 / 2) * T) / volt_sqrt

    d2 = d1 - volt_sqrt

    call = S0 * N(d1) - K * np.exp(-r * T) * N(d2)

    return call

def N(x):
    return scipy.stats.norm.cdf(x)


def _d1(S0, K, sigma, T, r):
    return (np.log(S0/K) + (r + sigma**2 / 2) * T) / (sigma * np.sqrt(T))


def black_scholes_delta(S0, K, sigma, T, r):
    if T <= 0 or sigma * np.sqrt(T) == 0:
        return 1.0 if S0 > K else 0.0
    return N(_d1(S0, K, sigma, T, r))


def black_scholes_gamma(S0, K, sigma, T, r):
    if T <= 0 or sigma * np.sqrt(T) == 0:
        return 0.0
    d1 = _d1(S0, K, sigma, T, r)
    return scipy.stats.norm.pdf(d1) / (S0 * sigma * np.sqrt(T))