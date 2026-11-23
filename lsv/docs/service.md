# Running the LSV service

`lsv/host/lsv_service.py` marks the BTC and ETH option chains every 5 minutes on the FPGA and records everything in
`~/lsv_runs`. `lsv/host/lsvctl.sh` starts it, stops it, reports on it, summarizes its run and installs it
permanently. Every command below runs from the repository (`~/Downloads/heston-fpga`). *Viewing the results*
(below) shows how to read what it records, while it runs and afterwards.

## Is it running?

    lsv/host/lsvctl.sh status

It answers with these lines:
- whether it is installed permanently;
- whether it is running, and since when;
- when the last cycle was written and whether the board answers;
- per currency, where the latest marks came from (the engine, or the desk surface alone, and why);
- the latest notification.

A last cycle more than 10 minutes old while it is "running" means it is stuck; restart it.

Without the script:

    pgrep -af "^python3 -s lsv/host/lsv_service.py"                 # its process
    curl -s http://127.0.0.1:8765/health | python3 -m json.tool | head -20
    tail ~/lsv_runs/service.log

## Start and stop it (until the computer restarts)

    lsv/host/lsvctl.sh start
    lsv/host/lsvctl.sh stop
    lsv/host/lsvctl.sh restart
    lsv/host/lsvctl.sh log           # follow its log (Ctrl-C to leave)

`start` runs this command in a session of its own and keeps its process group in `~/lsv_runs/service.pid`:

    setsid nohup python3 tools/spread.py -- python3 -s lsv/host/lsv_service.py --cur BTC,ETH --every 5 \
        --dir ~/lsv_runs --http 8765 --port auto --program --notify-file ~/lsv_runs/notifications.txt \
        >> ~/lsv_runs/stdout.log 2>&1 < /dev/null &

`tools/spread.py` moves its busy threads between cores, as every heavy job on this computer must. The first cycle
finishes within a minute or two; the hourly greeks make some cycles take about 75 s.

`stop` ends the service's whole process group: the service, `spread.py`, and the second process that runs the
hourly deep check. It sends a TERM, waits up to 20 s, then sends a KILL to whatever is left. To stop it without the
script, end that group the same way:

    kill -- -$(ps -o pgid= -p "$(pgrep -f '^python3 -s lsv/host/lsv_service.py' | head -1)" | tr -d ' ')

A plain `pkill -f lsv_service.py` stops the service but can leave its deep-check worker behind.

Start only one at a time. `start` refuses while one runs, and `status` shows them all.

## Install it permanently

Installed, it starts now, again at every boot (even when nobody logs in, which matters after a power cut), and
again 30 s after a crash:

    lsv/host/lsvctl.sh install

It does the following:
1. Stops a service started by hand, if one runs.
2. Writes `~/.config/systemd/user/lsv_service.service`: `lsv/host/lsv_service.service` with this repository's path
   and the settings above (`lsvctl.sh unit` prints it first).
3. Runs `systemctl --user daemon-reload`, then `systemctl --user enable --now lsv_service`.
4. Runs `loginctl enable-linger $USER`, so that your systemd services start at boot without a login. If that is
   refused, run `sudo loginctl enable-linger $USER` once.

The same by hand:

    mkdir -p ~/.config/systemd/user
    lsv/host/lsvctl.sh unit > ~/.config/systemd/user/lsv_service.service
    systemctl --user daemon-reload
    systemctl --user enable --now lsv_service
    loginctl enable-linger $USER

Once it is installed, `lsvctl.sh start|stop|restart` go through systemd. So do these:

    systemctl --user status lsv_service
    journalctl --user -u lsv_service -f        # its output (its own log stays ~/lsv_runs/service.log)

To go back to starting it by hand:

    lsv/host/lsvctl.sh uninstall               # disable, stop, remove the unit
    loginctl disable-linger $USER              # optional: no user services at boot

## After a power cut

The board configures itself from its flash at power-up, and the flash holds the LSV bitstream. So the board
comes back running it.

- Installed: the service starts at boot by itself.
- Not installed: `lsv/host/lsvctl.sh start`.

