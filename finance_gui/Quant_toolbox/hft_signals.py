"""
Script with more algorithms: plain functions used by trading_gui.py.
Prices are integer cents, quantities integer shares.
"""

import math 

RECIP_ROM = [(( 1 << 31 ) // m + 1) >> 1 for m in range(1024, 2048)]

def obi(bid_px, bid_qty, ask_px, ask_qty, t_q16 = 19661): 
    tot = bid_qty + ask_qty
    diff = bid_qty - ask_qty
    lean = 1 if (diff << 16) > t_q16 * tot else -1 if (diff << 16) < -t_q16 * tot else 0

    if tot == 0: 
        imb = 0 

    else: 
        p = tot.bit_length() - 1 
        m = tot >> (p - 10) if p >= 10 else tot << (10 - p)
        imb = (diff * RECIP_ROM[m-1024]) >> (4 + p)
        imb = max(-65536, min(65536, imb)) 

    micro = ((bid_px + ask_px) << 7) + (((ask_px - bid_px) * imb) >> 9)

    return imb, micro, lean

def etf_arb(st, is_etf, idx, px, div = 50, cash = 0, th = 1000): 
    if is_etf: 
        st['etf'] = px 
    else: 
        st['nav'] += st['w'][idx] * (px - st['mid'][idx]) 
        st['mid'][idx] = px
    basis = st['etf'] * div - st['nav'] - cash 

    return basis, basis < - th, basis > th 

def chain_check(S,C,P, KD, tol = 5): 
    n = len(C) 
    par = mono = fly = 0 

    for k in range(n): 
        err = (C[k] - P[k]) - (S- KD[k]) 
        if abs(err) > tol: 
            par |= 1 <<k 
        if k < n - 1 and C[k] < C[k+1]:
            mono |= 1 << k 
        if 0 < k < n - 1 and C[k-1] + C[k+1] - 2 * C[k] < 0: 
            fly |= 1 << k 
    return par, mono, fly 

def pairs_z(st, px_a, px_b, beta_q16 = 65536, k = 6, zin2_q8 = 1024, zout2_q8 = 64): 
    s = (px_a << 4) - ((beta_q16 * px_b) >> 12)
    if not st['seeded']: 
        st['mean'], st['var'], st['seeded'] = s, 0, True 
        return 0, False, False, False 
    d = s - st['mean']
    st['mean'] += d >> k 
    d2 = d * d 
    st['var'] = st['var'] - (st['var'] >> k) + ((d2 - (d2 >>k)) >> k) 
    lim_in = (zin2_q8 * st['var']) >> 8 
    lim_out = (zout2_q8 * st['var']) >> 8
    return d, (d > 0 and d2 > lim_in), (d<0 and d2 > lim_in), d2 < lim_out

def trade_flow(st, tick, exec_valid, qty, resting_sell, th = 5000): 
    sv = (qty if resting_sell else -qty) if exec_valid else 0 
    nb = len(st['b']) 
    if tick: 
        st['flow'] += sv - st['b'][st['head']]
        st['b'][st['head']] = sv 
        st['head'] = (st['head'] + 1) % nb 
    else: 
        st['b'][(st['head'] - 1) % nb] += sv 
        st['flow'] += sv 
    return st['flow'], st['flow'] > th, st['flow'] < -th 

def as_params(gamma, sigma, k): 
    gs2_q24 = round(gamma * sigma**2 * (1 << 24)) 
    clog_q8 = round((2/gamma) * math.log(1 + gamma / k) * 256) 
    return gs2_q24, clog_q8 

def as_quote(mid_q8, q, tau, last = None, gs2_q24 = 700, clog_q8 = 512, qmax = 50): 
    gst = (gs2_q24 * tau) >> 16 
    r = mid_q8 - q * gst 
    half = (gst + clog_q8) >> 1 
    quote = ( (r - half) >> 8, (r + half + 255) >> 8, q < qmax, q > -qmax)
    return quote, quote != last 

