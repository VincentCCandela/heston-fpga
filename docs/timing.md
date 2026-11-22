# Timing: the board against the computer

Each engine's job run again and again with the same inputs (22 November 2026). **The board**: the engine's own count of its clock cycles from the start of the job to its end, on the board (50 MHz), so that neither the link nor the network is in it. **The computer**: the same job in C on one core of an Intel Core i9-14900K (P-cores held at 4.5 GHz), timed on the computer (`tools/cjobs.c`, checked against the float64 models to 1e-15). Mean and standard deviation of the run time over all runs. The full report: [jitter_report.txt](jitter_report.txt); the samples: [jitter_runs/](../jitter_runs/); every number here: `python3 tools/jitter.py --report jitter_runs --markdown docs/timing.md --csv docs/timing.csv` ([timing.csv](timing.csv) has them all in seconds).

## Mean ± standard deviation of the run time

| job | board | computer, quiet | computer, every core busy | computer, its core reserved, the rest busy |
|---|---|---|---|---|
| filter observation | 83.02 µs ± 0 | 65.14 µs ± 42.6 µs | 104.6 µs ± 25 µs | 54.5 µs ± 17.4 µs |
| Heston solve | 35.052 ms ± 0 | 2.501 ms ± 0.105 ms | 21.95 ms ± 10 ms | 3.396 ms ± 1.01 ms |
| Bates solve | 100.04 ms ± 0 | 12.28 ms ± 0.214 ms | 110 ms ± 24.1 ms | 20.75 ms ± 2.66 ms |
| rough Bergomi solve | 5.8753 ms ± 0 | 19.37 ms ± 0.109 ms | 309.2 ms ± 47.9 ms | 39.22 ms ± 2.42 ms |
| LSV fine march | 93.54 ms ± 0 | 12.07 ms ± 0.0835 ms | 87.63 ms ± 32.6 ms | 18.76 ms ± 2.6 ms |
| LSV coarse march | 156.93 ms ± 0 | 19.51 ms ± 0.181 ms | 165.4 ms ± 62.2 ms | 31.67 ms ± 4.13 ms |

The board's standard deviation is zero: every run of a job took the same number of clock cycles, with other parameters and with the computer busy. In seconds a run is its clock count over the board's 50 MHz oscillator, the same from run to run.

## Every condition: the computer in C

