"""agentbox-hub's lifeos-user-copy script, run with sh against local bare repositories.

`ssh` is a fake on PATH: it records its arguments and runs git-upload-pack on the bare repo,
so the script's own URL, key and options are what is tested. The first-party rules:
nothing here is ever lost, nothing is ever pushed, and the exit code is always 0.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CONFIGMAP = ROOT / "deploy/k8s/agentbox-hub/lifeos-user-copy-configmap.yaml"
SCRIPT = yaml.safe_load(CONFIGMAP.read_text())["data"]["copy.sh"]
URL = "ssh://git@git-ssh.apj.dev/lordmuffin/lifeos-user.git"
OVERLAY = "CONFIG/settings.user.json"
GIT = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
       "GIT_AUTHOR_EMAIL": "t@t.invalid", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t.invalid"}
FAKE_SSH = r"""#!/bin/sh
printf '%s\n' "$*" >>"$SSH_LOG"
while [ $# -gt 0 ]; do [ "$1" = -i ] && stat -c '%a' "$2" >>"$SSH_LOG.mode"; last=$1; shift; done
case $SSH_FAKE in
  refuse) echo "SECRET-TEXT Permission denied (publickey)." >&2; exit 255 ;;
  hang) exec sleep 30 ;;
esac
case $last in
  "git-upload-pack '/lordmuffin/lifeos-user.git'") exec git-upload-pack "$REMOTE" ;;
