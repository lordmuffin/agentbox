"""agentbox-pg, the throwaway PostgreSQL for test suites (README §PostgreSQL for tests).

Run against fake initdb/pg_ctl that record their argv and keep postmaster.pid the way the
real ones do (line 4 is the port), so these tests need no PostgreSQL. The image build runs
the real binaries' --version; a real start was not part of these tests.
"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "agentbox-pg.sh"

FAKE_INITDB = r"""#!/bin/sh
echo "$@" >>"$FAKE_LOG.initdb"
while [ "$#" -gt 0 ]; do case $1 in -D) shift; d=$1 ;; esac; shift; done
mkdir -p "$d" && echo 16 >"$d/PG_VERSION" && echo "# conf" >"$d/postgresql.conf"
"""

FAKE_PG_CTL = r"""#!/bin/sh
echo "$@" >>"$FAKE_LOG.pg_ctl"
opts=""; d=""
while [ "$#" -gt 1 ]; do case $1 in -D) shift; d=$1 ;; -o) shift; opts=$1 ;; esac; shift; done
case $1 in
  status) [ -f "$d/postmaster.pid" ] ;;
  start) [ -n "$FAKE_START_FAIL" ] && exit 1
         port=${opts#-p }; printf '4242\n%s\n0\n%s\n' "$d" "$port" >"$d/postmaster.pid" ;;
  stop) rm -f "$d/postmaster.pid" ;;