| job | where | runs | mean | standard deviation | sd / mean | median | 99th percentile | slowest run |
|---|---|---|---|---|---|---|---|---|
| filter observation | board | 4,500 | 83.02 µs | 0 | 0.00 % | 83.02 µs | 83.02 µs | 83.02 µs |
|  | computer, quiet | 17,867 | 65.14 µs | 42.6 µs | 65.38 % | 37.63 µs | 167.5 µs | 268 µs |
|  | computer, quiet, pinned to a P-core at real-time priority | 18,514 | 75.07 µs | 45.8 µs | 60.98 % | 37.8 µs | 170.4 µs | 217.5 µs |
|  | computer, every core busy | 15,299 | 104.6 µs | 25 µs | 23.92 % | 105.6 µs | 157.8 µs | 1571 µs |
|  | computer, every core busy, pinned at real-time priority | 17,759 | 102.5 µs | 14.7 µs | 14.35 % | 104.2 µs | 134.2 µs | 164.7 µs |
|  | computer, its physical core reserved, every other core busy | 18,572 | 54.5 µs | 17.4 µs | 32.00 % | 48.64 µs | 151.4 µs | 182.2 µs |
| Heston solve | board | 490 | 35.052 ms | 0 | 0.00 % | 35.052 ms | 35.052 ms | 35.052 ms |
|  | computer, quiet | 5,567 | 2.501 ms | 0.105 ms | 4.20 % | 2.509 ms | 2.606 ms | 4.574 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 6,063 | 2.295 ms | 0.0651 ms | 2.84 % | 2.269 ms | 2.527 ms | 2.625 ms |
|  | computer, every core busy | 746 | 21.95 ms | 10 ms | 45.77 % | 14.74 ms | 39.5 ms | 40.54 ms |
|  | computer, every core busy, pinned at real-time priority | 1,138 | 15.23 ms | 4.99 ms | 32.77 % | 18.2 ms | 20 ms | 20.66 ms |
|  | computer, its physical core reserved, every other core busy | 4,485 | 3.396 ms | 1.01 ms | 29.88 % | 2.957 ms | 6.639 ms | 8.826 ms |
| Bates solve | board | 255 | 100.04 ms | 0 | 0.00 % | 100.04 ms | 100.04 ms | 100.04 ms |
|  | computer, quiet | 1,408 | 12.28 ms | 0.214 ms | 1.74 % | 12.3 ms | 12.4 ms | 19.36 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 1,411 | 12.31 ms | 0.0946 ms | 0.77 % | 12.34 ms | 12.45 ms | 12.49 ms |
|  | computer, every core busy | 156 | 110 ms | 24.1 ms | 21.91 % | 93.91 ms | 155.7 ms | 159.5 ms |
|  | computer, every core busy, pinned at real-time priority | 267 | 65.15 ms | 4.06 ms | 6.23 % | 65.74 ms | 68.51 ms | 68.9 ms |
|  | computer, its physical core reserved, every other core busy | 835 | 20.75 ms | 2.66 ms | 12.84 % | 20.58 ms | 27.17 ms | 34.65 ms |
| rough Bergomi solve | board | 480 | 5.8753 ms | 0 | 0.00 % | 5.8753 ms | 5.8753 ms | 5.8753 ms |
|  | computer, quiet | 895 | 19.37 ms | 0.109 ms | 0.56 % | 19.36 ms | 19.47 ms | 22.46 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 899 | 19.34 ms | 0.0374 ms | 0.19 % | 19.34 ms | 19.44 ms | 19.74 ms |
|  | computer, every core busy | 56 | 309.2 ms | 47.9 ms | 15.50 % | 328.5 ms | - | 373.6 ms |
|  | computer, every core busy, pinned at real-time priority | 237 | 73.39 ms | 2.39 ms | 3.26 % | 73.56 ms | 77.41 ms | 78.97 ms |
|  | computer, its physical core reserved, every other core busy | 443 | 39.22 ms | 2.42 ms | 6.17 % | 38.88 ms | 46.79 ms | 67.11 ms |
| LSV fine march | board | 330 | 93.54 ms | 0 | 0.00 % | 93.54 ms | 93.54 ms | 93.54 ms |
|  | computer, quiet | 1,432 | 12.07 ms | 0.0835 ms | 0.69 % | 12.06 ms | 12.2 ms | 14.51 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 1,452 | 11.95 ms | 0.0534 ms | 0.45 % | 11.95 ms | 12.09 ms | 12.3 ms |
|  | computer, every core busy | 196 | 87.63 ms | 32.6 ms | 37.22 % | 66.96 ms | 144.9 ms | 152.7 ms |
|  | computer, every core busy, pinned at real-time priority | 247 | 70.38 ms | 2.49 ms | 3.54 % | 70.82 ms | 73.66 ms | 74.84 ms |
|  | computer, its physical core reserved, every other core busy | 923 | 18.76 ms | 2.6 ms | 13.85 % | 18.06 ms | 25.66 ms | 40.46 ms |
| LSV coarse march | board | 255 | 156.93 ms | 0 | 0.00 % | 156.93 ms | 156.93 ms | 156.93 ms |
|  | computer, quiet | 889 | 19.51 ms | 0.181 ms | 0.93 % | 19.5 ms | 19.66 ms | 24.46 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 893 | 19.45 ms | 0.0882 ms | 0.45 % | 19.45 ms | 19.63 ms | 20.42 ms |
|  | computer, every core busy | 105 | 165.4 ms | 62.2 ms | 37.62 % | 114.9 ms | 247.5 ms | 253.5 ms |
|  | computer, every core busy, pinned at real-time priority | 146 | 119.1 ms | 3.06 ms | 2.57 % | 119 ms | 125.1 ms | 125.2 ms |
|  | computer, its physical core reserved, every other core busy | 548 | 31.67 ms | 4.13 ms | 13.02 % | 31.87 ms | 42.52 ms | 54.52 ms |

