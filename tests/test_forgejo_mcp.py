"""entrypoint.sh's forgejo_mcp step, run against a fake `claude` and a temp HOME.

- With a usable token file, `forgejo` is registered with claude at user scope (command: the
  wrapper) and the read tools, and only those, are allowed in ~/.claude/settings.json.
- A second run changes nothing; a wrong command is re-registered; off does nothing; no token
  removes this script's registration and logs.
- settings.json keeps unrelated keys and allow entries, loses stale mcp__forgejo__ entries,
  and is left untouched (and logged) when it does not parse.
- The shipped read list is the fixture's read-only tools and holds no write verb.

Needs bash and jq, as the image has; skipped without jq.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRYPOINT = ROOT / "entrypoint.sh"
READ_LIST = ROOT / "forgejo-mcp-read-tools.txt"
FIXTURE = ROOT / "tests" / "fixtures" / "forgejo-mcp-tools.json"
WRAPPER = "/usr/local/bin/forgejo-mcp-agentbox"
TOKEN = "s3cr3t-mcp-token-value"

# Like the real claude, for the calls the entrypoint makes: state is a JSON file standing in
# for ~/.claude.json, every call is appended to a log, and `get` prints the real layout.
FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys
state_path, log_path = os.environ["CLAUDE_STATE"], os.environ["CLAUDE_LOG"]
argv = sys.argv[1:]
open(log_path, "a").write(" ".join(argv[:4]) + "\n")
st = json.load(open(state_path)) if os.path.exists(state_path) else {}
if argv[:2] == ["mcp", "get"]:
    s = st.get(argv[2])
    if not s:
        print('No MCP server named "%s"' % argv[2]); sys.exit(1)
    print("%s:\n  Scope: %s\n  Status: x\n  Type: %s\n  Command: %s\n  Args: %s\n"
          % (argv[2], s.get("scope", "User config (available in all your projects)"),
             s["type"], s["command"], " ".join(s.get("args", []))))
elif argv[:2] == ["mcp", "remove"]:
    st.pop(argv[-1], None)
elif argv[:2] == ["mcp", "add-json"]:
    name, body = argv[-2], json.loads(argv[-1])
    st[name] = body
else:
    sys.exit(2)
json.dump(st, open(state_path, "w"))
'''


def read_tools():
    return ["mcp__forgejo__" + n for n in READ_LIST.read_text().split()]


@unittest.skipUnless(shutil.which("jq"), "jq not installed")
class ForgejoMcpShell(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        claude = self.bin / "claude"
        claude.write_text(FAKE_CLAUDE)
        claude.chmod(0o755)
        self.home = self.tmp / "home"
        (self.home / ".claude").mkdir(parents=True)
        self.settings = self.home / ".claude" / "settings.json"
        self.token = self.tmp / "token"
        self.state = self.tmp / "claude-state.json"
        self.log = self.tmp / "claude.log"

    def run_step(self, **env):
        e = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.home),
             "AGENTBOX_LIB": str(ROOT),
             "AGENTBOX_FORGEJO_MCP_TOKEN_FILE": str(self.token),
             "CLAUDE_STATE": str(self.state), "CLAUDE_LOG": str(self.log)}
        e.update(env)
        p = subprocess.run(["bash", "-c", 'source "$1" && setup_forgejo_mcp', "bash", str(ENTRYPOINT)],
                           env=e, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        lines = p.stdout.splitlines()
        self.assertTrue(all(l.startswith("agentbox: forgejo-mcp") for l in lines), lines)
        self.assertNotIn(TOKEN, p.stdout)
        return lines

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def allow(self):
        return json.loads(self.settings.read_text())["permissions"]["allow"]

    def registered(self):
        return json.loads(self.state.read_text()).get("forgejo") if self.state.exists() else None

    def test_registers_when_the_token_exists_and_allows_exactly_the_read_tools(self):
        self.token.write_text(TOKEN + "\n")
        lines = self.run_step()
        self.assertEqual(len(lines), 1)
        self.assertIn("registered", lines[0])
        self.assertIn(f"{len(read_tools())} read tools allowed", lines[0])
        self.assertEqual(self.registered(), {"type": "stdio", "command": WRAPPER})
        self.assertEqual(sorted(self.allow()), sorted(read_tools()))
        self.assertTrue(self.settings.read_text().strip())

    def test_second_run_is_idempotent(self):
        self.token.write_text(TOKEN)
        self.run_step()
        before = self.settings.read_text()
        self.log.unlink()
        lines = self.run_step()
        self.assertIn("kept", lines[0])
        self.assertEqual(self.calls(), ["mcp get forgejo"])
        self.assertEqual(self.settings.read_text(), before)

    def test_a_wrong_command_is_re_registered(self):
        self.token.write_text(TOKEN)
        self.state.write_text(json.dumps({"forgejo": {"type": "stdio", "command": "/bin/other"}}))
        lines = self.run_step()
        self.assertIn("registered", lines[0])
        self.assertEqual(self.registered(), {"type": "stdio", "command": WRAPPER})
        self.assertIn("mcp remove --scope user", " ".join(self.calls()))

    def test_a_registration_with_args_is_re_registered(self):
        self.token.write_text(TOKEN)
        self.state.write_text(json.dumps(
            {"forgejo": {"type": "stdio", "command": WRAPPER, "args": ["--x"]}}))
        self.run_step()
        self.assertEqual(self.registered(), {"type": "stdio", "command": WRAPPER})

    def test_off_does_nothing(self):
        self.token.write_text(TOKEN)
        lines = self.run_step(AGENTBOX_FORGEJO_MCP="off")
        self.assertEqual(lines, ["agentbox: forgejo-mcp off"])
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.settings.exists())

    def test_no_token_removes_our_registration_and_logs(self):
        self.state.write_text(json.dumps({"forgejo": {"type": "stdio", "command": WRAPPER}}))
        for content in (None, "", " \n"):
            if content is not None:
                self.token.write_text(content)
            lines = self.run_step()
            self.assertEqual(lines, ["agentbox: forgejo-mcp: no token, not registered"])
            self.assertIsNone(self.registered())
        self.assertFalse(self.settings.exists())

    def test_no_token_leaves_someone_elses_forgejo_server_alone(self):
        self.state.write_text(json.dumps({"forgejo": {"type": "stdio", "command": "/bin/other"}}))
        self.run_step()
        self.assertEqual(self.registered(), {"type": "stdio", "command": "/bin/other"})

    def test_settings_keep_unrelated_keys_and_entries_and_lose_stale_forgejo_ones(self):
        self.token.write_text(TOKEN)
        self.settings.write_text(json.dumps({
            "model": "opus", "env": {"A": "1"},
            "permissions": {"allow": ["Bash(ls:*)", "mcp__forgejo__list_gone",
                                      "mcp__forgejo__create_issue", read_tools()[0], "mcp__other__x"],
                            "deny": ["Bash(rm:*)"]}}))
        self.run_step()
        s = json.loads(self.settings.read_text())
        self.assertEqual((s["model"], s["env"], s["permissions"]["deny"]),
                         ("opus", {"A": "1"}, ["Bash(rm:*)"]))
        allow = s["permissions"]["allow"]
        self.assertEqual(allow[:2], ["Bash(ls:*)", read_tools()[0]])
        self.assertIn("mcp__other__x", allow)
        self.assertEqual(sorted(a for a in allow if a.startswith("mcp__forgejo__")), sorted(read_tools()))
        self.assertEqual(len(allow), len(set(allow)))

    def test_a_missing_settings_file_is_created(self):
        self.token.write_text(TOKEN)
        self.assertFalse(self.settings.exists())
        self.run_step()
        self.assertEqual(sorted(self.allow()), sorted(read_tools()))

    def test_malformed_settings_are_left_untouched_and_logged(self):
        self.token.write_text(TOKEN)
        self.settings.write_text("{ not json")
        lines = self.run_step()
        self.assertEqual(self.settings.read_text(), "{ not json")
        self.assertTrue(any("not usable JSON" in l for l in lines), lines)
        self.assertEqual(self.registered(), {"type": "stdio", "command": WRAPPER})
        self.assertEqual([p.name for p in self.settings.parent.iterdir()], ["settings.json"])

    def test_it_runs_after_tetherd_and_never_fails_the_start(self):
        text = ENTRYPOINT.read_text()
        self.assertIn("  start_tetherd\n  setup_forgejo_mcp || true\n", text)
        for name in ("AGENTBOX_FORGEJO_MCP ", "AGENTBOX_FORGEJO_URL ", "AGENTBOX_FORGEJO_MCP_TOKEN_FILE "):
            self.assertIn("#   " + name, text)


class ReadList(unittest.TestCase):
    def test_it_is_regenerated_from_the_fixture(self):
        tools = json.loads(FIXTURE.read_text())["tools"]
        if any(t["readOnlyHint"] is not None for t in tools):
            want = [t["name"] for t in tools if t["readOnlyHint"] is True]
        else:
            want = [t["name"] for t in tools if re.match(r"(list|get|search)_", t["name"])]
        self.assertEqual(READ_LIST.read_text().split(), sorted(want))

    def test_no_listed_name_can_write(self):
        for name in READ_LIST.read_text().split():
            self.assertNotRegex(name, r"create|edit|update|delete|add|remove|set|upload|close", name)

    def test_it_ships_in_the_image(self):
        self.assertIn("COPY --chmod=0644 forgejo-mcp-read-tools.txt /opt/agentbox/",
                      (ROOT / "Dockerfile").read_text())


if __name__ == "__main__":
    unittest.main()
