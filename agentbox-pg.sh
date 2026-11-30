#!/usr/bin/env bash
# agentbox-pg: a throwaway PostgreSQL 16 for test suites (README §PostgreSQL for tests).
#
# The pod can't run Docker (no privileged mode, no socket), so suites that would start a
# Postgres container (jarvis-voice's testcontainers fixture) get this instead: one
# instance per user, run as that user from the image's postgresql-16, listening on
# 127.0.0.1 only, trust auth, durability off. Its data is scratch and lives under
# $AGENTBOX_PG_DIR (default ${TMPDIR:-/tmp}/agentbox-pg-<uid>, the pod's /tmp emptyDir).
#
#   agentbox-pg start            # initialise on first use, start, print the URL
#   agentbox-pg run make test-all   # start, export the variables below, run the command
#   eval "$(agentbox-pg env)"    # PGHOST PGPORT PGUSER PGDATABASE JARVIS_LIVE_TEST_DATABASE_URL
#   agentbox-pg status | url | stop | destroy
set -euo pipefail

PG_BINDIR=${AGENTBOX_PG_BINDIR:-/usr/lib/postgresql/16/bin}
PG_DIR=${AGENTBOX_PG_DIR:-${TMPDIR:-/tmp}/agentbox-pg-$(id -u)}
PG_PORT=${AGENTBOX_PG_PORT:-5432}
DATA=$PG_DIR/data
MARKER=$PG_DIR/.agentbox-pg
LOG=$PG_DIR/postgres.log
HOST=127.0.0.1
PROC=${AGENTBOX_PG_PROC:-/proc}

die() {
  printf 'agentbox-pg: %s\n' "$*" >&2
  exit 1
}

usage() {
  printf 'usage: agentbox-pg start|stop|status|url|env|destroy|run <command> [args...]\n' >&2
  exit 2
}