## Every condition: the computer in Python and numpy (the float64 models; measured earlier the same day, with other programs open)

| job | where | runs | mean | standard deviation | sd / mean | median | 99th percentile | slowest run |
|---|---|---|---|---|---|---|---|---|
| filter observation | board | 4,500 | 83.02 µs | 0 | 0.00 % | 83.02 µs | 83.02 µs | 83.02 µs |
|  | computer, quiet | 2,500 | 155.3 µs | 51.2 µs | 32.97 % | 130.3 µs | 289.6 µs | 1224 µs |
|  | computer, quiet, pinned to a P-core at real-time priority | 2,500 | 131.3 µs | 26.6 µs | 20.26 % | 121.2 µs | 232.2 µs | 266.7 µs |
|  | computer, every core busy | 2,500 | 571.4 µs | 367 µs | 64.30 % | 389.3 µs | 1284 µs | 5322 µs |
|  | computer, every core busy, one BLAS thread | 2,500 | 440.8 µs | 223 µs | 50.55 % | 349.4 µs | 1061 µs | 3297 µs |
|  | computer, every core busy, pinned at real-time priority | 2,500 | 451.6 µs | 127 µs | 28.06 % | 484.7 µs | 680.2 µs | 939.5 µs |
|  | computer, its physical core reserved, every other core busy | 2,500 | 380.4 µs | 72.6 µs | 19.10 % | 374.2 µs | 616.8 µs | 903.7 µs |
| Heston solve | board | 490 | 35.052 ms | 0 | 0.00 % | 35.052 ms | 35.052 ms | 35.052 ms |
|  | computer, quiet | 150 | 62.23 ms | 2.54 ms | 4.09 % | 61.64 ms | 70.31 ms | 71.56 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 150 | 63.46 ms | 2.5 ms | 3.94 % | 63.42 ms | 68.52 ms | 69.25 ms |
|  | computer, every core busy | 150 | 450.8 ms | 111 ms | 24.57 % | 407.9 ms | 752.3 ms | 761.3 ms |
|  | computer, every core busy, one BLAS thread | 150 | 475.3 ms | 129 ms | 27.07 % | 410.2 ms | 740.2 ms | 758.2 ms |
|  | computer, every core busy, pinned at real-time priority | 150 | 298.3 ms | 23.1 ms | 7.74 % | 300.9 ms | 331.8 ms | 336.4 ms |
|  | computer, its physical core reserved, every other core busy | 150 | 156.4 ms | 12.9 ms | 8.26 % | 156.9 ms | 183.9 ms | 187.4 ms |
| Bates solve | board | 255 | 100.04 ms | 0 | 0.00 % | 100.04 ms | 100.04 ms | 100.04 ms |
|  | computer, quiet | 75 | 110.5 ms | 3.25 ms | 2.95 % | 110.1 ms | - | 124.2 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 75 | 112.7 ms | 2.36 ms | 2.09 % | 112.3 ms | - | 117.2 ms |
|  | computer, every core busy | 75 | 753.6 ms | 68 ms | 9.02 % | 737.3 ms | - | 1132 ms |
|  | computer, every core busy, one BLAS thread | 75 | 749.2 ms | 103 ms | 13.70 % | 718.8 ms | - | 1120 ms |
|  | computer, every core busy, pinned at real-time priority | 75 | 370.8 ms | 61.6 ms | 16.62 % | 336.3 ms | - | 515.2 ms |
|  | computer, its physical core reserved, every other core busy | 75 | 244.3 ms | 15.3 ms | 6.26 % | 246.9 ms | - | 273.5 ms |
| rough Bergomi solve | board | 480 | 5.8753 ms | 0 | 0.00 % | 5.8753 ms | 5.8753 ms | 5.8753 ms |
|  | computer, quiet | 75 | 143 ms | 4.92 ms | 3.44 % | 141.5 ms | - | 161.1 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 75 | 145.2 ms | 7 ms | 4.82 % | 141.8 ms | - | 162.3 ms |
|  | computer, every core busy | 75 | 3023 ms | 126 ms | 4.16 % | 2986 ms | - | 3357 ms |
|  | computer, every core busy, one BLAS thread | 75 | 3010 ms | 132 ms | 4.38 % | 2975 ms | - | 3405 ms |
|  | computer, every core busy, pinned at real-time priority | 75 | 1328 ms | 91.8 ms | 6.91 % | 1349 ms | - | 1476 ms |
|  | computer, its physical core reserved, every other core busy | 75 | 894.7 ms | 35.9 ms | 4.02 % | 899.7 ms | - | 965.4 ms |
| LSV fine march | board | 330 | 93.54 ms | 0 | 0.00 % | 93.54 ms | 93.54 ms | 93.54 ms |
|  | computer, quiet | 100 | 455.5 ms | 8.4 ms | 1.84 % | 453.4 ms | 487.8 ms | 490.5 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 100 | 446.7 ms | 5.09 ms | 1.14 % | 446 ms | 463 ms | 463.2 ms |
|  | computer, every core busy | 100 | 3121 ms | 467 ms | 14.96 % | 2929 ms | 4731 ms | 4838 ms |
|  | computer, every core busy, one BLAS thread | 50 | 3579 ms | 870 ms | 24.30 % | 3002 ms | - | 5389 ms |
|  | computer, every core busy, pinned at real-time priority | 100 | 2261 ms | 118 ms | 5.22 % | 2289 ms | 2424 ms | 2451 ms |
|  | computer, its physical core reserved, every other core busy | 50 | 1303 ms | 161 ms | 12.38 % | 1331 ms | - | 1531 ms |
| LSV coarse march | board | 255 | 156.93 ms | 0 | 0.00 % | 156.93 ms | 156.93 ms | 156.93 ms |
|  | computer, quiet | 60 | 753.2 ms | 8.76 ms | 1.16 % | 752.5 ms | - | 780.4 ms |
|  | computer, quiet, pinned to a P-core at real-time priority | 60 | 762.8 ms | 47.7 ms | 6.25 % | 747.4 ms | - | 921 ms |
|  | computer, every core busy | 60 | 5282 ms | 797 ms | 15.09 % | 4930 ms | - | 7844 ms |
|  | computer, every core busy, one BLAS thread | 30 | 6589 ms | 1.33e+03 ms | 20.19 % | 6527 ms | - | 9162 ms |
|  | computer, every core busy, pinned at real-time priority | 60 | 3732 ms | 311 ms | 8.34 % | 3866 ms | - | 4087 ms |
|  | computer, its physical core reserved, every other core busy | 30 | 1417 ms | 345 ms | 24.32 % | 1231 ms | - | 2383 ms |

## The jobs and the conditions

- **filter observation**: one particle-filter observation (2 x 1024 particles)
- **Heston solve**: one Heston solve of the short-dated sample chain (6 expiries, 50 steps, 55 quotes, short grid)
- **Bates solve**: one Bates solve of the short-dated sample chain (6 expiries, 50 steps, 55 quotes, short grid)
- **rough Bergomi solve**: one rough Bergomi calibration solve of the short-dated sample chain (6 expiries, 105 steps, 16512 paths, 55 quotes)
- **LSV fine march**: the fine LSV march of BTC 11 Oct (120 steps, 6 expiries, 184 quotes, fine grid)
- **LSV coarse march**: the coarse LSV march of BTC 11 Oct (200 steps, 5 expiries, 249 quotes, coarse grid)

- **quiet**: as the tools run, on any core at normal priority; nothing else open for the C runs, a Java program and a web browser for the numpy runs
- **pinned at real-time priority**: on one P-core thread (CPU 14), SCHED_FIFO 49
- **every core busy**: one more process per CPU (30), each streaming through 16 MB and computing in turn
- **its physical core reserved**: pinned at real-time priority, both threads of its core left free of the load, every other core busy
