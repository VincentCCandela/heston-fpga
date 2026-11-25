# Timing: the board against the computer

Each engine's job run again and again with the same inputs. **The board** (2026-11-23): the job there and back over USB as the computer timed it, from the first word built to the last word of the reply read, and its parts: **the computer's work** (building the words before the first byte goes out, reading the reply after the last one comes in), **the link** (the rest of the round trip but the engine: the bytes on the wire, at 1 Mbaud or the LSV build's 2 Mbaud, and the USB bridge) and **the engine** (its own count of its clock cycles from start to end, at 50 MHz). **The computer**: the same job alone, in C on one core of an Intel Core i9-14900K (P-cores held at 4.5 GHz), timed on the computer (`tools/cjobs.c`, checked against the float64 models to 1e-15), on 22 November with no other programs open. Mean ± standard deviation over all runs. The full report: [jitter_report.txt](jitter_report.txt); the samples: [jitter_runs/](../jitter_runs/); every number here: `python3 tools/jitter.py --report jitter_runs --markdown docs/timing.md --csv docs/timing.csv` ([timing.csv](timing.csv) has them all in seconds).

## The board over USB against the computer, unloaded

| job | board, there and back | the computer's work | the link | the engine | computer alone (C), unloaded |
|---|---|---|---|---|---|
| filter observation | 2.111 ms ± 315 µs | 53.75 µs ± 15.4 µs | 1.974 ms ± 315 µs | 83.02 µs ± 0 | 65.14 µs ± 42.6 µs |
| Heston solve | 40.96 ms ± 45.9 µs | 182.9 µs ± 22.6 µs | 5.725 ms ± 50 µs | 35.052 ms ± 0 | 2.501 ms ± 105 µs |
| Bates solve | 105.9 ms ± 95.2 µs | 214.7 µs ± 37.5 µs | 5.656 ms ± 94.8 µs | 100.04 ms ± 0 | 12.28 ms ± 214 µs |
| rough Bergomi solve | 47.04 ms ± 471 µs | 12.35 ms ± 483 µs | 28.81 ms ± 180 µs | 5.8753 ms ± 0 | 19.37 ms ± 109 µs |
| LSV fine march | 98.91 ms ± 72.8 µs | 489.2 µs ± 45.9 µs | 4.879 ms ± 84.7 µs | 93.54 ms ± 0 | 12.07 ms ± 83.5 µs |
| LSV coarse march | 163.9 ms ± 341 µs | 785.6 µs ± 301 µs | 6.167 ms ± 82 µs | 156.93 ms ± 0 | 19.51 ms ± 181 µs |

The engine's standard deviation is zero: every run of a job took the same number of clock cycles, with other parameters and with the computer busy. What varies on the board's side is the link and the computer's own work around it.

## With every core of the computer busy

| job | board, there and back | the computer's work | the link | the engine | computer alone (C), every core busy | computer alone (C), its core reserved |
|---|---|---|---|---|---|---|
| filter observation | 3.616 ms ± 918 µs | 958.7 µs ± 199 µs | 2.574 ms ± 871 µs | 83.02 µs ± 0 | 104.6 µs ± 25 µs | 54.5 µs ± 17.4 µs |
| Heston solve | 43.08 ms ± 628 µs | 1.776 ms ± 389 µs | 6.253 ms ± 529 µs | 35.052 ms ± 0 | 21.95 ms ± 10 ms | 3.396 ms ± 1.01 ms |
| Bates solve | 108 ms ± 480 µs | 1.917 ms ± 200 µs | 6.087 ms ± 496 µs | 100.04 ms ± 0 | 110 ms ± 24.1 ms | 20.75 ms ± 2.66 ms |
| rough Bergomi solve | 176.9 ms ± 22.7 ms | 141.8 ms ± 22.6 ms | 29.3 ms ± 751 µs | 5.8753 ms ± 0 | 309.2 ms ± 47.9 ms | 39.22 ms ± 2.42 ms |
| LSV fine march | 113.5 ms ± 3.03 ms | 14.66 ms ± 2.89 ms | 5.288 ms ± 799 µs | 93.54 ms ± 0 | 87.63 ms ± 32.6 ms | 18.76 ms ± 2.6 ms |
| LSV coarse march | 187.6 ms ± 3.78 ms | 24.35 ms ± 3.75 ms | 6.313 ms ± 542 µs | 156.93 ms ± 0 | 165.4 ms ± 62.2 ms | 31.67 ms ± 4.13 ms |

## The board alone

The same jobs with neither the computer nor the link in them (2026-11-24; `tools/jitter_alone.py`, `sw/timing.c`): the board's own processor (a 50 MHz RISC-V with a floating-point unit, [all_on_board.md](all_on_board.md)) makes the job's words, drives the engine on the on-chip register bus, reads the results and turns them into prices. **The board alone**: its processor's clock-cycle counter, from the first word made to the last result had; **the engine**: its own count, as above; **its processor's work**: the rest. The computer only loads and starts the program and reads the samples out once every run is done.

| job | board alone | its processor's work | the engine | computer and board, there and back | computer alone (C), unloaded |
|---|---|---|---|---|---|
| filter observation | 208.3 µs ± 1.77 µs | 125.2 µs ± 1.77 µs | 83.1 µs ± 0 | 2.111 ms ± 315 µs | 65.14 µs ± 42.6 µs |
| Heston solve | 36.7 ms ± 0.931 µs | 1.652 ms ± 0.931 µs | 35.052 ms ± 0 | 40.96 ms ± 45.9 µs | 2.501 ms ± 105 µs |
| Bates solve | 102 ms ± 1.49 µs | 1.955 ms ± 1.49 µs | 100.04 ms ± 0 | 105.9 ms ± 95.2 µs | 12.28 ms ± 214 µs |
| rough Bergomi solve | 1.487 s ± 0.367 µs | 1.481 s ± 0.367 µs | 5.8753 ms ± 0 | 47.04 ms ± 471 µs | 19.37 ms ± 109 µs |
| of it the kernel's fit | 1.021 s ± 0.626 µs | 1.021 s ± 0.626 µs | - | - | - |
| LSV fine march | 100.7 ms ± 1.94 µs | 7.17 ms ± 1.94 µs | 93.495 ms ± 0 | 98.91 ms ± 72.8 µs | 12.07 ms ± 83.5 µs |
| LSV coarse march | 168.6 ms ± 2.92 µs | 11.73 ms ± 2.92 µs | 156.85 ms ± 0 | 163.9 ms ± 341 µs | 19.51 ms ± 181 µs |

What differs from the jobs above:

- **filter observation**: the filter of the Heston processor build, 4 x 1024 particles (the Bates processor build has no filter; the other columns are its 2 x 1024, the engine's time the same: its lanes run side by side).
- **rough Bergomi solve**: the processor fits the kernel's exponentials for every solve (69 % of its time), on fewer samples than the computer (`sw/lib/rb.c`), and inverts the quotes' implied vols. The computer alone's column is the simulation only, without the fit and the vols, which the two others have.
- **LSV marches**: the processor makes and writes every word of the march each time (over the link they were on the board already: only the start went out), from the smiles' raw SVI: its surface has no correction, so the engine has no correction pieces to walk (2,250 and 3,942 clocks fewer). Its engine is the forward-only one (`lsv/quartus/lsv_soc_c5g`), whose forward marches take the full one's clocks.

## Every condition: the computer in C

| job | where | runs | mean | standard deviation | sd / mean | median | 99th percentile | slowest run |
|---|---|---|---|---|---|---|---|---|
| filter observation | board over USB, the computer idle: there and back | 3,000 | 2.111 ms | 315 µs | 14.94 % | 1.999 ms | 3.008 ms | 3.134 ms |
|  | board over USB, the computer idle: the computer's work | 3,000 | 53.75 µs | 15.4 µs | 28.67 % | 46.72 µs | 109.9 µs | 134.4 µs |
|  | board over USB, the computer idle: the link | 3,000 | 1.974 ms | 315 µs | 15.97 % | 1.871 ms | 2.877 ms | 2.984 ms |
|  | board over USB, the computer idle: the engine | 3,000 | 83.02 µs | 0 | 0.00 % | 83.02 µs | 83.02 µs | 83.02 µs |
|  | board over USB, every core of the computer busy: there and back | 1,500 | 3.616 ms | 918 µs | 25.40 % | 3.078 ms | 6.17 ms | 8.136 ms |
|  | board alone: the whole job | 3,000 | 208.3 µs | 1.77 µs | 0.85 % | 208.2 µs | 214.4 µs | 238.7 µs |
|  | board alone: its processor's work | 3,000 | 125.2 µs | 1.77 µs | 1.41 % | 125.1 µs | 131.3 µs | 155.6 µs |
|  | board alone: the engine | 3,000 | 83.1 µs | 0 | 0.00 % | 83.1 µs | 83.1 µs | 83.1 µs |
|  | computer, quiet | 17,867 | 65.14 µs | 42.6 µs | 65.38 % | 37.63 µs | 167.5 µs | 268 µs |
|  | computer, quiet, pinned to a P-core at real-time priority | 18,514 | 75.07 µs | 45.8 µs | 60.98 % | 37.8 µs | 170.4 µs | 217.5 µs |
|  | computer, every core busy | 15,299 | 104.6 µs | 25 µs | 23.92 % | 105.6 µs | 157.8 µs | 1.571 ms |
|  | computer, every core busy, pinned at real-time priority | 17,759 | 102.5 µs | 14.7 µs | 14.35 % | 104.2 µs | 134.2 µs | 164.7 µs |
|  | computer, its physical core reserved, every other core busy | 18,572 | 54.5 µs | 17.4 µs | 32.00 % | 48.64 µs | 151.4 µs | 182.2 µs |
| Heston solve | board over USB, the computer idle: there and back | 300 | 40.96 ms | 45.9 µs | 0.11 % | 40.96 ms | 41.07 ms | 41.12 ms |
|  | board over USB, the computer idle: the computer's work | 300 | 182.9 µs | 22.6 µs | 12.36 % | 178.3 µs | 255.2 µs | 335 µs |
|  | board over USB, the computer idle: the link | 300 | 5.725 ms | 50 µs | 0.87 % | 5.73 ms | 5.84 ms | 5.899 ms |
|  | board over USB, the computer idle: the engine | 300 | 35.052 ms | 0 | 0.00 % | 35.052 ms | 35.052 ms | 35.052 ms |
|  | board over USB, every core of the computer busy: there and back | 150 | 43.08 ms | 628 µs | 1.46 % | 42.95 ms | 46.22 ms | 46.54 ms |
|  | board alone: the whole job | 300 | 36.7 ms | 0.931 µs | 0.00 % | 36.7 ms | 36.7 ms | 36.7 ms |
|  | board alone: its processor's work | 300 | 1.652 ms | 0.931 µs | 0.06 % | 1.652 ms | 1.652 ms | 1.652 ms |
|  | board alone: the engine | 300 | 35.052 ms | 0 | 0.00 % | 35.052 ms | 35.052 ms | 35.052 ms |
|  | computer, quiet | 5,567 | 2.501 ms | 105 µs | 4.20 % | 2.509 ms | 2.606 ms | 4.574 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 6,063 | 2.295 ms | 65.1 µs | 2.84 % | 2.269 ms | 2.527 ms | 2.625 ms |
|  | computer, every core busy | 746 | 21.95 ms | 10 ms | 45.77 % | 14.74 ms | 39.5 ms | 40.54 ms |
|  | computer, every core busy, pinned at real-time priority | 1,138 | 15.23 ms | 4.99 ms | 32.77 % | 18.2 ms | 20 ms | 20.66 ms |
|  | computer, its physical core reserved, every other core busy | 4,485 | 3.396 ms | 1.01 ms | 29.88 % | 2.957 ms | 6.639 ms | 8.826 ms |
| Bates solve | board over USB, the computer idle: there and back | 150 | 105.9 ms | 95.2 µs | 0.09 % | 105.9 ms | 106 ms | 106.9 ms |
|  | board over USB, the computer idle: the computer's work | 150 | 214.7 µs | 37.5 µs | 17.46 % | 205.9 µs | 345.3 µs | 359.7 µs |
|  | board over USB, the computer idle: the link | 150 | 5.656 ms | 94.8 µs | 1.68 % | 5.654 ms | 5.789 ms | 6.524 ms |
|  | board over USB, the computer idle: the engine | 150 | 100.04 ms | 0 | 0.00 % | 100.04 ms | 100.04 ms | 100.04 ms |
|  | board over USB, every core of the computer busy: there and back | 75 | 108 ms | 480 µs | 0.44 % | 107.9 ms | - | 110.3 ms |
|  | board alone: the whole job | 150 | 102 ms | 1.49 µs | 0.00 % | 102 ms | 102 ms | 102 ms |
|  | board alone: its processor's work | 150 | 1.955 ms | 1.49 µs | 0.08 % | 1.955 ms | 1.955 ms | 1.955 ms |
|  | board alone: the engine | 150 | 100.04 ms | 0 | 0.00 % | 100.04 ms | 100.04 ms | 100.04 ms |
|  | computer, quiet | 1,408 | 12.28 ms | 214 µs | 1.74 % | 12.3 ms | 12.4 ms | 19.36 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 1,411 | 12.31 ms | 94.6 µs | 0.77 % | 12.34 ms | 12.45 ms | 12.49 ms |
|  | computer, every core busy | 156 | 110 ms | 24.1 ms | 21.91 % | 93.91 ms | 155.7 ms | 159.5 ms |
|  | computer, every core busy, pinned at real-time priority | 267 | 65.15 ms | 4.06 ms | 6.23 % | 65.74 ms | 68.51 ms | 68.9 ms |
|  | computer, its physical core reserved, every other core busy | 835 | 20.75 ms | 2.66 ms | 12.84 % | 20.58 ms | 27.17 ms | 34.65 ms |
| rough Bergomi solve | board over USB, the computer idle: there and back | 300 | 47.04 ms | 471 µs | 1.00 % | 46.95 ms | 49.51 ms | 52.26 ms |
|  | board over USB, the computer idle: the computer's work | 300 | 12.35 ms | 483 µs | 3.91 % | 12.34 ms | 15.01 ms | 17.24 ms |
|  | board over USB, the computer idle: the link | 300 | 28.81 ms | 180 µs | 0.63 % | 28.79 ms | 29.28 ms | 29.34 ms |
|  | board over USB, the computer idle: the engine | 300 | 5.8753 ms | 0 | 0.00 % | 5.8753 ms | 5.8753 ms | 5.8753 ms |
|  | board over USB, every core of the computer busy: there and back | 150 | 176.9 ms | 22.7 ms | 12.83 % | 172.6 ms | 221.4 ms | 226.7 ms |
|  | board alone: the whole job | 100 | 1.487 s | 0.367 µs | 0.00 % | 1.487 s | 1.487 s | 1.487 s |
|  | board alone: its processor's work | 100 | 1.481 s | 0.367 µs | 0.00 % | 1.481 s | 1.481 s | 1.481 s |
|  | board alone: the engine | 100 | 5.8753 ms | 0 | 0.00 % | 5.8753 ms | 5.8753 ms | 5.8753 ms |
|  | computer, quiet | 895 | 19.37 ms | 109 µs | 0.56 % | 19.36 ms | 19.47 ms | 22.46 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 899 | 19.34 ms | 37.4 µs | 0.19 % | 19.34 ms | 19.44 ms | 19.74 ms |
|  | computer, every core busy | 56 | 309.2 ms | 47.9 ms | 15.50 % | 328.5 ms | - | 373.6 ms |
|  | computer, every core busy, pinned at real-time priority | 237 | 73.39 ms | 2.39 ms | 3.26 % | 73.56 ms | 77.41 ms | 78.97 ms |
|  | computer, its physical core reserved, every other core busy | 443 | 39.22 ms | 2.42 ms | 6.17 % | 38.88 ms | 46.79 ms | 67.11 ms |
| LSV fine march | board over USB, the computer idle: there and back | 200 | 98.91 ms | 72.8 µs | 0.07 % | 98.91 ms | 99.1 ms | 99.15 ms |
|  | board over USB, the computer idle: the computer's work | 200 | 489.2 µs | 45.9 µs | 9.37 % | 473.7 µs | 661.1 µs | 718.3 µs |
|  | board over USB, the computer idle: the link | 200 | 4.879 ms | 84.7 µs | 1.74 % | 4.881 ms | 5.08 ms | 5.148 ms |
|  | board over USB, the computer idle: the engine | 200 | 93.54 ms | 0 | 0.00 % | 93.54 ms | 93.54 ms | 93.54 ms |
|  | board over USB, every core of the computer busy: there and back | 100 | 113.5 ms | 3.03 ms | 2.67 % | 113.6 ms | 121.3 ms | 123.6 ms |
|  | board alone: the whole job | 200 | 100.7 ms | 1.94 µs | 0.00 % | 100.7 ms | 100.7 ms | 100.7 ms |
|  | board alone: its processor's work | 200 | 7.17 ms | 1.94 µs | 0.03 % | 7.171 ms | 7.171 ms | 7.171 ms |
|  | board alone: the engine | 200 | 93.495 ms | 0 | 0.00 % | 93.495 ms | 93.495 ms | 93.495 ms |
|  | computer, quiet | 1,432 | 12.07 ms | 83.5 µs | 0.69 % | 12.06 ms | 12.2 ms | 14.51 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 1,452 | 11.95 ms | 53.4 µs | 0.45 % | 11.95 ms | 12.09 ms | 12.3 ms |
|  | computer, every core busy | 196 | 87.63 ms | 32.6 ms | 37.22 % | 66.96 ms | 144.9 ms | 152.7 ms |
|  | computer, every core busy, pinned at real-time priority | 247 | 70.38 ms | 2.49 ms | 3.54 % | 70.82 ms | 73.66 ms | 74.84 ms |
|  | computer, its physical core reserved, every other core busy | 923 | 18.76 ms | 2.6 ms | 13.85 % | 18.06 ms | 25.66 ms | 40.46 ms |
| LSV coarse march | board over USB, the computer idle: there and back | 150 | 163.9 ms | 341 µs | 0.21 % | 163.9 ms | 164.1 ms | 167.9 ms |
|  | board over USB, the computer idle: the computer's work | 150 | 785.6 µs | 301 µs | 38.33 % | 750.5 µs | 900.2 µs | 4.424 ms |
|  | board over USB, the computer idle: the link | 150 | 6.167 ms | 82 µs | 1.33 % | 6.164 ms | 6.36 ms | 6.587 ms |
|  | board over USB, the computer idle: the engine | 150 | 156.93 ms | 0 | 0.00 % | 156.93 ms | 156.93 ms | 156.93 ms |
|  | board over USB, every core of the computer busy: there and back | 75 | 187.6 ms | 3.78 ms | 2.01 % | 187.9 ms | - | 195.8 ms |
|  | board alone: the whole job | 150 | 168.6 ms | 2.92 µs | 0.00 % | 168.6 ms | 168.6 ms | 168.6 ms |
|  | board alone: its processor's work | 150 | 11.73 ms | 2.92 µs | 0.02 % | 11.73 ms | 11.73 ms | 11.73 ms |
|  | board alone: the engine | 150 | 156.85 ms | 0 | 0.00 % | 156.85 ms | 156.85 ms | 156.85 ms |
|  | computer, quiet | 889 | 19.51 ms | 181 µs | 0.93 % | 19.5 ms | 19.66 ms | 24.46 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 893 | 19.45 ms | 88.2 µs | 0.45 % | 19.45 ms | 19.63 ms | 20.42 ms |
|  | computer, every core busy | 105 | 165.4 ms | 62.2 ms | 37.62 % | 114.9 ms | 247.5 ms | 253.5 ms |
|  | computer, every core busy, pinned at real-time priority | 146 | 119.1 ms | 3.06 ms | 2.57 % | 119 ms | 125.1 ms | 125.2 ms |
|  | computer, its physical core reserved, every other core busy | 548 | 31.67 ms | 4.13 ms | 13.02 % | 31.87 ms | 42.52 ms | 54.52 ms |

## Every condition: the computer in Python and numpy (the float64 models; measured earlier the same day, with other programs open)

| job | where | runs | mean | standard deviation | sd / mean | median | 99th percentile | slowest run |
|---|---|---|---|---|---|---|---|---|
| filter observation | board over USB, the computer idle: there and back | 3,000 | 2.111 ms | 315 µs | 14.94 % | 1.999 ms | 3.008 ms | 3.134 ms |
|  | board over USB, the computer idle: the computer's work | 3,000 | 53.75 µs | 15.4 µs | 28.67 % | 46.72 µs | 109.9 µs | 134.4 µs |
|  | board over USB, the computer idle: the link | 3,000 | 1.974 ms | 315 µs | 15.97 % | 1.871 ms | 2.877 ms | 2.984 ms |
|  | board over USB, the computer idle: the engine | 3,000 | 83.02 µs | 0 | 0.00 % | 83.02 µs | 83.02 µs | 83.02 µs |
|  | board over USB, every core of the computer busy: there and back | 1,500 | 3.616 ms | 918 µs | 25.40 % | 3.078 ms | 6.17 ms | 8.136 ms |
|  | board alone: the whole job | 3,000 | 208.3 µs | 1.77 µs | 0.85 % | 208.2 µs | 214.4 µs | 238.7 µs |
|  | board alone: its processor's work | 3,000 | 125.2 µs | 1.77 µs | 1.41 % | 125.1 µs | 131.3 µs | 155.6 µs |
|  | board alone: the engine | 3,000 | 83.1 µs | 0 | 0.00 % | 83.1 µs | 83.1 µs | 83.1 µs |
|  | computer, quiet | 2,500 | 155.3 µs | 51.2 µs | 32.97 % | 130.3 µs | 289.6 µs | 1.224 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 2,500 | 131.3 µs | 26.6 µs | 20.26 % | 121.2 µs | 232.2 µs | 266.7 µs |
|  | computer, every core busy | 2,500 | 571.4 µs | 367 µs | 64.30 % | 389.3 µs | 1.284 ms | 5.322 ms |
|  | computer, every core busy, one BLAS thread | 2,500 | 440.8 µs | 223 µs | 50.55 % | 349.4 µs | 1.061 ms | 3.297 ms |
|  | computer, every core busy, pinned at real-time priority | 2,500 | 451.6 µs | 127 µs | 28.06 % | 484.7 µs | 680.2 µs | 939.5 µs |
|  | computer, its physical core reserved, every other core busy | 2,500 | 380.4 µs | 72.6 µs | 19.10 % | 374.2 µs | 616.8 µs | 903.7 µs |
| Heston solve | board over USB, the computer idle: there and back | 300 | 40.96 ms | 45.9 µs | 0.11 % | 40.96 ms | 41.07 ms | 41.12 ms |
|  | board over USB, the computer idle: the computer's work | 300 | 182.9 µs | 22.6 µs | 12.36 % | 178.3 µs | 255.2 µs | 335 µs |
|  | board over USB, the computer idle: the link | 300 | 5.725 ms | 50 µs | 0.87 % | 5.73 ms | 5.84 ms | 5.899 ms |
|  | board over USB, the computer idle: the engine | 300 | 35.052 ms | 0 | 0.00 % | 35.052 ms | 35.052 ms | 35.052 ms |
|  | board over USB, every core of the computer busy: there and back | 150 | 43.08 ms | 628 µs | 1.46 % | 42.95 ms | 46.22 ms | 46.54 ms |
|  | board alone: the whole job | 300 | 36.7 ms | 0.931 µs | 0.00 % | 36.7 ms | 36.7 ms | 36.7 ms |
|  | board alone: its processor's work | 300 | 1.652 ms | 0.931 µs | 0.06 % | 1.652 ms | 1.652 ms | 1.652 ms |
|  | board alone: the engine | 300 | 35.052 ms | 0 | 0.00 % | 35.052 ms | 35.052 ms | 35.052 ms |
|  | computer, quiet | 150 | 62.23 ms | 2.54 ms | 4.09 % | 61.64 ms | 70.31 ms | 71.56 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 150 | 63.46 ms | 2.5 ms | 3.94 % | 63.42 ms | 68.52 ms | 69.25 ms |
|  | computer, every core busy | 150 | 450.8 ms | 111 ms | 24.57 % | 407.9 ms | 752.3 ms | 761.3 ms |
|  | computer, every core busy, one BLAS thread | 150 | 475.3 ms | 129 ms | 27.07 % | 410.2 ms | 740.2 ms | 758.2 ms |
|  | computer, every core busy, pinned at real-time priority | 150 | 298.3 ms | 23.1 ms | 7.74 % | 300.9 ms | 331.8 ms | 336.4 ms |
|  | computer, its physical core reserved, every other core busy | 150 | 156.4 ms | 12.9 ms | 8.26 % | 156.9 ms | 183.9 ms | 187.4 ms |
| Bates solve | board over USB, the computer idle: there and back | 150 | 105.9 ms | 95.2 µs | 0.09 % | 105.9 ms | 106 ms | 106.9 ms |
|  | board over USB, the computer idle: the computer's work | 150 | 214.7 µs | 37.5 µs | 17.46 % | 205.9 µs | 345.3 µs | 359.7 µs |
|  | board over USB, the computer idle: the link | 150 | 5.656 ms | 94.8 µs | 1.68 % | 5.654 ms | 5.789 ms | 6.524 ms |
|  | board over USB, the computer idle: the engine | 150 | 100.04 ms | 0 | 0.00 % | 100.04 ms | 100.04 ms | 100.04 ms |
|  | board over USB, every core of the computer busy: there and back | 75 | 108 ms | 480 µs | 0.44 % | 107.9 ms | - | 110.3 ms |
|  | board alone: the whole job | 150 | 102 ms | 1.49 µs | 0.00 % | 102 ms | 102 ms | 102 ms |
|  | board alone: its processor's work | 150 | 1.955 ms | 1.49 µs | 0.08 % | 1.955 ms | 1.955 ms | 1.955 ms |
|  | board alone: the engine | 150 | 100.04 ms | 0 | 0.00 % | 100.04 ms | 100.04 ms | 100.04 ms |
|  | computer, quiet | 75 | 110.5 ms | 3.25 ms | 2.95 % | 110.1 ms | - | 124.2 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 75 | 112.7 ms | 2.36 ms | 2.09 % | 112.3 ms | - | 117.2 ms |
|  | computer, every core busy | 75 | 753.6 ms | 68 ms | 9.02 % | 737.3 ms | - | 1.132 s |
|  | computer, every core busy, one BLAS thread | 75 | 749.2 ms | 103 ms | 13.70 % | 718.8 ms | - | 1.12 s |
|  | computer, every core busy, pinned at real-time priority | 75 | 370.8 ms | 61.6 ms | 16.62 % | 336.3 ms | - | 515.2 ms |
|  | computer, its physical core reserved, every other core busy | 75 | 244.3 ms | 15.3 ms | 6.26 % | 246.9 ms | - | 273.5 ms |
| rough Bergomi solve | board over USB, the computer idle: there and back | 300 | 47.04 ms | 471 µs | 1.00 % | 46.95 ms | 49.51 ms | 52.26 ms |
|  | board over USB, the computer idle: the computer's work | 300 | 12.35 ms | 483 µs | 3.91 % | 12.34 ms | 15.01 ms | 17.24 ms |
|  | board over USB, the computer idle: the link | 300 | 28.81 ms | 180 µs | 0.63 % | 28.79 ms | 29.28 ms | 29.34 ms |
|  | board over USB, the computer idle: the engine | 300 | 5.8753 ms | 0 | 0.00 % | 5.8753 ms | 5.8753 ms | 5.8753 ms |
|  | board over USB, every core of the computer busy: there and back | 150 | 176.9 ms | 22.7 ms | 12.83 % | 172.6 ms | 221.4 ms | 226.7 ms |
|  | board alone: the whole job | 100 | 1.487 s | 0.367 µs | 0.00 % | 1.487 s | 1.487 s | 1.487 s |
|  | board alone: its processor's work | 100 | 1.481 s | 0.367 µs | 0.00 % | 1.481 s | 1.481 s | 1.481 s |
|  | board alone: the engine | 100 | 5.8753 ms | 0 | 0.00 % | 5.8753 ms | 5.8753 ms | 5.8753 ms |
|  | computer, quiet | 75 | 143 ms | 4.92 ms | 3.44 % | 141.5 ms | - | 161.1 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 75 | 145.2 ms | 7 ms | 4.82 % | 141.8 ms | - | 162.3 ms |
|  | computer, every core busy | 75 | 3.023 s | 126 ms | 4.16 % | 2.986 s | - | 3.357 s |
|  | computer, every core busy, one BLAS thread | 75 | 3.01 s | 132 ms | 4.38 % | 2.975 s | - | 3.405 s |
|  | computer, every core busy, pinned at real-time priority | 75 | 1.328 s | 91.8 ms | 6.91 % | 1.349 s | - | 1.476 s |
|  | computer, its physical core reserved, every other core busy | 75 | 894.7 ms | 35.9 ms | 4.02 % | 899.7 ms | - | 965.4 ms |
| LSV fine march | board over USB, the computer idle: there and back | 200 | 98.91 ms | 72.8 µs | 0.07 % | 98.91 ms | 99.1 ms | 99.15 ms |
|  | board over USB, the computer idle: the computer's work | 200 | 489.2 µs | 45.9 µs | 9.37 % | 473.7 µs | 661.1 µs | 718.3 µs |
|  | board over USB, the computer idle: the link | 200 | 4.879 ms | 84.7 µs | 1.74 % | 4.881 ms | 5.08 ms | 5.148 ms |
|  | board over USB, the computer idle: the engine | 200 | 93.54 ms | 0 | 0.00 % | 93.54 ms | 93.54 ms | 93.54 ms |
|  | board over USB, every core of the computer busy: there and back | 100 | 113.5 ms | 3.03 ms | 2.67 % | 113.6 ms | 121.3 ms | 123.6 ms |
|  | board alone: the whole job | 200 | 100.7 ms | 1.94 µs | 0.00 % | 100.7 ms | 100.7 ms | 100.7 ms |
|  | board alone: its processor's work | 200 | 7.17 ms | 1.94 µs | 0.03 % | 7.171 ms | 7.171 ms | 7.171 ms |
|  | board alone: the engine | 200 | 93.495 ms | 0 | 0.00 % | 93.495 ms | 93.495 ms | 93.495 ms |
|  | computer, quiet | 100 | 455.5 ms | 8.4 ms | 1.84 % | 453.4 ms | 487.8 ms | 490.5 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 100 | 446.7 ms | 5.09 ms | 1.14 % | 446 ms | 463 ms | 463.2 ms |
|  | computer, every core busy | 100 | 3.121 s | 467 ms | 14.96 % | 2.929 s | 4.731 s | 4.838 s |
|  | computer, every core busy, one BLAS thread | 50 | 3.579 s | 870 ms | 24.30 % | 3.002 s | - | 5.389 s |
|  | computer, every core busy, pinned at real-time priority | 100 | 2.261 s | 118 ms | 5.22 % | 2.289 s | 2.424 s | 2.451 s |
|  | computer, its physical core reserved, every other core busy | 50 | 1.303 s | 161 ms | 12.38 % | 1.331 s | - | 1.531 s |
| LSV coarse march | board over USB, the computer idle: there and back | 150 | 163.9 ms | 341 µs | 0.21 % | 163.9 ms | 164.1 ms | 167.9 ms |
|  | board over USB, the computer idle: the computer's work | 150 | 785.6 µs | 301 µs | 38.33 % | 750.5 µs | 900.2 µs | 4.424 ms |
|  | board over USB, the computer idle: the link | 150 | 6.167 ms | 82 µs | 1.33 % | 6.164 ms | 6.36 ms | 6.587 ms |
|  | board over USB, the computer idle: the engine | 150 | 156.93 ms | 0 | 0.00 % | 156.93 ms | 156.93 ms | 156.93 ms |
|  | board over USB, every core of the computer busy: there and back | 75 | 187.6 ms | 3.78 ms | 2.01 % | 187.9 ms | - | 195.8 ms |
|  | board alone: the whole job | 150 | 168.6 ms | 2.92 µs | 0.00 % | 168.6 ms | 168.6 ms | 168.6 ms |
|  | board alone: its processor's work | 150 | 11.73 ms | 2.92 µs | 0.02 % | 11.73 ms | 11.73 ms | 11.73 ms |
|  | board alone: the engine | 150 | 156.85 ms | 0 | 0.00 % | 156.85 ms | 156.85 ms | 156.85 ms |
|  | computer, quiet | 60 | 753.2 ms | 8.76 ms | 1.16 % | 752.5 ms | - | 780.4 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 60 | 762.8 ms | 47.7 ms | 6.25 % | 747.4 ms | - | 921 ms |
|  | computer, every core busy | 60 | 5.282 s | 797 ms | 15.09 % | 4.93 s | - | 7.844 s |
|  | computer, every core busy, one BLAS thread | 30 | 6.589 s | 1.33 s | 20.19 % | 6.527 s | - | 9.162 s |
|  | computer, every core busy, pinned at real-time priority | 60 | 3.732 s | 311 ms | 8.34 % | 3.866 s | - | 4.087 s |
|  | computer, its physical core reserved, every other core busy | 30 | 1.417 s | 345 ms | 24.32 % | 1.231 s | - | 2.383 s |

## The jobs and the conditions

- **filter observation**: one particle-filter observation (2 x 1024 particles)
- **Heston solve**: one Heston solve of the short-dated sample chain (6 expiries, 50 steps, 55 quotes, short grid)
- **Bates solve**: one Bates solve of the short-dated sample chain (6 expiries, 50 steps, 55 quotes, short grid)
- **rough Bergomi solve**: one rough Bergomi calibration solve of the short-dated sample chain (6 expiries, 105 steps, 16512 paths, 55 quotes)
- **LSV fine march**: the fine LSV march of BTC 11 Oct (120 steps, 6 expiries, 184 quotes, fine grid)
- **LSV coarse march**: the coarse LSV march of BTC 11 Oct (200 steps, 5 expiries, 249 quotes, coarse grid)

- **unloaded / quiet**: as the tools run, on any core at normal priority; nothing else open for the C runs, a Java program and a web browser for the numpy runs
- **pinned at real-time priority**: on one P-core thread (CPU 14), SCHED_FIFO 49
- **every core busy**: one more process per CPU (30), each streaming through 16 MB and computing in turn
- **its physical core reserved**: pinned at real-time priority, both threads of its core left free of the load, every other core busy