esac
echo "unexpected: $last" >>"$SSH_LOG.bad"; exit 1
"""


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Copy(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.remote, self.work = self.tmp / "remote.git", self.tmp / "agentbox-0"
        self.user = self.tmp / "home/.config/LIFEOS/USER"
        self.rt, self.record = self.tmp / "rt/copy", self.tmp / "home/.local/state/agentbox/lifeos-install.overlay"
        self.key = self.tmp / "key"
        self.key.write_text("PRIVATE-KEY-TEXT\n")
        self.script = self.tmp / "copy.sh"
        self.script.write_text(SCRIPT)
        self.ssh_log = self.tmp / "ssh.log"
        (self.tmp / "bin").mkdir()
        (self.tmp / "bin/ssh").write_text(FAKE_SSH)
        (self.tmp / "bin/ssh").chmod(0o755)
        (self.tmp / "rt").mkdir()
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", self.remote)
        self.git(self.tmp, "init", "-q", "-b", "main", self.work)
        self.upstream({"ABOUTME.md": "v1\n", "old.md": "old\n", OVERLAY: '{"permissions":{"allow":["Bash(sed:*)"]}}\n',
                       ".gitignore": "MEMORY/\n*.log\n"})

    def git(self, cwd, *args):
        p = subprocess.run(["git", *map(str, args)], cwd=cwd, env={**os.environ, **GIT}, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.strip()

    def upstream(self, files, remove=()):
        for name, text in files.items():
            (self.work / name).parent.mkdir(parents=True, exist_ok=True)
            (self.work / name).write_text(text)
        for name in remove:
            (self.work / name).unlink()
        self.git(self.work, "add", "-A", "-f")
        self.git(self.work, "commit", "-q", "-m", "snapshot")
        self.git(self.work, "push", "-q", self.remote, "main")
        return self.git(self.work, "rev-parse", "HEAD")

    def run_copy(self, switch="on", fake="", **env):
        e = {"PATH": f"{self.tmp / 'bin'}:/usr/local/bin:/usr/bin:/bin", "HOME": "/nonexistent",
             "LIFEOS_USER_DIR": str(self.user), "KEY_FILE": str(self.key), "KNOWN_HOSTS": "/pinned/known_hosts",
             "RUNTIME_DIR": str(self.rt), "LIFEOS_OVERLAY_RECORD": str(self.record), "REMOTE": str(self.remote),
             "SSH_LOG": str(self.ssh_log), "SSH_FAKE": fake, **env}
        if switch is not None:
            e["LIFEOS_USER_COPY"] = switch
        refs = self.git(self.remote, "for-each-ref")
        p = subprocess.run(["sh", str(self.script)], env=e, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        self.assertEqual(self.git(self.remote, "for-each-ref"), refs)  # nothing is ever pushed
        self.assertFalse(Path(f"{self.ssh_log}.bad").exists())
        self.assertFalse(self.rt.exists(), "the key's copy is gone from memory")
        for word in ("PRIVATE-KEY-TEXT", "SECRET-TEXT", "ABOUTME", "settings.user", "notes"):
            self.assertNotIn(word, p.stdout)
        for line in p.stdout.splitlines():
            self.assertTrue(line.startswith("lifeos-user-copy: "), line)
        return p.stdout

    def branches(self):
        return self.git(self.user, "for-each-ref", "--sort=refname", "--format=%(refname:short)",
                        "refs/heads/hub-local-*").split()

    def head(self):
        self.assertEqual(self.git(self.user, "symbolic-ref", "--short", "HEAD"), "main")
        return self.git(self.user, "rev-parse", "HEAD")

    def assertClean(self):
        self.assertEqual(self.git(self.user, "status", "--porcelain"), "")

    def snapshot(self, root):
        return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()} if root.exists() else None

    # -- the first copy ------------------------------------------------------------------
    def test_first_clone(self):
        out = self.run_copy()
        self.assertEqual(self.head(), self.git(self.remote, "rev-parse", "main"))
        self.assertEqual((self.user / "ABOUTME.md").read_text(), "v1\n")
        self.assertRegex(out, r"cloned [0-9a-f]{7,}, 4 files")
        self.assertEqual(self.git(self.user, "remote", "get-url", "origin"), URL)
        self.assertEqual(self.git(self.user, "remote", "get-url", "--push", "origin"),
                         "disabled://agentbox-hub-never-pushes")
        self.assertTrue((self.user / "MEMORY").is_dir())  # LIFEOS/MEMORY links to it
        self.assertClean()
        self.assertEqual([p.name for p in self.user.parent.iterdir()], ["USER"])
        for p in self.user.rglob("*"):
            if p.is_file():
                self.assertNotIn(b"PRIVATE-KEY-TEXT", p.read_bytes(), p)

    def test_how_ssh_is_called(self):
        self.run_copy()
        call = self.ssh_log.read_text()
        for opt in (f"-i {self.rt}/id", "-o IdentitiesOnly=yes", "-o UserKnownHostsFile=/pinned/known_hosts",
                    "-o StrictHostKeyChecking=yes", "-o BatchMode=yes"):
            self.assertIn(opt, call)
        self.assertEqual(Path(f"{self.ssh_log}.mode").read_text().split(), ["600"])

    def test_a_directory_that_is_not_the_clone_is_moved_aside(self):
        for n, make in enumerate((lambda: None, lambda: self.git(self.user, "init", "-q"))):
            shutil.rmtree(self.user.parent, ignore_errors=True)
            self.user.mkdir(parents=True)
            (self.user / "mine.md").write_text("mine")
            make()
            out = self.run_copy()
            (aside,) = [p for p in self.user.parent.iterdir() if p.name != "USER"]
            self.assertRegex(aside.name, r"^USER\.before-copy-\d{8}-\d{6}$")
            self.assertEqual((aside / "mine.md").read_text(), "mine")
            self.assertIn(aside.name, out)
            self.assertFalse((self.user / "mine.md").exists())
            self.assertTrue((self.user / "ABOUTME.md").exists())

    def test_a_failed_clone_leaves_what_was_there(self):
        for fake, why in (("refuse", "the key was refused"), ("hang", "no answer in 1s")):
            self.user.mkdir(parents=True, exist_ok=True)
            (self.user / "mine.md").write_text("mine")
            out = self.run_copy(fake=fake, LIFEOS_USER_TIMEOUT="1")
            self.assertIn(f"FAIL: could not clone ({why})", out)
            self.assertEqual(self.snapshot(self.user), {"mine.md": b"mine"})
            self.assertEqual([p.name for p in self.user.parent.iterdir()], ["USER"])

    def test_a_cut_off_clone_is_not_taken_for_a_good_one(self):
        half = self.user.parent / ".USER-copy.7"
        half.mkdir(parents=True)
        (half / "half").write_text("")
        self.run_copy()
        self.assertFalse(half.exists())
        self.assertClean()

    # -- the refresh ------------------------------------------------------------------------
    def test_a_clean_clone_moves_to_main_without_a_branch(self):
        self.run_copy()
        want = self.upstream({"ABOUTME.md": "v2\n"}, remove=["old.md"])
        self.assertRegex(self.run_copy(), r"at [0-9a-f]{7,}, 3 files")
        self.assertEqual(self.head(), want)
        self.assertFalse((self.user / "old.md").exists())
        self.assertEqual(self.branches(), [])
        self.assertClean()

    def test_local_changes_are_saved_in_a_branch_then_reset(self):
        self.run_copy()
        (self.user / "ABOUTME.md").write_text("hub\n")
        (self.user / "notes new.md").write_text("learned here\n")
        (self.user / "old.md").unlink()
        (self.user / "MEMORY/x").write_text("ignored, stays")
        want = self.upstream({"ABOUTME.md": "v2\n"})
        out = self.run_copy()
        self.assertEqual(self.head(), want)
        self.assertClean()
        self.assertEqual((self.user / "ABOUTME.md").read_text(), "v2\n")
        self.assertFalse((self.user / "notes new.md").exists())
        self.assertEqual((self.user / "MEMORY/x").read_text(), "ignored, stays")
        (b,) = self.branches()
        self.assertRegex(b, r"^hub-local-\d{8}-\d{6}$")
        self.assertIn(f"(3 files) saved in {b}", out)
        self.assertEqual(self.git(self.user, "show", f"{b}:ABOUTME.md"), "hub")
        self.assertEqual(self.git(self.user, "show", f"{b}:notes new.md"), "learned here")
        self.assertNotIn("old.md", self.git(self.user, "ls-tree", "--name-only", b).split())

    def test_local_commits_are_saved_too(self):
        self.run_copy()
        (self.user / "ABOUTME.md").write_text("committed here\n")
        self.git(self.user, "commit", "-qam", "here")
        mine = self.git(self.user, "rev-parse", "HEAD")
        self.git(self.user, "checkout", "-q", "-b", "side", "HEAD~1")  # main is ahead, HEAD is not
        want = self.upstream({"ABOUTME.md": "v2\n"})
        self.run_copy()
        self.assertEqual(self.head(), want)
        (b,) = self.branches()
        self.git(self.user, "merge-base", "--is-ancestor", mine, b)

    def test_an_ignored_file_main_now_has_is_saved_first(self):
        self.run_copy()
        (self.user / "x.log").write_text("local\n")
        self.upstream({"x.log": "from agentbox-0\n"})
        self.run_copy()
        self.assertEqual((self.user / "x.log").read_text(), "from agentbox-0\n")
        (b,) = self.branches()
        self.assertEqual(self.git(self.user, "show", f"{b}:x.log"), "local")

    def test_a_failed_fetch_changes_nothing(self):
        self.run_copy()
        (self.user / "ABOUTME.md").write_text("hub\n")
        self.git(self.user, "config", "user.name", "someone")
        self.upstream({"ABOUTME.md": "v2\n"})
        before = self.snapshot(self.user)
        for fake in ("refuse", "hang"):
            out = self.run_copy(fake=fake, LIFEOS_USER_TIMEOUT="1")
            self.assertIn("FAIL: could not fetch", out)
            self.assertEqual(self.snapshot(self.user), before)

    def test_when_the_branch_cannot_be_written_nothing_is_reset(self):
        self.run_copy()
        (self.user / "ABOUTME.md").write_text("hub\n")
        self.upstream({"ABOUTME.md": "v2\n"})
        old = self.head()
        # A branch named hub-local-<this stamp>/x stands in the way of hub-local-<this stamp>.
        (self.tmp / "bin/date").write_text("#!/bin/sh\necho 20261223-010203\n")
        (self.tmp / "bin/date").chmod(0o755)
        self.git(self.user, "branch", "hub-local-20261223-010203/x")
        self.assertIn("FAIL: could not save the local changes; nothing changed", self.run_copy())
        self.assertEqual(self.head(), old)
        self.assertEqual((self.user / "ABOUTME.md").read_text(), "hub\n")

    def test_the_newest_20_branches_are_kept(self):
        self.run_copy()
        for n in range(25):
            self.git(self.user, "branch", f"hub-local-20260101-0000{n:02d}")
        self.git(self.user, "branch", "other")
        (self.user / "ABOUTME.md").write_text("hub\n")
        self.run_copy()
        got = self.branches()
        self.assertEqual(len(got), 20)
        self.assertEqual(got[0], "hub-local-20260101-000006")
        self.assertFalse(got[-1].startswith("hub-local-20260101"))
        self.git(self.user, "rev-parse", "--verify", "other")

    def test_a_config_an_agent_changed_runs_nothing_here(self):
        self.run_copy()
        self.git(self.user, "config", "filter.x.clean", f"touch {self.tmp}/ran; cat")
        self.git(self.user, "config", "core.fsmonitor", f"touch {self.tmp}/ran")
        (self.user / ".git/info/attributes").write_text("* filter=x\n")
        (self.user / ".git/hooks").mkdir(exist_ok=True)
        hook = self.user / ".git/hooks/post-checkout"
        hook.write_text(f"#!/bin/sh\ntouch {self.tmp}/ran\n")
        hook.chmod(0o755)
        (self.user / ".git/index.lock").write_text("")  # a killed git's
        (self.user / "ABOUTME.md").write_text("hub\n")
        self.git(self.user, "remote", "set-url", "--push", "origin", str(self.remote))
        want = self.upstream({"ABOUTME.md": "v2\n"})
        self.run_copy()
        self.assertFalse((self.tmp / "ran").exists())
        self.assertEqual(self.head(), want)
        self.assertEqual(self.git(self.user, "remote", "get-url", "--push", "origin"),
                         "disabled://agentbox-hub-never-pushes")

    # -- the entrypoint's own edit ----------------------------------------------------------
    def approvals(self):
        """entrypoint.sh's lifeos_approvals on this home, as on every start."""
        home = self.tmp / "home"
        (home / ".claude").mkdir(exist_ok=True)
        self.record.parent.mkdir(parents=True, exist_ok=True)
        (self.record.parent / "lifeos-install.done").write_text("8.761.0\n")
        p = subprocess.run(["bash", "-c", 'source "$1"; lifeos_approvals', "bash", str(ROOT / "entrypoint.sh")],
                           env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(home), "AGENTBOX_LIB": str(ROOT),
                                "AGENTBOX_RUNTIME_DIR": str(self.tmp / "rt"),
                                "AGENTBOX_LIFEOS_PAYLOAD": str(ROOT / "tests/fixtures/lifeos-8.761.0")},
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("WARNING", p.stdout)
        return json.loads((self.user / OVERLAY).read_text())["permissions"]["allow"]

    @unittest.skipUnless(shutil.which("jq"), "jq not installed")
    def test_the_approvals_rule_holds_and_makes_no_branch(self):
        self.run_copy()
        for n in range(2):
            self.assertEqual(json.loads((self.user / OVERLAY).read_text())["permissions"]["allow"], ["Bash(sed:*)"])
            before = digest(self.user / OVERLAY)
            self.assertEqual(self.approvals(), {"__merge": "remove"})
            self.assertEqual(self.record.read_text().split(), [before, digest(self.user / OVERLAY)])
            self.assertNotEqual(self.git(self.user, "status", "--porcelain"), "")
            want = self.upstream({"ABOUTME.md": f"v{n + 2}\n"})
            self.run_copy()
            self.assertEqual(self.head(), want)
            self.assertEqual(self.branches(), [])

    @unittest.skipUnless(shutil.which("jq"), "jq not installed")
    def test_an_edit_on_top_of_the_entrypoints_is_saved(self):
        self.run_copy()
        self.approvals()
        with (self.user / OVERLAY).open("a") as f:
            f.write("\n")
        self.run_copy()
        self.assertEqual(len(self.branches()), 1)

    # -- off ------------------------------------------------------------------------------------
    def test_no_key_is_one_line(self):
        for key in (self.tmp / "none", self.tmp / "empty"):
            (self.tmp / "empty").write_text("")
            out = self.run_copy(KEY_FILE=str(key))
            self.assertEqual(len(out.splitlines()), 1)
            self.assertIn("lifeos-user-readonly-deploy-key", out)
            self.assertFalse(self.user.exists())
        self.assertFalse(self.ssh_log.exists())

    def test_anything_but_on_touches_nothing(self):
        self.run_copy()
        (self.user / "ABOUTME.md").write_text("hub\n")
        self.upstream({"ABOUTME.md": "v2\n"})
        self.ssh_log.unlink()
        before = self.snapshot(self.user)
        for switch in ("off", None, "", "ON", "true", "1"):
            out = self.run_copy(switch=switch)
            self.assertEqual(len(out.splitlines()), 1, switch)
            self.assertIn("off", out)
            self.assertEqual(self.snapshot(self.user), before)
        self.assertFalse(self.ssh_log.exists())

    def test_the_script_has_no_push(self):
        code = "\n".join(l for l in SCRIPT.splitlines() if not l.lstrip().startswith("#"))
        self.assertIsNone(re.search(r"\bpush\b", code))


if __name__ == "__main__":
    unittest.main()
