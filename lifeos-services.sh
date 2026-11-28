#!/usr/bin/env bash
# lifeos-services.sh: LifeOS's core background services, for a pod with no systemd.
# README §LifeOS. Started by entrypoint.sh (start_lifeos) after sshd; stopped by its shutdown().
#
# LifeOS installs these as launchd jobs (macOS) or systemd --user units (Linux). The pod's
# PID 1 is the entrypoint and `systemctl --user` is offline, so `/LifeOS setup` here records
# them as declined in ~/.claude/LIFEOS/USER/CONFIG/services.json (so Doctor and the
# integrity check do not report them missing) and this script runs them instead, with the
# same commands, working dirs, environment and cadence as the shipped unit files:
#
#   pulse              bun run pulse.ts in LIFEOS/PULSE, restarted 30 s after it exits
#                      (com.lifeos.pulse.service: Restart=on-failure, RestartSec=30). Pulse
#                      runs its own cron jobs from PULSE.toml / PULSE.user.toml, and serves
#                      the dashboard on 127.0.0.1:31337 only.
#   conduit            bun PULSE/Conduit/conduit.ts capture, every pollIntervalSec from
#                      USER/CONDUIT/config.json (120), and once at start.
#   conduit-insight    bun PULSE/Conduit/BuildInsight.ts, hourly, and once at start.
#   deriver            bun run TOOLS/LearningPatternSynthesis.ts --hypothesize in ~/.claude,
#                      daily at 03:00 (pod time).
#   modelsync          bun TOOLS/ModelSync.ts --daily in ~/.claude, daily at 05:10, and once
#                      on a volume that has never synced (InstallModelSync's first sync).
#   Not run: the Pulse menu-bar app (macOS only).
#
# Timed jobs are checked every LIFEOS_TICK seconds. Each runs in the background under its
# own flock, so a slow insight build never delays a Conduit poll and a job never overlaps
# itself. A job's start time is stamped in LIFEOS_STATE_DIR on the home volume before it
# runs, so a pod restart does not rerun a daily job and a failing job is not retried until
# its next slot. Output goes to the log files the unit files name.
#
# Settings (env, with defaults):
#   LIFEOS_ROOT       the LifeOS runtime ($HOME/.claude/LIFEOS). No PULSE/pulse.ts there:
#                     LifeOS is not installed, one line is logged and the script exits 0.
#   LIFEOS_BUN        bun (the one on PATH, else $HOME/.bun/bin/bun)
#   LIFEOS_STATE_DIR  last-run stamps and locks ($HOME/.local/state/agentbox/lifeos)
#   LIFEOS_TICK       seconds between schedule checks (60)
#   LIFEOS_PULSE      off: don't run Pulse; the timed jobs still run (default on)
#   LIFEOS_JOBS       off: don't run the timed jobs (default on)
set -uo pipefail

: "${HOME:=/home/agent}"
LIFEOS_ROOT=${LIFEOS_ROOT:-$HOME/.claude/LIFEOS}
LIFEOS_BUN=${LIFEOS_BUN:-$(command -v bun 2>/dev/null || printf '%s' "$HOME/.bun/bin/bun")}
LIFEOS_STATE_DIR=${LIFEOS_STATE_DIR:-$HOME/.local/state/agentbox/lifeos}
LIFEOS_TICK=${LIFEOS_TICK:-60}
LIFEOS_PULSE=${LIFEOS_PULSE:-on}
LIFEOS_JOBS=${LIFEOS_JOBS:-on}

PULSE_DIR=$LIFEOS_ROOT/PULSE
OBS_DIR=$LIFEOS_ROOT/MEMORY/OBSERVABILITY
CONDUIT_CONFIG=$LIFEOS_ROOT/USER/CONDUIT/config.json
CONDUIT_LOGS=$LIFEOS_ROOT/USER/CONDUIT/logs
# The unit files' PATH: bun's dir first, then the image's.
export PATH="$(dirname "$LIFEOS_BUN"):$HOME/.local/bin:$PATH"

pulse_pid="" stopping=0

log() { printf 'agentbox: lifeos %s\n' "$*"; }

stamp_file() { printf '%s/%s.last' "$LIFEOS_STATE_DIR" "$1"; }

last_run() {  # <job>: epoch seconds of its last start, 0 if never
  local v
  v=$(cat "$(stamp_file "$1")" 2>/dev/null || true)
  [[ $v =~ ^[0-9]+$ ]] && printf '%s' "$v" || printf '0'
}

conduit_interval() {  # pollIntervalSec from Conduit's config, 120 when unset or not a positive integer
  local v
  v=$(jq -r '.pollIntervalSec // empty' "$CONDUIT_CONFIG" 2>/dev/null || true)
  [[ $v =~ ^[0-9]+$ ]] && ((v > 0)) && printf '%s' "$v" || printf '120'
}

due_every() {  # <job> <seconds> <now>: never run, or last start at least <seconds> ago
  local last
  last=$(last_run "$1")
  ((last == 0 || $3 - last >= $2))
}

due_daily() {  # <job> <HH:MM> <now>: today's HH:MM has passed and the last start is before it
  local slot
  slot=$(date -d "today $2" +%s) || return 1
  (($3 >= slot && $(last_run "$1") < slot))
}

