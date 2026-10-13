#!/usr/bin/env bash
# The LSV desk service (lsv/host/lsv_service.py): start, stop, status, and a permanent install.
# lsv/docs/service.md explains each step.
#
#   lsv/host/lsvctl.sh status      # running? its last cycle, the board, the notifications
#   lsv/host/lsvctl.sh start       # in the background, until stopped or the computer restarts
#   lsv/host/lsvctl.sh stop        # the service and its deep-check worker (its whole process group)
#   lsv/host/lsvctl.sh restart
#   lsv/host/lsvctl.sh log         # follow its log
#   lsv/host/lsvctl.sh summary     # the run so far, from its tables (also after it stopped)
#   lsv/host/lsvctl.sh unit        # print the systemd unit `install` would write
#   lsv/host/lsvctl.sh install     # permanently: now, at every boot (even with nobody logged in), after a crash
#   lsv/host/lsvctl.sh uninstall   # back to starting it by hand
#
# Settings (environment): LSV_DIR (~/lsv_runs), LSV_PORT (auto), LSV_HTTP (8765), LSV_EVERY (5 minutes).
set -u
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
DIR="${LSV_DIR:-$HOME/lsv_runs}"
PORT="${LSV_PORT:-auto}"
HTTP="${LSV_HTTP:-8765}"
EVERY="${LSV_EVERY:-5}"
UNIT=lsv_service
UNIT_FILE="$HOME/.config/systemd/user/$UNIT.service"
PIDF="$DIR/service.pid"
ARGS=(--cur BTC,ETH --every "$EVERY" --dir "$DIR" --http "$HTTP" --port "$PORT" --program
      --notify-file "$DIR/notifications.txt")

installed() { [ -f "$UNIT_FILE" ] && systemctl --user is-enabled "$UNIT" >/dev/null 2>&1; }

pgids() {   # the process groups of every running service started with this --dir (by this script or not)
    local p
    for p in $(pgrep -f "^(/usr/bin/)?python3 (tools/spread.py -- (/usr/bin/)?python3 )?-s lsv/host/lsv_service.py .*--dir $DIR( |$)"); do
        ps -o pgid= -p "$p" 2>/dev/null | tr -d ' '
    done | sort -u
}

status() {
    if installed; then
        echo "installed permanently (systemd user unit $UNIT): $(systemctl --user is-active "$UNIT")"
    else
        echo "not installed permanently: it runs only when started (lsvctl.sh start)"
    fi
    local g; g="$(pgids)"
    if [ -n "$g" ]; then
        echo "running: process group(s) $(echo $g), since $(ps -o lstart= -p "$(echo "$g" | head -1)" 2>/dev/null)"
    else
        echo "not running"
    fi
    if [ -f "$DIR/health.json" ]; then
        python3 - "$DIR/health.json" <<'EOF'
import json, sys, datetime as dt
h = json.load(open(sys.argv[1]))
t = dt.datetime.fromisoformat(h["updated"])
age = (dt.datetime.now(dt.timezone.utc) - t).total_seconds() / 60
print(f"last cycle written {h['updated'][:16].replace('T', ' ')} UTC, {age:.0f} min ago; board "
      f"{'answering' if h.get('board', {}).get('ok') else 'not available'}")
for c, v in h.get("currencies", {}).items():
    m = v.get("marks") or {}
    what = (f"the engine's numbers, rms {m['rms']:.3f} vol pts" if v.get("lsv_ok") and m.get("rms") is not None
            else v.get("marks_source", ""))
    probs = "; ".join(f"{p['level']}: {p['message']}" for p in v.get("problems", []))
    print(f"  {c} {v.get('snapshot_utc', '')[11:16]} UTC: {what}" + (f"  [{probs}]" if probs else ""))
EOF
    fi
    [ -f "$DIR/notifications.txt" ] && echo "notifications: $(grep -c '^==== ' "$DIR/notifications.txt") in" \
        "$DIR/notifications.txt (the last: $(grep '^==== ' "$DIR/notifications.txt" | tail -1 | cut -c6-))"
    [ -f "$DIR/summary.txt" ] && echo "the run so far: $DIR/summary.txt"
    [ -f "$DIR/paper/equity.csv" ] && tail -1 "$DIR/paper/equity.csv" | awk -F, '{printf "paper (Deribit): equity %.2f USDC, P&L %+.2f, %d position(s), %d open order(s) (%s UTC)\n", $4, $5, $10, $11, substr($1, 12, 5)}'
    [ -f "$DIR/paper/alpaca_equity.csv" ] && tail -1 "$DIR/paper/alpaca_equity.csv" | awk -F, '{printf "paper (Alpaca): equity %.2f USD, %d position(s), %d open order(s) (%s UTC)\n", $2, $7, $8, substr($1, 12, 5)}'
    return 0
}