# Checked before anything is created: the path goes into postgresql.conf as a quoted
# string, and a Unix socket path (dir + "/.s.PGSQL.<port>") must fit in 107 bytes.
check_settings() {
  case $PG_PORT in
    '' | *[!0-9]*) die "AGENTBOX_PG_PORT must be a number, got '$PG_PORT'" ;;
  esac
  if [ "$PG_PORT" -lt 1 ] || [ "$PG_PORT" -gt 65535 ]; then
    die "AGENTBOX_PG_PORT must be 1-65535, got $PG_PORT"
  fi
  case $PG_DIR in
    /*) ;;
    *) die "AGENTBOX_PG_DIR must be an absolute path, got '$PG_DIR'" ;;
  esac
  case $PG_DIR in
    *[\'\"\\[:space:]]*) die "AGENTBOX_PG_DIR must not contain quotes, backslashes or whitespace" ;;
  esac
  if [ "${#PG_DIR}" -gt 90 ]; then
    die "AGENTBOX_PG_DIR is too long for a Unix socket path (${#PG_DIR} > 90 bytes)"
  fi
  PG_USER=$(id -un 2>/dev/null) || die "uid $(id -u) has no user name; initdb needs one"
}

initialized() { [ -f "$DATA/PG_VERSION" ]; }

# pg_ctl status only asks whether postmaster.pid's PID is alive. The pod's /tmp outlives an
# agent-container restart, and every process in the pod is ours, so after a restart that PID
# can be an unrelated process (pg_ctl stop would signal it). It is our server only if that
# process is a postgres.
running() {
  initialized && "$PG_BINDIR/pg_ctl" -D "$DATA" status >/dev/null 2>&1 || return 1
  local pid
  pid=$(sed -n 1p "$DATA/postmaster.pid" 2>/dev/null)
  case $pid in '' | *[!0-9]*) return 1 ;; esac
  [ "$(cat "$PROC/$pid/comm" 2>/dev/null)" = postgres ]
}

# The port the running server listens on (postmaster.pid line 4), else the configured one.
port() {
  local p=""
  if running && [ -r "$DATA/postmaster.pid" ]; then
    p=$(sed -n 4p "$DATA/postmaster.pid")
  fi
  case $p in
    '' | *[!0-9]*) printf '%s\n' "$PG_PORT" ;;
    *) printf '%s\n' "$p" ;;
  esac
}

url() { printf 'postgresql://%s@%s:%s/postgres\n' "$PG_USER" "$HOST" "$(port)"; }

init() {
  [ -x "$PG_BINDIR/initdb" ] || die "no initdb in $PG_BINDIR (set AGENTBOX_PG_BINDIR)"
  # Never adopt a directory someone else made: destroy deletes what holds the marker.
  if [ -e "$PG_DIR" ] && [ ! -e "$MARKER" ] && [ -n "$(ls -A "$PG_DIR" 2>/dev/null)" ]; then
    die "$PG_DIR exists and is not an agentbox-pg directory; set AGENTBOX_PG_DIR elsewhere"
  fi
  if [ -e "$DATA" ] && [ -n "$(ls -A "$DATA" 2>/dev/null)" ]; then
    die "$DATA is not an initialised cluster; run 'agentbox-pg destroy' first"
  fi
  (umask 077 && mkdir -p "$PG_DIR")
  chmod 0700 "$PG_DIR"
  : >"$MARKER"
  if ! "$PG_BINDIR/initdb" -D "$DATA" -U "$PG_USER" --auth=trust -E UTF8 --no-locale \
    >"$PG_DIR/initdb.log" 2>&1; then
    tail -n 20 "$PG_DIR/initdb.log" >&2
    die "initdb failed; log: $PG_DIR/initdb.log"
  fi
  # Loopback only, socket in our own 0700 directory, and no fsync: the data is scratch.
  cat >>"$DATA/postgresql.conf" <<EOF

# agentbox-pg
listen_addresses = '$HOST'
unix_socket_directories = '$PG_DIR'
fsync = off
synchronous_commit = off
full_page_writes = off
EOF
}

cmd_start() {
  [ -x "$PG_BINDIR/pg_ctl" ] || die "no PostgreSQL server in $PG_BINDIR (set AGENTBOX_PG_BINDIR)"
  initialized || init
  if ! running; then
    # Left by a server that died with its container: postgres refuses to start while their
    # PID is alive, and here it may be anything's.
    rm -f -- "$DATA/postmaster.pid" "$PG_DIR"/.s.PGSQL.*.lock
    if ! "$PG_BINDIR/pg_ctl" -D "$DATA" -l "$LOG" -w -t 60 -o "-p $PG_PORT" start >/dev/null; then
      [ -r "$LOG" ] && tail -n 20 "$LOG" >&2
      die "start failed; log: $LOG"
    fi
  fi
  url
}

cmd_stop() {
  if running; then
    "$PG_BINDIR/pg_ctl" -D "$DATA" -m fast -w -t 60 stop >/dev/null
    printf 'agentbox-pg: stopped\n'
  else
    printf 'agentbox-pg: not running\n'
  fi
}

cmd_status() {
  if running; then
    printf 'agentbox-pg: running on %s:%s, data %s\n' "$HOST" "$(port)" "$DATA"
  elif initialized; then
    printf 'agentbox-pg: stopped, data %s\n' "$DATA"
    exit 3
  else
    printf 'agentbox-pg: not initialised (%s)\n' "$PG_DIR"
    exit 3
  fi
}

cmd_env() {
  local p
  p=$(port)
  printf 'export PGHOST=%s PGPORT=%s PGUSER=%q PGDATABASE=postgres\n' "$HOST" "$p" "$PG_USER"
  printf 'export JARVIS_LIVE_TEST_DATABASE_URL=%q\n' "$(url)"
}

cmd_destroy() {
  [ -e "$PG_DIR" ] || {
    printf 'agentbox-pg: nothing to destroy (%s)\n' "$PG_DIR"
    return 0
  }
  [ -e "$MARKER" ] || die "$PG_DIR is not an agentbox-pg directory; not deleting it"
  if running; then
    "$PG_BINDIR/pg_ctl" -D "$DATA" -m immediate -w -t 60 stop >/dev/null
  fi
  rm -rf -- "$PG_DIR"
  printf 'agentbox-pg: destroyed %s\n' "$PG_DIR"
}

cmd_run() {
  [ "$#" -gt 0 ] || usage
  cmd_start >/dev/null
  PGHOST=$HOST PGPORT=$(port) PGUSER=$PG_USER PGDATABASE=postgres JARVIS_LIVE_TEST_DATABASE_URL=$(url)
  export PGHOST PGPORT PGUSER PGDATABASE JARVIS_LIVE_TEST_DATABASE_URL
  exec "$@"
}

main() {
  [ "$#" -gt 0 ] || usage
  local cmd=$1
  shift
  check_settings
  case $cmd in
    start) cmd_start ;;
    stop) cmd_stop ;;
    status) cmd_status ;;
    url) url ;;
    env) cmd_env ;;
    destroy) cmd_destroy ;;
    run) cmd_run "$@" ;;
    *) usage ;;
  esac
}

main "$@"