Each start writes a notice to `~/lsv_runs/notifications.txt` with how long the service was down. Without a UPS,
the cycles in between are lost; `summary.txt` lists the gaps.

## Viewing the results

Everything is in `~/lsv_runs`, and it stays there when the service stops. Only the web address below needs the
service running.

### While it runs

- **At a glance:** `lsv/host/lsvctl.sh status`. It shows the last cycle's time and the board. Per currency, it
  shows where the marks came from and their rms against the desk's.
- **Alerts and notices:** `less +G ~/lsv_runs/notifications.txt` (the newest at the end). Each entry starts with a
  line `==== <time> UTC  <subject>`, so `grep '^====' ~/lsv_runs/notifications.txt` lists them. The file gets:
  - alerts: new, still on after 6 hours, or cleared;
  - a notice at each start, with how long the service was down;
  - a summary of the day after 08:30 UTC. If that summary is missing, the computer was down.
- **The run so far:** `lsv/host/lsvctl.sh summary`. It reads the tables below and prints, per currency:
  - the cycles and the gaps between them;
  - how often the engine's numbers were published, and why not;
  - the marks against the desk's (rms: median, 95 %, worst), the stochastic part, the cycle times, the problems;
  - the reference products, the deep checks and the latest greeks.

  It ends with the disk used and free. The service also writes the same into `~/lsv_runs/summary.txt` every hour.
- **Each cycle as it comes:** `lsv/host/lsvctl.sh log` follows `service.log`. It has one line a cycle per currency
  (the quotes, the marks' rms and max against the desk's, the quotes inside bid..ask, the cycle's time). It also
  has the hourly greeks and deep checks, the alerts, the warnings and the refits.
- **The marks themselves:** every cycle's `<date>/<CUR>/<HHMM>_quotes.csv` has every quote's bid, ask, desk and
  LSV vol, and the LSV price. To open the newest in a spreadsheet:

      localc "$(ls -t ~/lsv_runs/*/BTC/*_quotes.csv | head -1)"

- **For programs, or a browser on this computer:** `http://127.0.0.1:8765/health` and
  `http://127.0.0.1:8765/latest/BTC` (or `ETH`). They serve `health.json` and `latest_<CUR>.json`: the cycle's
  numbers, the stochastic part, the engine's status, every quote, the reference products and the problems. From
  another computer, forward the port with `ssh -L 8765:127.0.0.1:8765 <this computer>` and use the same addresses
  there.
- **Paper trading:** `python3 -s lsv/host/paper.py deribit status` and `alpaca status` (`docs/paper.md`);
  `lsvctl.sh status` shows a line for each account. While the Alpaca account holds stock options, the service
  marks them every third cycle: the desk's Black-Scholes American marks and, on the board, the LSV engine's
  American prices (`http://127.0.0.1:8765/latest/ALPACA`; `--equity-marks desk` for the desk's alone, `none`
  for neither, `--equity-every N` cycles). The chains are Alpaca's quotes; `--equity-quotes cboe` takes Cboe's
  delayed chains instead (`docs/paper.md`).
- **Charts:** open a table in LibreOffice Calc, e.g. `localc ~/lsv_runs/BTC_cycles.csv`, select `snapshot_utc`
  and `rms`, then Insert > Chart. Close it without saving, because the service keeps appending to the file.

### Afterwards

The files stay where they are; only the web address stops with the service.

- `lsv/host/lsvctl.sh summary` summarizes the whole run from its tables, at any time. Without the script:
  `python3 -s lsv/host/run_summary.py --dir ~/lsv_runs --print`.
- The tables and the snapshots open as above.
- A past snapshot can be priced again on the board, for instance to price a new product on that cycle's surface.
  The snapshot keeps the desk surface (`_surface.json`). That cycle's stochastic part is in its line of
  `<CUR>_cycles.csv`, in the columns kappa to v0:

      H=$(grep "^[^,]*,2026-10-12T23:32" ~/lsv_runs/BTC_cycles.csv | cut -d, -f11-15)
      python3 -s lsv/host/price_lsv.py --surface ~/lsv_runs/2026-10-12/BTC/2332_surface.json --heston "$H"
      python3 -s lsv/host/products_lsv.py --surface ~/lsv_runs/2026-10-12/BTC/2332_surface.json --heston "$H" \
          barrier --days 28 --lo 0.90 --strikes 1.0 --put --greeks

  This was tested on that snapshot. The chain came back with the published marks: rms 0.013 over the 387
  two-sided quotes, and the same clock count. The 28-day down-and-out put came back with the published no-touch
  (0.73786) and knock-out (0.008642). While the service runs, these commands wait for the end of its cycle
  (*Using the board while it runs*).

### What each file holds

All of these are in `~/lsv_runs`:
- `notifications.txt` and `summary.txt`: above.
- `<CUR>_cycles.csv`: one line a cycle. It has:
  - the times and the counts;
  - the stochastic part (kappa, theta, xi, rho, v0) and what was done with it;
  - the marks against the desk's (median, rms, max, quotes inside);
  - the engine's status, `lsv_ok` (1: the engine's numbers were published) and the problems.
