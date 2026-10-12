# Running the LSV service

`lsv/host/lsv_service.py` marks the BTC and ETH option chains every 5 minutes on the FPGA and records everything in
`~/lsv_runs`. `lsv/host/lsvctl.sh` starts it, stops it, reports on it and installs it permanently. Every command
below runs from the repository (`~/Downloads/heston-fpga`).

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

## Where the results are

All of these are in `~/lsv_runs`:
- `notifications.txt` gets:
  - alerts: new, still on after 6 hours, or cleared;
  - a notice at each start;
  - a summary of the day after 08:30 UTC. If that summary is missing, the computer was down.
- `summary.txt`: the run so far, rewritten hourly (`python3 -s lsv/host/run_summary.py --print` makes it now):
  - cycles and gaps;
  - how often the engine's numbers were published, and why not;
  - mark quality and the stochastic part;
  - the reference products, the deep checks and the latest greeks.
- `latest_BTC.json`, `latest_ETH.json` and `health.json` hold the latest cycle. They are also served at
  `http://127.0.0.1:8765/latest/BTC` and `/health`.
- The tables, one line per cycle or check: `<CUR>_cycles.csv`, `<CUR>_products.csv`, `<CUR>_greeks.csv` (hourly)
  and `<CUR>_deep.csv` (hourly).
- Every snapshot: `<date>/<CUR>/<HHMM>_chain.csv`, `_surface.json`, `_quotes.csv`, about 130 MB a day.
- `service.log` holds everything it did; `stdout.log` its console output.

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
- **Disk.** About 130 MB a day; `summary.txt` reports the space left.
