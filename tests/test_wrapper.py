"""forgejo-mcp-agentbox.sh, run against a fake `forgejo-mcp` first on PATH.

The fake dumps its argv and the two FORGEJOMCP_* variables to a file as JSON. The token must
reach the process environment and never argv or any output, and a missing or empty token
file must stop the wrapper before the server starts.
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "forgejo-mcp-agentbox.sh"

FAKE = r"""#!/usr/bin/env python3
import json, os, sys
json.dump({"argv": sys.argv[1:], "server": os.environ.get("FORGEJOMCP_SERVER"),
           "token": os.environ.get("FORGEJOMCP_TOKEN")}, open(os.environ["FAKE_DUMP"], "w"))
"""

TOKEN = "s3cr3t-token-value"


class Wrapper(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tmp = Path(self.tmp.name)
        self.bin = tmp / "bin"
        self.bin.mkdir()
        fake = self.bin / "forgejo-mcp"
        fake.write_text(FAKE)
        fake.chmod(0o755)
        self.dump = tmp / "dump.json"
        self.token = tmp / "token"

    def run_wrapper(self, **env):
        base = {"PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE_DUMP": str(self.dump),
                "AGENTBOX_FORGEJO_MCP_TOKEN_FILE": str(self.token)}
        base.update(env)
        return subprocess.run(["bash", str(WRAPPER)], env=base, capture_output=True, text=True)

    def dumped(self):
        return json.loads(self.dump.read_text())

    def test_token_reaches_the_environment_and_never_argv(self):
        self.token.write_text(TOKEN)
        r = self.run_wrapper()
        self.assertEqual(r.returncode, 0, r.stderr)
        d = self.dumped()
        self.assertEqual(d["token"], TOKEN)
        self.assertEqual(d["argv"], ["stdio"])
        self.assertNotIn(TOKEN, " ".join(d["argv"]))
        self.assertEqual((r.stdout, r.stderr), ("", ""))

    def test_server_defaults_to_git_apj_dev_and_can_be_overridden(self):
        self.token.write_text(TOKEN)
        self.run_wrapper()
        self.assertEqual(self.dumped()["server"], "https://git.apj.dev")
        self.run_wrapper(AGENTBOX_FORGEJO_URL="https://forgejo.example")
        self.assertEqual(self.dumped()["server"], "https://forgejo.example")

    def test_surrounding_whitespace_is_stripped(self):
        self.token.write_text(f"  {TOKEN}\n\n")
        self.run_wrapper()
        self.assertEqual(self.dumped()["token"], TOKEN)

    def assert_refuses(self, r):
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr, f"forgejo-mcp-agentbox: no token at {self.token}\n")
        self.assertEqual(r.stdout, "")
        self.assertFalse(self.dump.exists(), "the server must not start")

    def test_missing_file_exits_1_without_starting_the_server(self):
        self.assert_refuses(self.run_wrapper())

    def test_empty_or_blank_file_exits_1_without_starting_the_server(self):
        for content in ("", "  \n\t\n"):
            self.token.write_text(content)
            self.assert_refuses(self.run_wrapper())

    def test_unreadable_file_exits_1_without_starting_the_server(self):
        if os.geteuid() == 0:
            self.skipTest("root reads everything")
        self.token.write_text(TOKEN)
        self.token.chmod(0)
        r = self.run_wrapper()
        self.assert_refuses(r)
        self.assertNotIn(TOKEN, r.stderr)

    def test_token_value_never_appears_on_stderr(self):
        self.token.write_text(TOKEN)
        r = self.run_wrapper()
        self.assertNotIn(TOKEN, r.stderr + r.stdout)


if __name__ == "__main__":
    unittest.main()
