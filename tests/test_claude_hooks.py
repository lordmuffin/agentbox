"""entrypoint.sh's claude_hooks step, run against a temp HOME.

- No settings.json: it is created holding exactly claude-hooks.json's hooks.
- A settings.json with other keys and other hooks keeps them; each event with no tetherd hook
  gets the block's entry appended after the existing ones.
- An event that already has a tetherd hook (shell or exec form, bare or absolute path) is left
  as it is, so a hand-tuned timeout survives; a second run changes nothing.
- off does nothing; a settings.json that does not parse is left untouched and logged.
- The shipped claude-hooks.json is tether's sample block: every event runs `tetherd hook claude
  <Event>`, PermissionRequest blocks on failure, and the Dockerfile ships it.

Needs bash and jq, as the image has; skipped without jq.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(os.environ.get("AGENTBOX_TEST_ROOT", Path(__file__).resolve().parents[1]))
ENTRYPOINT = ROOT / "entrypoint.sh"
HOOKS = ROOT / "claude-hooks.json"


def block():
    return json.loads(HOOKS.read_text())["hooks"]


@unittest.skipUnless(shutil.which("jq"), "jq not installed")
class ClaudeHooksShell(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.settings = self.home / ".claude" / "settings.json"

    def run_step(self, **env):
        e = {"PATH": "/usr/bin:/bin", "HOME": str(self.home), "AGENTBOX_LIB": str(ROOT)}
        e.update(env)
        p = subprocess.run(["bash", "-c", 'source "$1" && setup_claude_hooks', "bash", str(ENTRYPOINT)],
                           env=e, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        lines = p.stdout.splitlines()
        self.assertTrue(lines and all(l.startswith("agentbox: claude-hooks") for l in lines), lines)
        return lines

    def write(self, obj):
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        self.settings.write_text(json.dumps(obj, indent=2) + "\n")

    def read(self):
        return json.loads(self.settings.read_text())

    def test_creates_settings_with_the_block(self):
        lines = self.run_step()
        self.assertIn("added", lines[0])
        self.assertEqual(self.read(), {"hooks": block()})

    def test_keeps_other_keys_and_hooks_and_appends(self):
        mine = {"hooks": [{"type": "command", "command": "herdr hook stop"}]}
        self.write({"theme": "dark", "permissions": {"allow": ["Bash(ls)"]},
                    "hooks": {"Stop": [mine], "Other": [mine]}})
        self.run_step()
        got = self.read()
        self.assertEqual(got["theme"], "dark")
        self.assertEqual(got["permissions"], {"allow": ["Bash(ls)"]})
        self.assertEqual(got["hooks"]["Other"], [mine])
        self.assertEqual(got["hooks"]["Stop"], [mine] + block()["Stop"])
        for k, v in block().items():
            if k != "Stop":
                self.assertEqual(got["hooks"][k], v)

    def test_an_event_with_a_tetherd_hook_is_kept(self):
        tuned = [{"matcher": "Bash", "hooks": [{"type": "command", "timeout": 600,
                                                "command": "/usr/local/bin/tetherd hook claude PermissionRequest"}]}]
        exec_form = [{"hooks": [{"type": "command", "command": "tetherd", "args": ["hook", "claude", "Stop"]}]}]
        self.write({"hooks": {"PermissionRequest": tuned, "Stop": exec_form}})
        lines = self.run_step()
        self.assertNotIn("PermissionRequest", lines[0])
        self.assertNotIn(" Stop ", f" {lines[0]} ")
        got = self.read()["hooks"]
        self.assertEqual(got["PermissionRequest"], tuned)
        self.assertEqual(got["Stop"], exec_form)
        self.assertEqual(got["PreToolUse"], block()["PreToolUse"])

    def test_not_fooled_by_a_lookalike_command(self):
        self.write({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo tetherd hook"}]}]}})
        self.run_step()
        self.assertEqual(len(self.read()["hooks"]["Stop"]), 2)

    def test_second_run_is_idempotent(self):
        self.write({"theme": "dark"})
        self.run_step()
        before = self.settings.read_text()
        lines = self.run_step()
        self.assertEqual(lines, ["agentbox: claude-hooks: kept; every event has a tetherd hook"])
        self.assertEqual(self.settings.read_text(), before)

    def test_keeps_the_file_mode(self):
        self.write({})
        self.settings.chmod(0o600)
        self.run_step()
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.settings.parent.iterdir()], ["settings.json"])

    def test_off_does_nothing(self):
        self.assertEqual(self.run_step(AGENTBOX_CLAUDE_HOOKS="off"), ["agentbox: claude-hooks off"])
        self.assertFalse(self.settings.exists())

    def test_unparsable_settings_is_left_alone(self):
        self.settings.parent.mkdir()
        self.settings.write_text("{ not json")
        lines = self.run_step()
        self.assertIn("WARNING", lines[0])
        self.assertEqual(self.settings.read_text(), "{ not json")

    def test_hooks_of_the_wrong_shape_is_left_alone(self):
        self.write({"hooks": {"Stop": "tetherd hook claude Stop"}})
        before = self.settings.read_text()
        self.assertIn("WARNING", self.run_step()[0])
        self.assertEqual(self.settings.read_text(), before)


class ShippedBlock(unittest.TestCase):
    def test_every_event_runs_tetherd_hook_claude(self):
        for event, groups in block().items():
            cmds = [h["command"] for g in groups for h in g["hooks"]]
            self.assertEqual(cmds, [f"tetherd hook claude {event}"], event)
        self.assertEqual(block()["PermissionRequest"][0]["hooks"][0]["onFailure"], "block")
        self.assertLessEqual({"PreToolUse", "PostToolUse", "PostToolUseFailure", "Notification", "Stop",
                              "StopFailure", "UserPromptSubmit", "PermissionRequest"}, set(block()))

    def test_the_image_ships_it(self):
        self.assertIn("COPY --chmod=0644 claude-hooks.json /opt/agentbox/", (ROOT / "Dockerfile").read_text())


if __name__ == "__main__":
    unittest.main()