start() {
    if installed; then
        systemctl --user start "$UNIT" && echo "started (systemd)"; return
    fi
    if [ -n "$(pgids)" ]; then
        echo "already running (lsvctl.sh status)"; return
    fi
    mkdir -p "$DIR"
    cd "$REPO" || exit 1
    # its own session and process group (setsid), so that stop can end it with its worker
    setsid nohup python3 tools/spread.py -- python3 -s lsv/host/lsv_service.py "${ARGS[@]}" \
        >> "$DIR/stdout.log" 2>&1 < /dev/null &
    echo $! > "$PIDF"
    sleep 3
    if [ -n "$(pgids)" ]; then
        echo "started: process group $(cat "$PIDF"); its log $DIR/service.log, the first cycle within a minute or two"
    else
        echo "it did not start: the end of $DIR/stdout.log:"; tail -5 "$DIR/stdout.log"; return 1
    fi
}

stop() {
    if installed; then
        systemctl --user stop "$UNIT" && echo "stopped (systemd)"; return
    fi
    local g; g="$(pgids)"
    if [ -z "$g" ]; then
        echo "not running"; rm -f "$PIDF"; return
    fi
    local x
    for x in $g; do kill -TERM -- "-$x" 2>/dev/null; done
    for _ in $(seq 1 40); do
        [ -z "$(pgids)" ] && break
        sleep 0.5
    done
    for x in $g; do kill -KILL -- "-$x" 2>/dev/null; done      # whatever is left of those groups
    rm -f "$PIDF"
    echo "stopped"
}

unit() {    # the repository's unit, with this repository and these settings in it
    sed -e "s#^WorkingDirectory=.*#WorkingDirectory=$REPO#" \
        -e "s#^ExecStart=.*#ExecStart=/usr/bin/python3 tools/spread.py -- /usr/bin/python3 -s lsv/host/lsv_service.py ${ARGS[*]}#" \
        "$REPO/lsv/host/lsv_service.service"
}

install() {
    if [ -n "$(pgids)" ] && ! installed; then
        echo "stopping the service started by hand first (two would take turns at the board)"; stop
    fi
    mkdir -p "$(dirname "$UNIT_FILE")" "$DIR"
    unit > "$UNIT_FILE"
    systemctl --user daemon-reload
    systemctl --user enable --now "$UNIT"
    if loginctl enable-linger "$USER" 2>/dev/null; then
        echo "lingering on: the service starts at boot without anyone logging in"
    else
        echo "could not turn lingering on; ask an administrator to run: sudo loginctl enable-linger $USER"
        echo "(until then it starts when $USER logs in)"
    fi
    sleep 3
    status
}

uninstall() {
    if [ -f "$UNIT_FILE" ]; then
        systemctl --user disable --now "$UNIT"
        rm -f "$UNIT_FILE"
        systemctl --user daemon-reload
        echo "uninstalled: lsvctl.sh start runs it by hand again (lingering stays on: loginctl disable-linger $USER)"
    else
        echo "not installed"
    fi
}

case "${1:-status}" in
    status) status ;;
    start) start ;;
    stop) stop ;;
    restart) stop; start ;;
    log) tail -n 20 -f "$DIR/service.log" ;;
    summary) cd "$REPO" && python3 -s lsv/host/run_summary.py --dir "$DIR" --every "$EVERY" --print ;;
    unit) unit ;;
    install) install ;;
    uninstall) uninstall ;;
    *) sed -n '2,15p' "$0"; exit 2 ;;
esac