- `<CUR>_products.csv`: the three reference barrier options every cycle: spot, forward, vanilla, knock-out,
  knock-in, no-touch.
- `<CUR>_greeks.csv` (hourly): their delta and gamma under sticky strike and sticky moneyness.
- `<CUR>_deep.csv` (hourly): the engine against float64, and the no-touch against a Monte Carlo.
- `<CUR>_heston.json`: the stochastic part held now, its fit and the reason.
- `latest_<CUR>.json` and `health.json`: the latest cycle, replaced in one step.
- `<date>/<CUR>/<HHMM>_chain.csv`, `_surface.json`, `_quotes.csv`: every snapshot as fetched, its desk surface,
  and the marks. Together they take 110-130 MB a day.
- `paper/`: the paper accounts the service looks at every cycle (`docs/paper.md`): the Deribit one's
  `account.json`, `trades.csv`, `marks.csv` and `equity.csv`; Alpaca's `alpaca_equity.csv`,
  `alpaca_positions.csv` and `alpaca_marks.csv` (the stock options' marks; the latest in `latest_ALPACA.json`).
- `service.log`: everything it did; `stdout.log`: its console output.

## Using the board while it runs

Programs that use the board take turns (`lsvfpga/session.py`): `products_lsv.py`, `price_lsv.py`, the checks. The
service holds the board for a cycle only, so a tool started meanwhile waits for the cycle to end and then runs. A
tool that keeps the board longer than 60 s makes the service publish the desk surface's marks alone for that
cycle, with a warning.

To load another bitstream, such as the Bates build, stop the service first. Its `--program` would load the LSV
bitstream again on its next cycle.

## When something is wrong

- **It stopped by itself.** Look at the end of `~/lsv_runs/stdout.log` and `service.log`, then
  `lsvctl.sh start`. Installed, systemd restarts it after 30 s.
- **"the board does not answer".** Check the board's USB cables and power. `--program` reloads the bitstream when
  the board answers as another build or not at all; by hand:
  `~/intelFPGA_lite/24.1std/quartus/bin/quartus_pgm -c 1 -m jtag -o "p;lsv/quartus/output_files/lsv_c5g.sof"`.
- **"the board is busy".** Another program holds it. `lsvctl.sh status` and `service.log` name the holder's PID.
- **Alerts about the marks** (`the marks are off`, an engine flag). The cycle published the desk surface's marks
  and left the engine's numbers out; `summary.txt` counts how often this happens.
- **"a march's final marginal does not hold its mass"** (an alert). The march conserves its mass to the last bit,
  so a word was lost on the link or the device misbehaved; the cycle published the desk's marks. Again and again:
  reload the bitstream, and over Wi-Fi look at the module's page for lost bytes. The warnings next to it (the
  marginal off the forward, negative mass, static arbitrage in the prices) need no reference either
  (`lsv/README.md`, *Checks that need no reference*).
- **Disk.** 110-130 MB a day; `lsvctl.sh summary` reports the space left.
