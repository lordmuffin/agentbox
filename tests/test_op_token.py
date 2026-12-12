"""entrypoint.sh's 1Password token step, run through start_tetherd against a fake tetherd.

- A token file gives a 0600 regular-file copy in the runtime dir and
  TETHER_OP_SERVICE_ACCOUNT_TOKEN_FILE pointing at it (a symlink source is followed).
- No file, or an empty one, leaves the variable unset (even if the caller had it set) and logs.
- The token value is never in the environment tetherd sees and never in the log.
"""
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRYPOINT = ROOT / "entrypoint.sh"
TOKEN = "ops_s3cr3t-service-account-token-value"

# Stands in for tetherd: records its environment and the mode of the token file, then exits.
FAKE_TETHERD = r'''#!/usr/bin/env bash
{
  env
  f=${TETHER_OP_SERVICE_ACCOUNT_TOKEN_FILE:-}
  if [[ -n $f ]]; then
    echo "FILE_MODE=$(stat -c %a "$f")"
    echo "FILE_REGULAR=$([[ -f $f && ! -L $f ]] && echo yes || echo no)"
  fi
} >"$FAKE_TETHERD_OUT"
'''


class OpTokenStep(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        fake = self.bin / "tetherd"
        fake.write_text(FAKE_TETHERD)
        fake.chmod(0o755)
        self.runtime = self.tmp / "runtime"
        self.secrets = self.tmp / "secrets"
        self.secrets.mkdir()
        self.hmac = self.secrets / "hmac"
        self.hmac.write_text("h" * 40)
        self.out = self.tmp / "tetherd.env"

    def mount(self, content):
        """Lay the token out like a Kubernetes Secret volume: file -> ..data/file, group-readable."""
        data = self.secrets / "..data"
        data.mkdir()
        (data / "credential").write_text(content)
        (data / "credential").chmod(0o440)
        link = self.secrets / "credential"
        link.symlink_to("..data/credential")
        return link

    def run_step(self, token_file, **env):
        e = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.tmp / "home"),
             "AGENTBOX_LIB": str(ROOT), "AGENTBOX_RUNTIME_DIR": str(self.runtime),
             "AGENTBOX_HMAC_KEY_FILE": str(self.hmac),
             "AGENTBOX_OP_TOKEN_FILE": str(token_file),
             "FAKE_TETHERD_OUT": str(self.out)}
        e.update(env)
        script = ('source "$1" && (umask 077 && mkdir -p "$AGENTBOX_RUNTIME_DIR") '
                  '&& start_tetherd && wait "$tetherd_pid"')
        p = subprocess.run(["bash", "-c", script, "bash", str(ENTRYPOINT)],
                           env=e, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn(TOKEN, p.stdout + p.stderr)
        seen = dict(l.split("=", 1) for l in self.out.read_text().splitlines() if "=" in l)
        return seen, p.stdout

    def test_present_gives_a_0600_regular_copy_and_the_export(self):
        link = self.mount(TOKEN + "\n")
        seen, log = self.run_step(link)
        copy = Path(seen["TETHER_OP_SERVICE_ACCOUNT_TOKEN_FILE"])
        self.assertEqual(copy, self.runtime / "op-service-account.token")
        self.assertEqual(seen["FILE_MODE"], "600")
        self.assertEqual(seen["FILE_REGULAR"], "yes")
        self.assertEqual(copy.read_text(), TOKEN + "\n")
        self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)
        self.assertIn("secret requests on", log)

    def test_the_token_value_is_never_in_the_environment(self):
        link = self.mount(TOKEN)
        env_dump = self.run_step(link)[0]
        self.assertNotIn("OP_SERVICE_ACCOUNT_TOKEN", env_dump)
        self.assertFalse([v for v in env_dump.values() if TOKEN in v])
        self.assertNotIn(TOKEN, self.out.read_text())

    def test_absent_leaves_it_unset_and_logs(self):
        seen, log = self.run_step(self.secrets / "nope")
        self.assertNotIn("TETHER_OP_SERVICE_ACCOUNT_TOKEN_FILE", seen)
        self.assertFalse((self.runtime / "op-service-account.token").exists())
        self.assertIn("secret requests off", log)

    def test_empty_leaves_it_unset(self):
        link = self.mount("")
        seen, log = self.run_step(link)
        self.assertNotIn("TETHER_OP_SERVICE_ACCOUNT_TOKEN_FILE", seen)
        self.assertIn("secret requests off", log)

    def test_a_preset_variable_is_dropped_when_the_file_is_absent(self):
        seen, _ = self.run_step(self.secrets / "nope",
                                TETHER_OP_SERVICE_ACCOUNT_TOKEN_FILE="/somewhere/else")
        self.assertNotIn("TETHER_OP_SERVICE_ACCOUNT_TOKEN_FILE", seen)


if __name__ == "__main__":
    unittest.main()
