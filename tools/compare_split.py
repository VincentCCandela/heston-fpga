#!/usr/bin/env python3
"""The experiment's comparison (docs/all_on_board.md): each model's strategy cycle on the board alone
(tools/run_cycle.py --where board writes build/cycle/<model>_board.json) against the current split, the Python
strategy on this computer with the board's engine over USB (lsv/host/lsvfpga/strategy.py Strategy.cycle), on the
same inputs (tools/run_cycle.py inputs(): six recorded chains, closes, the curve, 11:00 New York, the market open).

    python3 -s tools/compare_split.py [--models heston,bates,lsv] [--report-only]

Programs the board with each model's bitstream of the split (quartus/output_files/bates_c5g.sof for Heston and
Bates, lsv/quartus/output_files/lsv_c5g.sof for LSV) and leaves the LSV build on it.  Writes
build/cycle/split_<model>.json and build/cycle/comparison.json, and prints the comparison.
"""
import argparse
import json
import math
import os
import statistics
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in ("host", os.path.join("lsv", "host"), os.path.join("lsv", "model"), "tools"):
    sys.path.insert(0, os.path.join(ROOT, p))
from hestonfpga import equity as eq  # noqa: E402
import run_cycle as rc  # noqa: E402

OUT = os.path.join(ROOT, "build", "cycle")
KINDS = {"put": "put", "call": "call", "condor": "condor"}


class InputsMarket:
    """The Python strategy's Market on the very inputs the board reads (run_cycle.inputs)."""

    def __new__(cls, syms, curve):
        from lsvfpga import strategy as stg

        class M(stg.Market):
            def __init__(self):
                super().__init__(None)
                self.syms = {s.symbol: s for s in syms}
                self._curve = curve

            def chain(self, symbol):
                return self.syms[symbol].chain

            def stock_now(self, symbol):
                return self.syms[symbol].stock_now

            def closes(self, symbol, day):
                return [c for d, c in self.syms[symbol].closes if d < day]

            def close_on(self, symbol, day):
                for d, c in self.syms[symbol].closes:
                    if d == day:
                        return c
                return None

            def curve(self, now):
                return self._curve

            def divs(self, symbol, now):
                return []

            def events(self):
                return {}
        return M()


def split_cycle(model, syms, at, port):
    """The Python strategy's cycle with the model on the board's engine: (books summary, orders, seconds)."""
    import strategy as app                                       # lsv/host/strategy.py: board(), program()
    from lsvfpga import strategy as stg
    kind = "lsv" if model == "lsv" else "pde"
    app.program(kind, print)                     # the board-only builds identify themselves otherwise
    time.sleep(2.0)
    L, cl = app.board(port, print, model)
    if cl is None:
        raise SystemExit(f"no board for {model}")
    market = InputsMarket(syms, eq.RateCurve.from_treasury_row(rc.CURVE))
    cfg = stg.Config()
    cfg.symbols = [s.symbol for s in syms]
    cfg.model = model
    with tempfile.TemporaryDirectory() as d:
        st = stg.Strategy(cfg, d, market, stg.DryBroker(), log=lambda *_: None)
        t0 = time.time()
        books = st.cycle(cl, now=at)
        secs = time.time() - t0
        orders = list(st.state["orders"])
    app.release(L)
    out = dict(seconds=secs, books={}, candidates=[], orders=[])
    for sym, b in books.items():
        fit = dict(b.fit or {})
        out["books"][sym] = dict(fit={k: v for k, v in fit.items() if isinstance(v, (int, float, str))},
                                 legs=len(b.legs), model_legs=sum(1 for l in b.legs.values()
                                                                   if l.source in ("lsv", "pde", model)))
        for c in b.cands:
            out["candidates"].append(dict(
                symbol=sym, expiry=int(c.expiry.timestamp()), kind=c.kind,
                legs=[[s, int(l.call), int(round(l.K * 1000))] for s, l in c.legs],
                mid0=c.mid0, nat0=c.nat0, fair0=c.fair0, fair1=c.fair1, width=c.width, why=list(c.why),
                passing=not c.why))
    for o in orders:
        out["orders"].append(dict(symbol=o["symbol"], kind=o["kind"], qty=o["qty"], limit=o["limit"],
                                  legs=[[s, int(c), int(round(K * 1000))] for s, _, K, c in o["legs"]]))
    return out


def board_side(model):
    recs = json.load(open(os.path.join(OUT, f"{model}_board.json")))
    books = {r["symbol"]: r for r in recs if r["type"] == "book"}
    cands = []
    for r in recs:
        if r["type"] != "candidate":
            continue
        cands.append(dict(symbol=r["symbol"], expiry=r["expiry"], kind=r["kind"],
                          legs=[[l["side"], int(l["call"]), int(round(l["strike"] * 1000))] for l in r["legs"]],
                          mid0=r["mid0"], nat0=r["nat0"], fair0=r["fair0"], fair1=r["fair1"], width=r["width"],
                          passing=r["why"] == 0, model_legs=sum(1 for l in r["legs"] if l["model"])))
    orders = [dict(symbol=r["symbol"], kind=r["kind"], qty=r["qty"], limit=r["limit"],
                   legs=[[l["side"], int(l["call"]), int(round(l["K"] * 1000))] for l in r["legs"]])
              for r in recs if r["type"] == "order"]
    secs = sum(b["ms"]["symbol"] for b in books.values()) / 1000.0
    return dict(books=books, candidates=cands, orders=orders, seconds_books=secs)


