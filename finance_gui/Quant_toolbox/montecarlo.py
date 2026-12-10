import numpy as np 
import matplotlib.pyplot as plt 

default_mu = 0.0001
default_p = 0.1 
default_nu = 0.001 
default_S0 = 10
default_h_bar = np.log(0.1)   
default_h0 = default_h_bar
default_beta = 0.9999
default_n = 10 
default_k = 10

rng = np.random.default_rng()

def compute_call_price(
        beta=default_beta,
        mu=default_mu,
        S0=default_S0,
        h_bar=default_h_bar,
        h0=default_h0,
        K=default_k,
        n=default_n,
        p=default_p,
        nu=default_nu,
        M=10000,
        rng=rng
):
    current_sum = 0
    for m in range(M):
        s = np.log(S0)
        h = h0
        for t in range(n):
            s += mu + np.exp(h) * rng.standard_normal()
            h = h_bar + p * (h - h_bar) + nu * rng.standard_normal()

        current_sum += np.maximum(np.exp(s) - K, 0)

    return beta ** n * current_sum/M 

def compute_call_vectorprice(
        beta=default_beta,
        mu=default_mu,
        S0=default_S0,
        h_bar = default_h_bar,
        h0=default_h0,
        K=default_k,
        n=default_n,
        p=default_p,
        nu=default_nu,
        M=10000,
        rng=rng
):
    s = np.full(M, np.log(S0))
    h = np.full(M, h0, dtype=float)

    for t in range(n):
        s += mu + np.exp(h) * rng.standard_normal(M)
        h = h_bar + p * (h - h_bar) + nu * rng.standard_normal(M)

    payoff = np.maximum(np.exp(s) - K, 0)
    return beta ** n * payoff.mean()
import time

from concurrent.futures import ProcessPoolExecutor
import os

def _price_chunk(args):
    seed, M_chunk, kwargs = args
    chunk_rng = np.random.default_rng(seed)
    return compute_call_vectorprice(M=M_chunk, rng=chunk_rng, **kwargs)

def compute_call_parallel(M=10_000_000, workers=None, seed=None, **kwargs):
    workers = workers or os.cpu_count()

    sizes = [M // workers + (i < M % workers) for i in range(workers)]

    seeds = np.random.SeedSequence(seed).spawn(workers)

    with ProcessPoolExecutor(max_workers=workers) as pool:
        prices = list(pool.map(_price_chunk, zip(seeds, sizes, [kwargs] * workers)))
    return np.average(prices, weights=sizes)

if __name__ == "__main__":
    start = time.perf_counter()
    price = compute_call_price(M = 10_000_000)
    print(f'Standard: {price:.4f} ({time.perf_counter() - start:.3f} s) ')

    start = time.perf_counter()
    price = compute_call_vectorprice(M=10_000_000)
    print(f"vectorized: {price:.4f}  ({time.perf_counter() - start:.3f} s)")

    start = time.perf_counter()
    price = compute_call_parallel(M=10_000_000)
    print(f"parallel:   {price:.4f}  ({time.perf_counter() - start:.3f} s)")