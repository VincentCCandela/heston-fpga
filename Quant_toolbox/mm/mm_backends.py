"""
Running one market-maker replay for the GUI (mm_gui.py). Each returns a dict
with the decisions (accepted / rejected / hash), whether they match the Python
model, and the latency.

  python   mm_model.py, the bit-exact reference (also makes the fills)
  board    the real FPGA over JTAG (fpga_mm_vio.py); its replay ROM is baked
           into the bitstream, so it only matches if it was built from the
           same itch_replay.mem / fills.mem
"""

import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

MM_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MM_DIR))

import mm_model                                       # noqa: E402
from itch_sim import SyntheticMarket, read_nasdaq_file, write_bin, write_mem   # noqa: E402

M32 = 0xFFFFFFFF


def prepare(work, source="synthetic", symbol="AAPL", seed=1, nbytes=60_000, itch_path=None,
            overrides=None, sigma=0.015, T=20):
    """Make the replay (ITCH bytes) and the configuration. Writes the .mem/.bin files."""
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    mm_model.set_sizes(12, 16)
    if source == "nasdaq":
        frames = read_nasdaq_file(itch_path, symbol, nbytes, keep_other=0.02)
    else:
        frames = SyntheticMarket(symbol=symbol, seed=seed).messages(nbytes)
    data = write_mem(frames, work / "itch_replay.mem")
    write_bin(frames, work / "itch_replay.bin")
    mid = mm_model.start_mid(frames, symbol)
    if mid is None:
        raise RuntimeError(f"the replay never has a two-sided book for {symbol}")
    cfg = mm_model.make_config(mid, sigma=sigma, T=T, symbol=symbol)
    cfg.update(overrides or {})
    return frames, cfg, data


def run_python(work, frames, cfg, data):
    """Reference run. Also generates the fills and writes everything the others need."""
    t0 = time.perf_counter()
    p, fills, cycles = mm_model.run(frames, cfg, log=False, record=True)
    wall = time.perf_counter() - t0
    exp = mm_model.write_outputs(frames, cfg, p, fills, cycles, data, out_dir=work)
    o = sorted(p.order_ns) or [0]
    return {
        "name": "Python model", "expected": exp, "history": p.history, "fills": fills,
        "rej_counts": p.rej_counts, "n_acc": p.n_acc, "n_rej": p.n_rej, "hash": p.hash,
        "match": True,
        "typical_ns": statistics.median(o), "worst_ns": o[-1],
        "p99_ns": o[min(len(o) - 1, int(0.99 * len(o)))],
        "typical_label": "median", "msgs_per_s": len(frames) / wall,
    }


def _fpga_result(name, st, exp, clock_hz, nbytes_msgs):
    ns = 1e9 / clock_hz
    n = max(1, st["lat_count"])
    keys = ["n_acc", "n_rej", "hash", "inv", "stock_pos", "msgs", "lat_sum", "lat_count"]
    match = all((st.get(k, 0) & M32 if k == "hash" else st.get(k)) == exp[k] for k in keys)
    return {
        "name": name, "n_acc": st["n_acc"], "n_rej": st["n_rej"], "hash": st["hash"] & M32,
        "match": match,
        "typical_ns": st["lat_sum"] / n * ns, "worst_ns": st["lat_max"] * ns,
        "best_ns": st["lat_min"] * ns, "typical_label": "average",
        "clocks": (st["lat_min"], st["lat_sum"] / n, st["lat_max"]), "clock_hz": clock_hz,
        "msgs_per_s": nbytes_msgs / (st["stream_cycles"] * ns * 1e-9) if st.get("stream_cycles") else 0,
    }


def run_board(work, progress=lambda s: None):
    """The real board over JTAG. Needs MM_BITFILE / MM_LTXFILE (see README)."""
    from fpga_mm_vio import FpgaMarketMakerVIO
    rc = json.loads((Path(work) / "run_config.json").read_text())
    board = FpgaMarketMakerVIO(progress=progress)
    try:
        progress("FPGA: measuring the clock...")
        hz = board.clock_hz()
        progress("FPGA: running the replay...")
        got = board.run(rc)
    finally:
        board.close()
    st = {k[3:]: v for k, v in got.items()}
    return _fpga_result("FPGA board (JTAG)", st, rc["expected"], hz, st["msgs"])
