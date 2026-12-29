#!/bin/bash
# vidscope desktop app launcher. The Dock app (~/Applications/vidscope.app, built by
# app/install-app.sh) only calls this script.
#
#   open   start the local server if it isn't running, then open the window
#   alive  exit 0 if the server's process is running
#   busy   print "yes" if an analysis is running
#   stop   stop the server (a running analysis stops)
#
# The server listens on 127.0.0.1 only. Its random key for this launch is in
# ~/.vidscope/app/session-<port>.json (readable by you only); the window gets it in
# its address, and nothing else does.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
PY="${VIDSCOPE_PY:-$HOME/.vidscope/venv/bin/python}"
PORT="${VIDSCOPE_APP_PORT:-8765}"
APPDIR="$HOME/.vidscope/app"
mkdir -p "$APPDIR"
chmod 700 "$APPDIR"
SESSION="$APPDIR/session-$PORT.json"
LOG="$APPDIR/server.log"

field() { "$PY" -c 'import json,sys
try: print(json.load(open(sys.argv[1])).get(sys.argv[2],""), end="")
except Exception: pass' "$SESSION" "$1"; }
ping() { curl -fsS --max-time 2 "http://127.0.0.1:$PORT/ping" >/dev/null 2>&1; }

ready() {
  for _ in $(seq 1 75); do
    if ping && [ -s "$SESSION" ]; then return 0; fi
    sleep 0.2
  done
  echo "the vidscope server didn't answer; see ~/.vidscope/app/server.log" >&2
  exit 1
}

start() {
  pid="$(field pid)"
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then ready; return 0; fi
  if [ -f "$LOG" ]; then tail -n 2000 "$LOG" >"$LOG.tmp" && mv "$LOG.tmp" "$LOG"; fi
  set -m
  VIDSCOPE_APP_PORT="$PORT" nohup "$PY" "$HERE/server.py" >>"$LOG" 2>&1 </dev/null &
  disown || true
  ready
}

open_window() {
  local url="http://127.0.0.1:$PORT/#t=$(field token)"
  if [ -d "/Applications/Google Chrome.app" ]; then
    open -na "Google Chrome" --args --app="$url" --window-size=1500,960
  else
    open "$url"
  fi
}

case "${1:-open}" in
  open) start; open_window ;;
  alive) pid="$(field pid)"; [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null ;;
  busy)
    "$PY" -c 'import json,os,sys
p=os.path.expanduser(os.environ.get("VIDSCOPE_OUT","~/vidscope"))+"/_jobs/jobs.json"
try: print("yes" if any(j.get("state")=="running" for j in json.load(open(p))) else "", end="")
except Exception: pass' ;;
  stop)
    pid="$(field pid)"
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      kill -TERM "$pid"
      for _ in $(seq 1 50); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
    fi ;;
  *) echo "usage: app/launch.sh open|alive|busy|stop" >&2; exit 2 ;;
esac