esac
"""


class AgentboxPg(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name, body in (("initdb", FAKE_INITDB), ("pg_ctl", FAKE_PG_CTL)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.dir = self.tmp / "pg"
        self.log = self.tmp / "calls"
        # The fake pg_ctl's server is PID 4242; in this /proc it is a postgres.
        self.proc = self.tmp / "proc"
        (self.proc / "4242").mkdir(parents=True)
        (self.proc / "4242/comm").write_text("postgres\n")
        self.user = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()

    def run_pg(self, *args, **env):
        e = {"PATH": "/usr/bin:/bin", "AGENTBOX_PG_BINDIR": str(self.bin),
             "AGENTBOX_PG_DIR": str(self.dir), "AGENTBOX_PG_PROC": str(self.proc),
             "FAKE_LOG": str(self.log), **env}
        return subprocess.run(["bash", str(SCRIPT), *args], env=e, capture_output=True,
                              text=True, timeout=30)

    def calls(self, tool):
        f = Path(f"{self.log}.{tool}")
        return f.read_text().splitlines() if f.exists() else []

    def test_ships_executable(self):
        self.assertTrue(os.access(SCRIPT, os.X_OK))

    def test_start_initialises_once_and_prints_the_url(self):
        p = self.run_pg("start")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, f"postgresql://{self.user}@127.0.0.1:5432/postgres\n")
        init = self.calls("initdb")
        self.assertEqual(len(init), 1)
        self.assertIn(f"-U {self.user} --auth=trust -E UTF8 --no-locale", init[0])
        conf = (self.dir / "data/postgresql.conf").read_text()
        self.assertIn("listen_addresses = '127.0.0.1'", conf)
        self.assertIn(f"unix_socket_directories = '{self.dir}'", conf)
        self.assertIn("fsync = off", conf)
        self.assertEqual(self.dir.stat().st_mode & 0o777, 0o700)
        # Running already: no second initdb, no second start.
        p = self.run_pg("start")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(self.calls("initdb")), 1)
        self.assertEqual(sum(" start" in c for c in self.calls("pg_ctl")), 1)

    def test_a_stopped_cluster_is_restarted_not_reinitialised(self):
        self.run_pg("start")
        self.assertEqual(self.run_pg("stop").stdout, "agentbox-pg: stopped\n")
        p = self.run_pg("start", AGENTBOX_PG_PORT="55432")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(self.calls("initdb")), 1)
        self.assertTrue(p.stdout.endswith("@127.0.0.1:55432/postgres\n"), p.stdout)

    def test_url_and_env_report_the_running_port(self):
        self.run_pg("start", AGENTBOX_PG_PORT="55433")
        # The environment moved on; the server didn't.
        self.assertIn(":55433/", self.run_pg("url").stdout)
        env = self.run_pg("env").stdout
        self.assertIn("PGHOST=127.0.0.1 PGPORT=55433", env)
        self.assertIn(f"JARVIS_LIVE_TEST_DATABASE_URL=postgresql://{self.user}@127.0.0.1:55433/postgres",
                      env)

    def test_status_exit_codes(self):
        self.assertEqual(self.run_pg("status").returncode, 3)
        self.run_pg("start")
        p = self.run_pg("status")
        self.assertEqual(p.returncode, 0)
        self.assertIn("running on 127.0.0.1:5432", p.stdout)
        self.run_pg("stop")
        p = self.run_pg("status")
        self.assertEqual(p.returncode, 3)
        self.assertIn("stopped", p.stdout)

    def test_a_pid_reused_after_a_container_restart_is_not_the_server(self):
        # /tmp outlived the container; the old postmaster.pid's PID is now another process.
        self.run_pg("start")
        (self.proc / "4242/comm").write_text("claude\n")
        sock_lock = self.dir / ".s.PGSQL.5432.lock"
        sock_lock.write_text("4242\n")
        p = self.run_pg("status")
        self.assertEqual(p.returncode, 3)
        self.assertIn("stopped", p.stdout)
        # stop must not signal that process.
        self.assertEqual(self.run_pg("stop").stdout, "agentbox-pg: not running\n")
        self.assertFalse(any(c.endswith("stop") for c in self.calls("pg_ctl")))
        # start clears the stale lock files (postgres refuses them while the PID lives) and starts.
        p = self.run_pg("start")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(sock_lock.exists())
        self.assertEqual(sum(c.endswith(" start") for c in self.calls("pg_ctl")), 2)
        self.assertEqual(len(self.calls("initdb")), 1)

    def test_destroy_does_not_signal_a_reused_pid(self):
        self.run_pg("start")
        (self.proc / "4242/comm").write_text("claude\n")
        p = self.run_pg("destroy")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(any(c.endswith("stop") for c in self.calls("pg_ctl")))
        self.assertFalse(self.dir.exists())

    def test_run_exports_the_connection_and_execs(self):
        p = self.run_pg("run", "sh", "-c", 'echo "$JARVIS_LIVE_TEST_DATABASE_URL $PGHOST $PGPORT $PGUSER"')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout,
                         f"postgresql://{self.user}@127.0.0.1:5432/postgres 127.0.0.1 5432 {self.user}\n")
        p = self.run_pg("run", "sh", "-c", "exit 7")
        self.assertEqual(p.returncode, 7)

    def test_destroy_removes_only_its_own_directory(self):
        self.run_pg("start")
        p = self.run_pg("destroy")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(self.dir.exists())
        self.assertTrue(any("immediate" in c and c.endswith("stop") for c in self.calls("pg_ctl")))
        # A directory it didn't make is neither adopted nor deleted.
        self.dir.mkdir()
        (self.dir / "precious").write_text("x")
        for cmd in ("start", "destroy"):
            p = self.run_pg(cmd)
            self.assertEqual(p.returncode, 1, cmd)
            self.assertIn("not an agentbox-pg directory", p.stderr)
        self.assertTrue((self.dir / "precious").exists())

    def test_bad_settings_are_refused_before_anything_is_created(self):
        for env, msg in (({"AGENTBOX_PG_PORT": "54x"}, "must be a number"),
                         ({"AGENTBOX_PG_PORT": "70000"}, "1-65535"),
                         ({"AGENTBOX_PG_DIR": "relative/pg"}, "absolute path"),
                         ({"AGENTBOX_PG_DIR": str(self.tmp / "it's")}, "quotes"),
                         ({"AGENTBOX_PG_DIR": str(self.tmp / "a b")}, "whitespace"),
                         ({"AGENTBOX_PG_DIR": "/" + "x" * 95}, "too long")):
            p = self.run_pg("start", **env)
            self.assertEqual(p.returncode, 1, env)
            self.assertIn(msg, p.stderr)
        self.assertEqual(self.calls("initdb"), [])
        self.assertFalse(self.dir.exists())

    def test_failed_start_says_where_the_log_is(self):
        p = self.run_pg("start", FAKE_START_FAIL="1")
        self.assertEqual(p.returncode, 1)
        self.assertIn(f"start failed; log: {self.dir}/postgres.log", p.stderr)

    def test_missing_server_is_a_clear_error(self):
        p = self.run_pg("start", AGENTBOX_PG_BINDIR=str(self.tmp / "nowhere"))
        self.assertEqual(p.returncode, 1)
        self.assertIn("no PostgreSQL server", p.stderr)

    def test_unknown_command_is_usage(self):
        for args in ((), ("frobnicate",), ("run",)):
            p = self.run_pg(*args)
            self.assertEqual(p.returncode, 2, args)
            self.assertIn("usage: agentbox-pg", p.stderr)


if __name__ == "__main__":
    unittest.main()