def key(c):
    return (c["symbol"], c["expiry"], c["kind"], tuple(tuple(l) for l in c["legs"]))


def compare(model, split, board, board_secs):
    sc = {key(c): c for c in split["candidates"]}
    bc = {key(c): c for c in board["candidates"]}
    common = sorted(set(sc) & set(bc))
    dfair = [abs(sc[k]["fair0"] - bc[k]["fair0"]) * 100 for k in common
             if math.isfinite(sc[k]["fair0"]) and math.isfinite(bc[k]["fair0"])]
    dedge = [abs((sc[k]["mid0"] - sc[k]["fair0"]) - (bc[k]["mid0"] - bc[k]["fair0"])) * 100 for k in common
             if math.isfinite(sc[k]["fair0"]) and math.isfinite(bc[k]["fair0"])]
    same_dec = sum(sc[k]["passing"] == bc[k]["passing"] for k in common)
    sp = {k for k, c in sc.items() if c["passing"]}
    bp = {k for k, c in bc.items() if c["passing"]}
    so = sorted((o["symbol"], o["kind"], tuple(tuple(l) for l in o["legs"]), o["qty"], round(o["limit"], 2))
                for o in split["orders"])
    bo = sorted((o["symbol"], o["kind"], tuple(tuple(l) for l in o["legs"]), o["qty"], round(o["limit"], 2))
                for o in board["orders"])
    fits = {}
    for sym, b in board["books"].items():
        sf = split["books"].get(sym, {}).get("fit", {})
        fits[sym] = dict(board_rms=b["fit_rms"] * 100, board_inside=b["fit_inside"], board_n=b["fit_n"],
                         split_rms=sf.get("rms"), split_inside=sf.get("inside"), split_n=sf.get("n"))
    return dict(model=model, split_seconds=split["seconds"], board_seconds=board_secs,
                candidates=dict(split=len(sc), board=len(bc), common=len(common),
                                passing_split=len(sp), passing_board=len(bp), passing_both=len(sp & bp),
                                same_decision=same_dec),
                fair0_cents=dict(median=statistics.median(dfair) if dfair else None,
                                 p90=sorted(dfair)[int(0.9 * (len(dfair) - 1))] if dfair else None,
                                 max=max(dfair) if dfair else None),
                edge_cents=dict(median=statistics.median(dedge) if dedge else None, max=max(dedge) if dedge else None),
                orders=dict(split=so, board=bo, same=so == bo), fits=fits)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="heston,bates,lsv")
    ap.add_argument("--port", default="/dev/ttyUSB0")
    ap.add_argument("--report-only", action="store_true", help="the comparison from the saved runs")
    a = ap.parse_args()
    data, at = rc.inputs()
    syms = list(rc.SYMBOL_INPUTS)
    results = []
    for model in a.models.split(","):
        path = os.path.join(OUT, f"split_{model}.json")
        if not a.report_only:
            split = split_cycle(model, syms, at, a.port)
            with open(path, "w") as f:
                json.dump(split, f, indent=1, default=str)
        split = json.load(open(path))
        board = board_side(model)
        log = os.path.join(OUT, f"{model}_board_seconds.txt")
        board_secs = float(open(log).read()) if os.path.exists(log) else board["seconds_books"]
        results.append(compare(model, split, board, board_secs))
    if not a.report_only:
        import strategy as app
        app.program("lsv", print)
    with open(os.path.join(OUT, "comparison.json"), "w") as f:
        json.dump(results, f, indent=1, default=str)
    for r in results:
        c, fz, ez = r["candidates"], r["fair0_cents"], r["edge_cents"]
        print(f"== {r['model']}: the cycle {r['board_seconds']:.1f} s on the board alone, {r['split_seconds']:.1f} s "
              f"split")
        print(f"   candidates: {c['board']} on the board, {c['split']} split, {c['common']} the same; passing "
              f"{c['passing_board']} and {c['passing_split']}, {c['passing_both']} both; the same decision for "
              f"{c['same_decision']} of {c['common']}")
        if fz["median"] is not None:
            print(f"   the spreads' fair value at the chain's moment: the board's from the split's by {fz['median']:.2f} c "
                  f"median, {fz['p90']:.2f} c at the 90th percentile, {fz['max']:.2f} c at most; the edge by "
                  f"{ez['median']:.2f} c median")
        print(f"   orders: {'the same' if r['orders']['same'] else 'different'}: board {r['orders']['board']}, split "
              f"{r['orders']['split']}")
        for sym, f in r["fits"].items():
            print(f"   {sym:5s} fit: board {f['board_rms']:.2f} vol points rms ({f['board_inside']}/{f['board_n']} inside), "
                  f"split {f['split_rms'] if f['split_rms'] is None else round(f['split_rms'], 2)} "
                  f"({f['split_inside']}/{f['split_n']})")


if __name__ == "__main__":
    main()
