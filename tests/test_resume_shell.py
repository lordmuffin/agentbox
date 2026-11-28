"""entrypoint.sh's resume step, run against a fake herdr and a fake resume.py.

- At most $AGENTBOX_MAX_LIVE_AGENTS plan agents run after a start: agents herdr
  restored count first, and plans past the cap are deferred, not started. Without
  this a box with 17 in-progress plans started an agent for every one of them, the
  ones prune had just stripped included, and was OOM-killed at 14Gi on every start
  (2026-11-28).
- Each plan has one "herd <agent>" tab in the agentbox workspace, reused on every
  start, and duplicates older images left behind are closed (595 tabs, same day).

Needs bash and jq, as the image has; skipped without jq.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRYPOINT = ROOT / "entrypoint.sh"

# A stateful herdr: just enough of the CLI's JSON for resume_plans. State is a JSON file;
# every call is appended to a log as one argv line.
FAKE_HERDR = r'''#!/usr/bin/env python3
import json, os, sys
state_path, log_path = os.environ["HERDR_STATE"], os.environ["HERDR_LOG"]
st = json.load(open(state_path))
argv = sys.argv[1:]
open(log_path, "a").write(json.dumps(argv) + "\n")

def opt(name):
    return argv[argv.index(name) + 1] if name in argv else None

def out(result):
    print(json.dumps({"id": "fake", "result": result}))

def save():
    json.dump(st, open(state_path, "w"))

def new_tab(ws, label):
    st["n"] += 1
    tab = {"tab_id": f"{ws}:t{st['n']}", "label": label, "workspace_id": ws}
    pane = {"pane_id": f"{ws}:p{st['n']}", "tab_id": tab["tab_id"], "workspace_id": ws}
    st["tabs"].append(tab)
    st["panes"].append(pane)
    return tab, pane

cmd = argv[:2]
if cmd == ["workspace", "list"]:
    out({"workspaces": st["workspaces"]})
elif cmd == ["workspace", "create"]:
    ws = {"workspace_id": f"w{len(st['workspaces']) + 1}", "label": opt("--label")}
    st["workspaces"].append(ws)
    save()
    out({"workspace": ws})
elif cmd == ["tab", "list"]:
    out({"tabs": [t for t in st["tabs"] if t["workspace_id"] == opt("--workspace")]})
elif cmd == ["tab", "close"]:
    st["tabs"] = [t for t in st["tabs"] if t["tab_id"] != argv[2]]
    st["panes"] = [p for p in st["panes"] if p["tab_id"] != argv[2]]
    save()
    out({})
elif cmd == ["tab", "create"]:
    tab, pane = new_tab(opt("--workspace"), opt("--label"))
    save()
    out({"tab": tab, "root_pane": pane})
elif cmd == ["pane", "list"]:
    out({"panes": [p for p in st["panes"] if p["workspace_id"] == opt("--workspace")]})
elif cmd == ["pane", "run"]:
    out({})
elif cmd == ["agent", "get"]:
    sys.exit(0 if argv[2] in st["agents"] else 1)
elif cmd == ["agent", "start"]:
    st["agents"].append(argv[2])
    save()
    out({})
elif cmd == ["worktree", "list"]:
    out({"worktrees": []})
elif cmd == ["worktree", "open"]:
    ws = f"wt{len(st['workspaces']) + 1}"
    st["workspaces"].append({"workspace_id": ws, "label": opt("--label")})
    _, pane = new_tab(ws, "1")
    save()
    out({"root_pane": pane})
else:
    sys.exit(2)
'''

# resume.py scan stand-in: prints $FAKE_PLANS and records its argv.
FAKE_RESUME = r'''#!/usr/bin/env python3
import os, sys
open(os.environ["RESUME_ARGV"], "w").write(" ".join(sys.argv[1:]))
sys.stdout.write(open(os.environ["FAKE_PLANS"]).read())
'''


@unittest.skipUnless(shutil.which("jq"), "the entrypoint needs jq")
class ResumeShell(unittest.TestCase):
    def setUp(self):
        if 'if [[ ${BASH_SOURCE[0]} == "$0" ]]; then main "$@"; fi' not in ENTRYPOINT.read_text():
            self.fail("entrypoint.sh runs main when sourced; not sourcing it")
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = self.tmp / "bin"
        self.lib = self.tmp / "lib"
        self.run_dir = self.tmp / "run"
        for d in (self.bin, self.lib, self.run_dir):
            d.mkdir()
        for path, text in ((self.bin / "herdr", FAKE_HERDR), (self.lib / "resume.py", FAKE_RESUME)):
            path.write_text(text)
            path.chmod(0o755)
        self.state = {"n": 0, "workspaces": [], "tabs": [], "panes": [], "agents": []}
        self.plans = []

    def plan(self, agent, action="resume"):
        wt = self.tmp / "wt" / agent
        wt.mkdir(parents=True, exist_ok=True)
        self.plans.append({"action": action, "branch": f"feat/{agent}", "repo": str(self.tmp / "repo"),
                           "agent": agent, "kind": "claude", "stage": "1", "status": "running",
                           "permission_auto": False, "worktree": str(wt), "agent_args": ["--continue"],
                           "reason": "" if action == "resume" else "status complete: plan is complete"})

    def agentbox_ws(self, *labels):
        """The agentbox workspace, as herdr restored it, with tabs of these labels in order."""
        self.state["workspaces"].append({"workspace_id": "w1", "label": "agentbox"})
        for label in labels:
            self.state["n"] += 1
            tab = f"w1:t{self.state['n']}"
            self.state["tabs"].append({"tab_id": tab, "label": label, "workspace_id": "w1"})
            self.state["panes"].append({"pane_id": f"w1:p{self.state['n']}", "tab_id": tab, "workspace_id": "w1"})

    def resume(self, **env):
        state, log = self.tmp / "herdr.json", self.tmp / "herdr.log"
        state.write_text(json.dumps(self.state))
        plans = self.tmp / "plans.jsonl"
        plans.write_text("".join(json.dumps(p) + "\n" for p in self.plans))
        base = {"PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(self.tmp),
                "AGENTBOX_LIB": str(self.lib), "AGENTBOX_RUNTIME_DIR": str(self.run_dir),
                "AGENTBOX_MAX_LIVE_AGENTS": "2", "HERDR_STATE": str(state), "HERDR_LOG": str(log),
                "FAKE_PLANS": str(plans), "RESUME_ARGV": str(self.tmp / "resume-argv")}
        p = subprocess.run(["bash", "-c", 'source "$1" && resume_plans', "bash", str(ENTRYPOINT)],
                           env={**base, **env}, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        self.calls = [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
        self.after = json.loads(state.read_text())
        return p.stdout.splitlines()

    def started(self):
        return [c[2] for c in self.calls if c[:2] == ["agent", "start"]]

    def herd_runs(self):
        return [c[2] for c in self.calls if c[:2] == ["pane", "run"]]

    def test_fresh_starts_stop_at_the_cap_and_the_rest_are_deferred(self):
        for a in ("a", "b", "c", "d"):
            self.plan(a)
        lines = self.resume()
        self.assertEqual(self.started(), ["a", "b"])
        deferred = [l for l in lines if l.startswith("agentbox: resume deferred")]
        self.assertEqual([l.split()[3] for l in deferred], ["feat/c:", "feat/d:"])
        self.assertEqual(len(self.herd_runs()), 2)
        # A deferred plan opens nothing: no worktree workspace, no herd tab.
        opened = [c for c in self.calls if c[:2] == ["worktree", "open"]]
        self.assertEqual([c[c.index("--label") + 1] for c in opened], ["a", "b"])
        self.assertEqual(sorted(t["label"] for t in self.after["tabs"] if t["workspace_id"] == "w1"),
                         ["herd a", "herd b"])

    def test_restored_agents_count_first_wherever_they_are_in_the_order(self):
        for a in ("a", "b", "c"):
            self.plan(a)
        self.state["agents"] = ["c"]  # restored by herdr, last in the newest-first order
        lines = self.resume()
        self.assertEqual(self.started(), ["a"])  # c already fills one of the 2
        self.assertTrue(any(l.startswith("agentbox: resume deferred feat/b:") for l in lines), lines)
        self.assertTrue(any("agent c already exists" in l for l in lines), lines)
        self.assertEqual(len(self.herd_runs()), 2)  # a and c

    def test_restored_agents_are_resumed_even_over_the_cap(self):
        for a in ("a", "b", "c"):
            self.plan(a)
        self.state["agents"] = ["a", "b", "c"]
        self.resume(AGENTBOX_MAX_LIVE_AGENTS="1")
        self.assertEqual(self.started(), [])
        self.assertEqual(len(self.herd_runs()), 3)

    def test_zero_starts_nothing_and_a_non_number_means_six(self):
        for a in "abcdefgh":
            self.plan(a)
        self.resume(AGENTBOX_MAX_LIVE_AGENTS="0")
        self.assertEqual(self.started(), [])
        self.resume(AGENTBOX_MAX_LIVE_AGENTS="lots")
        self.assertEqual(self.started(), list("abcdef"))

    def test_skips_never_count_and_the_scan_is_newest_first(self):
        self.plan("done", action="skip")
        self.plan("a")
        self.resume(AGENTBOX_MAX_LIVE_AGENTS="1")
        self.assertEqual(self.started(), ["a"])
        self.assertIn("--newest-first", (self.tmp / "resume-argv").read_text().split())

    def test_an_existing_herd_tab_is_reused(self):
        self.agentbox_ws("1", "herd a")
        self.plan("a")
        self.resume()
        self.assertEqual([c for c in self.calls if c[:2] == ["tab", "create"]], [])
        self.assertEqual(self.herd_runs(), ["w1:p2"])

    def test_duplicate_herd_tabs_are_closed_keeping_the_newest(self):
        self.agentbox_ws("1", "herd a", "herd b", "herd a", "herd a", "herd b", "notes")
        self.plan("a")
        lines = self.resume()
        closed = [c[2] for c in self.calls if c[:2] == ["tab", "close"]]
        self.assertEqual(sorted(closed), ["w1:t2", "w1:t3", "w1:t4"])
        self.assertIn("agentbox: resume: closed 3 duplicate herd tabs in the agentbox workspace", lines)
        self.assertEqual([t["label"] for t in self.after["tabs"] if t["workspace_id"] == "w1"],
                         ["1", "herd a", "herd b", "notes"])
        self.assertEqual(self.herd_runs(), ["w1:p5"])  # the newest "herd a"

    def test_no_duplicates_logs_nothing_about_tabs(self):
        self.agentbox_ws("herd a")
        self.plan("a")
        lines = self.resume()
        self.assertFalse(any("duplicate herd tabs" in l for l in lines), lines)


if __name__ == "__main__":
    unittest.main()
