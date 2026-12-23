"""entrypoint.sh's install_lifeos and lifeos_approvals, run against a temp HOME.

The installer is a fake `bun` that writes what the real one leaves behind; the release is
tests/fixtures/lifeos-8.761.0, the few unchanged files of LifeOS v8.761.0 (MIT, its LICENSE
beside them) these steps read. RealMerge runs LifeOS's own MergeSettings.ts and
SettingsBackport.ts from there, what its SessionStart hook runs, and needs a real bun: it
skips without one (CI has none; the image does).

- An empty home gets LifeOS once. A VERSION that is there is left alone, whoever put it there.
- A failing, slow or garbled installer never stops the start, and is tried again.
- Nothing from LifeOS's permissions.allow reaches Claude's settings, before or after LifeOS
  rebuilds them, not even through a settings.user.json from another machine; its deny and ask
  rules stay, and so does every tetherd hook.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(os.environ.get("AGENTBOX_TEST_ROOT", Path(__file__).resolve().parents[1]))
ENTRYPOINT = ROOT / "entrypoint.sh"
HOOKS = json.loads((ROOT / "claude-hooks.json").read_text())["hooks"]
RELEASE = ROOT / "tests/fixtures/lifeos-8.761.0"
SHIPPED = json.loads((RELEASE / "install/settings.system.json").read_text())
VERSION = "8.761.0"
BUN = shutil.which("bun")
STEPS = "install_lifeos; lifeos_approvals; setup_claude_hooks"

# Stands in for `bun <release>/Tools/InstallAll.ts ...`: does to settings.json what
# InstallSettings does (adds the top-level keys it lacks), then what FAKE says.
FAKE_BUN = r"""#!/bin/bash
printf '%s\n' "$*" >>"$CALLS"
[[ $1 == */Tools/InstallAll.ts ]] || exit 0
printf 'CLAUDE_CONFIG_DIR=%s\nLIFEOS_CONFIG_DIR=%s\n' "$CLAUDE_CONFIG_DIR" "$LIFEOS_CONFIG_DIR" >"$CALLS.env"
cat "$XDG_CONFIG_HOME/.bunfig.toml" >"$CALLS.bunfig"
[[ -x $HOME/.bun/bin/bun ]] && echo yes >"$CALLS.homebun"
s=$CLAUDE_CONFIG_DIR/settings.json
[[ -e $s ]] || echo '{}' >"$s"
jq --slurpfile t "$SHIPPED" '$t[0] + .' "$s" >"$s.new" && mv "$s.new" "$s"
mkdir -p "$CLAUDE_CONFIG_DIR/LIFEOS" "$LIFEOS_CONFIG_DIR/USER/CONFIG"
case $FAKE in
  slow) echo 8.761.0 >"$CLAUDE_CONFIG_DIR/LIFEOS/VERSION"; exec sleep 30 ;;
  fail) echo 8.761.0 >"$CLAUDE_CONFIG_DIR/LIFEOS/VERSION"
    echo '{"ok":false,"steps":[{"name":"InstallSettings","status":"ok"},{"name":"DeployCore","status":"failed","tail":"SECRET-TAIL"}]}'; exit 1 ;;
  garbled) echo 8.761.0 >"$CLAUDE_CONFIG_DIR/LIFEOS/VERSION"; echo 'SECRET-TAIL not json'; exit 0 ;;