run_job() {  # <job> <cwd> <log> <cmd...>: stamp, then run in the background under the job's lock
  local job=$1 cwd=$2 out=$3
  shift 3
  date +%s >"$(stamp_file "$job")"
  mkdir -p "$(dirname "$out")"
  (
    trap - TERM INT
    cd "$cwd" || exit 1
    exec 9>"$LIFEOS_STATE_DIR/$job.lock"
    if ! flock -n 9; then printf 'agentbox: lifeos %s still running, skipped\n' "$job" >>"$out"; exit 0; fi
    rc=0
    "$@" >>"$out" 2>&1 </dev/null || rc=$?
    ((rc == 0)) || printf 'agentbox: lifeos %s exited %s (log %s)\n' "$job" "$rc" "$out"
  ) &
}

tick() {  # run every timed job that is due
  local now
  now=$(date +%s)
  if due_every conduit "$(conduit_interval)" "$now"; then
    run_job conduit "$HOME/.claude" "$CONDUIT_LOGS/conduit.out.log" \
      "$LIFEOS_BUN" "$PULSE_DIR/Conduit/conduit.ts" capture
  fi
  if due_every conduit-insight 3600 "$now"; then
    run_job conduit-insight "$HOME/.claude" "$CONDUIT_LOGS/conduit-insight.out.log" \
      "$LIFEOS_BUN" "$PULSE_DIR/Conduit/BuildInsight.ts"
  fi
  if due_daily deriver 03:00 "$now"; then
    run_job deriver "$HOME/.claude" "$OBS_DIR/deriver.log" \
      "$LIFEOS_BUN" run "$LIFEOS_ROOT/TOOLS/LearningPatternSynthesis.ts" --hypothesize
  fi
  if [[ $(last_run modelsync) == 0 ]] || due_daily modelsync 05:10 "$now"; then
    run_job modelsync "$HOME/.claude" "$OBS_DIR/model-sync-launchd.log" \
      env LIFEOS_NOTIFICATION_CHANNEL=headless "$LIFEOS_BUN" "$LIFEOS_ROOT/TOOLS/ModelSync.ts" --daily
  fi
}

supervise_pulse() {  # run Pulse in the foreground; restart it 30 s after it exits
  local pid="" rc
  trap 'if [[ -n $pid ]]; then kill -TERM "$pid" 2>/dev/null; fi; exit 0' TERM INT
  mkdir -p "$PULSE_DIR/logs"
  while :; do
    (cd "$PULSE_DIR" && exec "$LIFEOS_BUN" run pulse.ts \
       >>"$PULSE_DIR/logs/pulse-stdout.log" 2>>"$PULSE_DIR/logs/pulse-stderr.log" </dev/null) &
    pid=$!
    log "pulse started (pid $pid, http://127.0.0.1:31337)"
    rc=0
    wait "$pid" || rc=$?
    pid=""
    log "pulse exited ($rc); restarting in 30s (log $PULSE_DIR/logs/pulse-stderr.log)"
    sleep 30 &
    wait $! || true
  done
}

stop() {
  trap - TERM INT
  stopping=1
  if [[ -n $pulse_pid ]]; then kill -TERM "$pulse_pid" 2>/dev/null || true; fi
  # Jobs in flight: their process groups are ours, so TERM every child.
  pkill -TERM -P $$ 2>/dev/null || true
  wait 2>/dev/null || true
  log "stopped"
  exit 0
}

main() {
  if [[ ! -f $PULSE_DIR/pulse.ts ]]; then
    log "not installed ($PULSE_DIR/pulse.ts missing; run /LifeOS setup in Claude Code); not started"
    exit 0
  fi
  if [[ ! -x $LIFEOS_BUN ]]; then
    log "not started: bun not found ($LIFEOS_BUN)"
    exit 0
  fi
  (umask 077 && mkdir -p "$LIFEOS_STATE_DIR") || { log "not started: cannot create $LIFEOS_STATE_DIR"; exit 0; }
  trap stop TERM INT
  log "bun $("$LIFEOS_BUN" --version 2>/dev/null || echo '?') at $LIFEOS_BUN, runtime $LIFEOS_ROOT ($(cat "$LIFEOS_ROOT/VERSION" 2>/dev/null || echo '?'))"
  if [[ $LIFEOS_PULSE == off ]]; then
    log "pulse off (LIFEOS_PULSE=off)"
  else
    ( supervise_pulse ) &
    pulse_pid=$!
  fi
  if [[ $LIFEOS_JOBS == off ]]; then
    log "timed jobs off (LIFEOS_JOBS=off)"
  else
    log "timed jobs: conduit every $(conduit_interval)s, conduit-insight hourly, deriver 03:00, modelsync 05:10"
  fi
  while ((!stopping)); do
    [[ $LIFEOS_JOBS == off ]] || tick
    sleep "$LIFEOS_TICK" &
    wait $! || true
  done
}

# Sourced (tests run the functions), main does not run.
if [[ ${BASH_SOURCE[0]} == "$0" ]]; then main "$@"; fi