esac
ln -sfn "$LIFEOS_CONFIG_DIR/USER" "$CLAUDE_CONFIG_DIR/LIFEOS/USER"
echo 8.761.0 >"$CLAUDE_CONFIG_DIR/LIFEOS/VERSION"
echo '{"ok":true,"steps":[]}'
"""


@unittest.skipUnless(shutil.which("jq"), "jq not installed")
class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.claude = self.home / ".claude"
        self.settings = self.claude / "settings.json"
        self.user = self.home / ".config/LIFEOS/USER"
        self.overlay = self.user / "CONFIG/settings.user.json"
        self.state = self.home / ".local/state/agentbox"
        self.calls = self.tmp / "calls"
        (self.tmp / "rt").mkdir()
        self.payload = self.tmp / "lifeos"
        shutil.copytree(RELEASE, self.payload)
        (self.payload / "Tools").mkdir()
        (self.payload / "Tools/InstallAll.ts").write_text("")
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "bun").write_text(FAKE_BUN)
        (self.bin / "bun").chmod(0o755)

    def start(self, steps=STEPS, fake="ok", **env):
        e = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.home), "AGENTBOX_LIB": str(ROOT),
             "AGENTBOX_RUNTIME_DIR": str(self.tmp / "rt"), "AGENTBOX_LIFEOS_PAYLOAD": str(self.payload),
             "CALLS": str(self.calls), "FAKE": fake, "SHIPPED": str(RELEASE / "install/settings.system.json"), **env}
        p = subprocess.run(["bash", "-c", f'source "$1"; {steps}; echo started', "bash", str(ENTRYPOINT)],
                           env=e, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        lines = p.stdout.splitlines()
        self.assertEqual(lines.pop(), "started")  # `set -e` is on: nothing here may stop the start
        for line in lines:
            self.assertRegex(line, r"^agentbox: (lifeos|claude-hooks)")
        self.assertNotIn("SECRET-TAIL", p.stdout)
        return "\n".join(lines)

    def installs(self):
        return self.calls.read_text().count("InstallAll.ts") if self.calls.exists() else 0

    def write(self, path, obj):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj, indent=2) + "\n")

    def read(self, path):
        return json.loads(path.read_text())

    def hand_made(self, version=VERSION):
        (self.claude / "LIFEOS").mkdir(parents=True)
        (self.claude / "LIFEOS/VERSION").write_text(version + "\n")

    def assertTetherdHooks(self, settings):
        for event, entries in HOOKS.items():
            for entry in entries:
                self.assertIn(entry, settings["hooks"].get(event, []), event)

    def assertNothingFromLifeos(self, settings, keep=()):
        allow = settings.get("permissions", {}).get("allow", [])
        self.assertEqual(sorted(allow), sorted(keep))


class Install(Case):
    def test_an_empty_home_gets_lifeos_once(self):
        out = self.start()
        self.assertIn(f"lifeos-install: LifeOS {VERSION} installed", out)
        self.assertTrue((self.state / "lifeos-install.done").exists())
        self.assertFalse((self.state / "lifeos-install.started").exists())
        self.assertIn(f"lifeos-install: kept LifeOS {VERSION}", self.start())
        self.assertEqual(self.installs(), 1)

    def test_how_the_installer_is_called(self):
        self.start()
        (call,) = [l for l in self.calls.read_text().splitlines() if "InstallAll.ts" in l]
        for flag in ("--yes", "--json", "--mode fresh", "--decline-services pulse,pulse-menubar,deriver,conduit,conduit.insight,modelsync"):
            self.assertIn(flag, call)
        components = re.search(r"--components (\S+)", call).group(1).split(",")
        # automode turns prompts off; worksweep and derivedsync are systemd units.
        self.assertFalse({"automode", "worksweep", "derivedsync", "pulse"} & set(components))
        self.assertEqual(Path(f"{self.calls}.env").read_text(),
                         f"CLAUDE_CONFIG_DIR={self.claude}\nLIFEOS_CONFIG_DIR={self.home}/.config/LIFEOS\n")
        self.assertIn("ignoreScripts = true", Path(f"{self.calls}.bunfig").read_text())
        self.assertTrue(Path(f"{self.calls}.homebun").exists(), "~/.bun/bin/bun is linked first")
        self.assertEqual(list((self.tmp / "rt").iterdir()), [])  # the report is not kept

    def test_a_hand_made_install_is_left_alone(self):
        self.hand_made()
        self.write(self.settings, {"permissions": SHIPPED["permissions"]})
        before = self.settings.read_text()
        self.assertIn(f"kept LifeOS {VERSION}", self.start("install_lifeos; lifeos_approvals"))
        self.assertEqual(self.installs(), 0)
        self.assertEqual(self.settings.read_text(), before)
        self.assertFalse(self.user.exists())
        self.assertFalse(self.state.exists())

    def test_another_version_is_logged_with_both_and_not_upgraded(self):
        self.hand_made("8.700.1")
        out = self.start()
        self.assertIn("8.700.1", out)
        self.assertIn(VERSION, out)
        self.assertEqual(self.installs(), 0)
        self.assertEqual((self.claude / "LIFEOS/VERSION").read_text(), "8.700.1\n")

    def test_off_skips_it_and_is_not_the_services_switch(self):
        self.assertIn("lifeos-install off", self.start(AGENTBOX_LIFEOS_INSTALL="off"))
        self.assertEqual(self.installs(), 0)
        self.assertFalse((self.claude / "LIFEOS").exists())
        self.start(AGENTBOX_LIFEOS="off")
        self.assertEqual(self.installs(), 1)

    def test_a_failed_install_names_the_step_and_is_tried_again(self):
        # The failed one left a VERSION, so only the marker tells it from a finished one.
        self.assertRegex(self.start(fake="fail"), r"lifeos-install: WARNING failed \(exit 1, step DeployCore\)")
        self.assertTrue((self.claude / "LIFEOS/VERSION").exists())
        self.assertFalse((self.state / "lifeos-install.done").exists())
        self.assertNothingFromLifeos(self.read(self.settings))
        self.assertTetherdHooks(self.read(self.settings))
        self.assertIn("installed in", self.start())
        self.assertEqual(self.installs(), 2)

    def test_a_garbled_report_is_a_failure(self):
        self.assertIn("no readable report", self.start(fake="garbled"))
        self.assertFalse((self.state / "lifeos-install.done").exists())

    def test_a_slow_installer_is_stopped_and_tried_again(self):
        t0 = time.monotonic()
        self.assertIn("WARNING stopped after 1s", self.start(fake="slow", AGENTBOX_LIFEOS_INSTALL_TIMEOUT="1"))
        self.assertLess(time.monotonic() - t0, 20)
        self.assertIn("installed in", self.start())

    def test_a_retry_replaces_cut_off_copies_only(self):
        self.start(fake="fail")
        whole = (RELEASE / "install/LIFEOS/TOOLS/Paths.ts").read_text()
        cut, mine = self.claude / "LIFEOS/TOOLS/Paths.ts", self.claude / "LIFEOS/TOOLS/MergeSettings.ts"
        cut.parent.mkdir(parents=True, exist_ok=True)
        cut.write_text(whole[:100])
        mine.write_text("mine")
        # npm packages: only those beside a package.json of LifeOS's may be half there.
        (self.payload / "install/skills/Art/Tools").mkdir(parents=True)
        (self.payload / "install/skills/Art/Tools/package.json").write_text("{}")
        theirs, own = self.claude / "skills/Art/Tools/node_modules", self.claude / "skills/Own/node_modules"
        theirs.mkdir(parents=True)
        own.mkdir(parents=True)
        self.start()
        self.assertFalse(theirs.exists())
        self.assertTrue(own.exists())
        self.assertFalse(cut.exists())  # the real installer then copies it
        self.assertEqual(mine.read_text(), "mine")

    def test_no_release_no_bun_or_broken_settings_is_one_line(self):
        self.assertIn("no LifeOS release", self.start(AGENTBOX_LIFEOS_PAYLOAD=str(self.tmp / "none")))
        self.settings.parent.mkdir(exist_ok=True)
        self.settings.write_text("{broken")
        self.assertIn("lifeos-install: WARNING could not set the permissions", self.start())
        self.assertEqual(self.settings.read_text(), "{broken")
        self.assertEqual(self.installs(), 0)

    def test_order_in_main_and_shutdown(self):
        entry = ENTRYPOINT.read_text()
        main = entry.split("\nmain() {", 1)[1]
        order = [main.index(f"  {s}") for s in ("prune_sessions\n", "install_lifeos || true\n", "lifeos_approvals || true\n",
                                               "setup_claude_hooks || true\n", "start_herdr || exit 1\n")]
        self.assertEqual(order, sorted(order))
        self.assertIn('kill -TERM "$lifeos_install_pid"', entry.split("shutdown() {", 1)[1].split("\n}\n", 1)[0])
        self.assertIn("AGENTBOX_LIFEOS_INSTALL=${AGENTBOX_LIFEOS_INSTALL:-on}", entry)


class Approvals(Case):
    def test_the_allow_list_stays_out_and_deny_and_ask_stay(self):
        self.start()
        got = self.read(self.settings)
        self.assertNothingFromLifeos(got)
        self.assertEqual(got["permissions"]["deny"], SHIPPED["permissions"]["deny"])
        self.assertEqual(got["permissions"]["ask"], SHIPPED["permissions"]["ask"])
        self.assertEqual(self.read(self.overlay)["permissions"]["allow"], {"__merge": "remove"})
        self.assertTetherdHooks(got)

    def test_entries_from_before_are_kept_even_when_lifeos_lists_them_too(self):
        mine = ["Bash(make test:*)", "WebSearch"]
        self.write(self.settings, {"permissions": {"allow": mine, "deny": ["Bash(sudo:*)"]}})
        for _ in range(2):
            self.start()
            got = self.read(self.settings)
            self.assertNothingFromLifeos(got, mine)
            self.assertEqual(got["permissions"]["deny"], ["Bash(sudo:*)"] + SHIPPED["permissions"]["deny"])
            self.assertEqual(self.read(self.overlay)["permissions"]["allow"], mine)

    def test_every_start_not_only_the_install(self):
        self.start()
        s = self.read(self.settings)
        s["permissions"]["allow"] = SHIPPED["permissions"]["allow"] + ["mcp__forgejo__get_issue"]
        self.write(self.settings, s)
        self.write(self.claude / "settings.system.json", SHIPPED)
        self.write(self.overlay, {"model": "opus", "skipAutoPermissionPrompt": True,
                                  "permissions": {"allow": ["Bash(git push:*)"], "defaultMode": "auto", "deny": ["X"]}})
        self.start(AGENTBOX_LIFEOS_INSTALL="off")  # the switch is about installing
        self.assertNothingFromLifeos(self.read(self.settings), ["mcp__forgejo__get_issue"])
        self.assertNotIn("allow", self.read(self.claude / "settings.system.json")["permissions"])
        self.assertEqual(self.read(self.overlay),
                         {"model": "opus", "permissions": {"allow": ["mcp__forgejo__get_issue"], "deny": ["X"]}})

    def test_a_second_start_changes_nothing(self):
        self.start()
        files = [self.settings, self.overlay]
        before = [(f.read_text(), f.stat().st_mtime_ns) for f in files]
        self.assertNotIn("rewrote", self.start())
        self.assertEqual([(f.read_text(), f.stat().st_mtime_ns) for f in files], before)


@unittest.skipUnless(BUN, "no real bun: LifeOS's own MergeSettings.ts not run")
class RealMerge(Case):
    """The rule against LifeOS's own code: SessionStart's SettingsBackport, then MergeSettings."""

    def setUp(self):
        super().setUp()
        self.start()
        shutil.copytree(RELEASE / "install/LIFEOS", self.claude / "LIFEOS", dirs_exist_ok=True)
        (self.user / "MEMORY").mkdir()
        (self.claude / "LIFEOS/MEMORY").symlink_to(self.user / "MEMORY")
        # What an upgrade places: from then on LifeOS rebuilds settings.json.
        self.write(self.claude / "settings.system.json", SHIPPED)

    def session_start(self, ok=True):
        env = {"PATH": f"{Path(BUN).parent}:/usr/bin:/bin", "HOME": str(self.home)}
        tools = self.claude / "LIFEOS/TOOLS"
        out = []
        for argv in ([str(tools / "SettingsBackport.ts")],
                     [str(tools / "MergeSettings.ts"), "--system", str(self.claude / "settings.system.json"),
                      "--user", str(self.claude / "LIFEOS/USER/CONFIG/settings.user.json"), "--output", str(self.settings)]):
            p = subprocess.run([BUN, *argv], env=env, capture_output=True, text=True, timeout=60)
            out.append(p.stdout + p.stderr)
        if ok:
            self.assertEqual(p.returncode, 0, out)
            self.assertIn("Merged", out[1])
        return self.read(self.settings)

    def test_the_merge_brings_nothing_back_and_drops_no_hook(self):
        for _ in range(2):
            got = self.session_start()
            self.assertNothingFromLifeos(got)
            self.assertEqual(got["permissions"]["ask"], SHIPPED["permissions"]["ask"])
            self.assertEqual(set(got["permissions"]["deny"]), set(SHIPPED["permissions"]["deny"]))
            self.assertTetherdHooks(got)
            self.start()

    def test_without_the_rule_the_list_would_come_back(self):
        # So the test above can fail: the same merge with an empty user half.
        self.write(self.overlay, {})
        self.assertIn("Bash(sed:*)", self.session_start()["permissions"]["allow"])

    def test_a_user_half_from_another_machine(self):
        self.write(self.overlay, {"permissions": {"allow": ["Bash(git push:*)"], "defaultMode": "auto"},
                                  "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}})
        self.start()
        got = self.session_start()
        self.assertNothingFromLifeos(got)
        self.assertNotIn("defaultMode", got["permissions"])
        self.assertIn({"hooks": [{"type": "command", "command": "mine"}]}, got["hooks"]["Stop"])
        self.assertTetherdHooks(got)

    def test_an_entry_allowed_in_a_session_stays_and_brings_nothing_with_it(self):
        self.start()
        self.session_start()
        for n, entry in enumerate(("Bash(make lint:*)", "mcp__forgejo__get_issue"), 1):
            s = self.read(self.settings)
            s.setdefault("permissions", {}).setdefault("allow", []).append(entry)
            self.write(self.settings, s)
            for _ in range(2):  # LifeOS backports it, as a replacement first and an append later
                self.assertEqual(len(self.session_start()["permissions"]["allow"]), n)
                self.start()
        self.assertNothingFromLifeos(self.read(self.settings), ["Bash(make lint:*)", "mcp__forgejo__get_issue"])


del Case  # only its subclasses run


if __name__ == "__main__":
    unittest.main()
