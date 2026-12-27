"""T3 Code in agentbox-pc (README §T3 Code): the image stage, the limits, the one way in, and the
entrypoint's step against a stand-in program.

What it is on the wire was tried once with the real program (README §T3 Code says what it did). These
tests hold what this repository decides: off everywhere but agentbox-pc, every limit in the policy, no
start without it, and the pairing link never in the pod's log.
"""
import ctypes
import fnmatch
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from tests.deploy import test_agentbox as base
from tests.test_image import final_stage, stage

ROOT = Path(__file__).resolve().parents[2]
COMPONENT = ROOT / "deploy/k8s/components/t3code"
POLICY = COMPONENT / "policy.json"
CLAUDE = COMPONENT / "claude-settings.json"
ENTRYPOINT = ROOT / "entrypoint.sh"
PAIR = ROOT / "agentbox-t3-pair.sh"
HOST = "t3-pc.lab.apj.dev"
needs_jq = unittest.skipUnless(shutil.which("jq"), "jq not on PATH")


class Image(unittest.TestCase):
    def test_a_stage_of_its_own_with_a_pinned_checked_download(self):
        ins = stage("t3code")
        self.assertRegex(ins[0][1], r"^debian:\S+@sha256:[0-9a-f]{64} AS t3code$")  # not FROM toolchains
        args = dict(a.split("=", 1) for i, a in ins if i == "ARG")
        self.assertRegex(args["T3CODE_VERSION"], r"^\d+\.\d+\.\d+$")
        self.assertRegex(args["T3CODE_SHA256"], r"^[0-9a-f]{64}$")
        runs = " ".join(a for i, a in ins if i == "RUN")
        self.assertIn('echo "${T3CODE_SHA256}  t3.tgz" | sha256sum -c -', runs)
        self.assertLess(runs.index("sha256sum -c"), runs.index("tar -xzf t3.tgz"))
        self.assertIn(("COPY", "curlrc /root/.curlrc"), ins)
        for name in ("toolchains", "sources"):
            self.assertNotIn("T3CODE", " ".join(a for _, a in stage(name)))

    def test_root_owned_read_only_checked_and_not_on_path(self):
        self.assertIn("chmod -R u=rwX,go=rX /out/t3code", " ".join(a for i, a in stage("t3code") if i == "RUN"))
        final = final_stage()
        at = final.index(("COPY", "--from=t3code /out/t3code /opt/t3code"))  # no --chown: root's
        check = next(n for n, (i, a) in enumerate(final) if i == "RUN" and "/opt/t3code/t3 --version" in a)
        self.assertLess(at, check)
        self.assertLess(at, next(n for n, (i, _) in enumerate(final) if i == "USER"))
        for i, a in final:
            if i == "ENV":
                self.assertNotIn("t3code", a.lower())
            self.assertNotRegex(a, r"ln -s \S*/opt/t3code")
        self.assertNotIn("/etc/t3code", " ".join(a for _, a in final))  # the limits come from the cluster


class Limits(unittest.TestCase):
    def setUp(self):
        self.policy = json.loads(POLICY.read_text())
        self.claude = json.loads(CLAUDE.read_text())["permissions"]

    def test_the_policy_holds_every_limit(self):
        self.assertEqual(self.policy["schemaVersion"], 1)
        self.assertTrue(self.policy["organization"])
        limits = self.policy["limits"]
        self.assertEqual(limits["maxRuntimeMode"], "auto")  # full-access is the one above it
        self.assertIs(limits["connect"], False)
        self.assertIs(limits["telemetry"], False)
        self.assertEqual(limits["updates"], {"mode": "off"})
        self.assertEqual(limits["clients"], ["remote"])  # without it no other device gets in
        # Tether's hooks are Claude's: another agent here would ask nobody.
        self.assertEqual(limits["providers"]["allowedDrivers"], ["claudeAgent"])
        # Ways around the pod's closed network, and a repository's own commands that ask nobody.
        for name in ("webhookTasks", "browserCookieImport", "previewTunnel", "worktreeLayoutCommands"):
            self.assertIs(limits[name], False, name)
        # false would also refuse the links that Andrew's other machines make to this one.
        self.assertNotIn("linkedEnvironments", limits)
        self.assertNotIn("remote", self.policy)  # a pointer to a policy on a web server

    def test_new_threads_ask_first_and_nothing_updates_itself(self):
        self.assertEqual(self.policy["settings"], {
            "defaultRuntimeMode": {"value": "approval-required", "locked": True},
            "autoUpdateProviders": {"value": False, "locked": True},
            "enableProviderUpdateChecks": {"value": False, "locked": True}})

    def test_claude_is_the_images_and_starts_with_the_settings_file(self):
        self.assertEqual(self.policy["limits"]["providers"]["instances"], {"claudeAgent": {
            "locked": True, "binaryPath": "/usr/local/bin/claude",
            "launchArgs": "--settings /etc/t3code/claude-settings.json"}})

    def test_claude_settings(self):
        self.assertEqual(self.claude["disableBypassPermissionsMode"], "disable")
        deny = self.claude["deny"]
        for rule in ("Bash(t3 *)", "Bash(*/opt/t3code/*)", "Bash(*agentbox-t3-pair*)",
                     "Read(~/.t3code-server/userdata/secrets/**)", "Read(~/.t3code-server/userdata/state*)",
                     "Read(~/.t3code-server/server.log*)", "Edit(~/.t3code-server/userdata/**)"):
            self.assertIn(rule, deny)
        # An agent here does not ask for a link to another machine, nor to move its thread to one.
        self.assertIn("mcp__t3-code__t3_environment_link", deny)
        self.assertIn("mcp__t3-code__t3_thread_handoff", deny)
        self.assertNotIn("allow", self.claude)

    def test_threads_can_still_work_in_their_worktree_and_read_what_was_attached(self):
        # T3 Code puts both under its data directory, and a deny rule cannot be lifted by an allow.
        for rule in self.claude["deny"]:
            if rule.startswith("mcp__"):
                continue
            tool, pattern = rule.rstrip(")").split("(", 1)
            for path in ("~/.t3code-server/worktrees/x/y", "~/.t3code-server/userdata/attachments/a.png"):
                if (tool, "attachments" in path) == ("Edit", True):
                    continue
                call = f"cat {path}" if tool == "Bash" else path
                self.assertFalse(fnmatch.fnmatchcase(call, pattern), (rule, path))


@base.needs_kustomize
class Deployed(unittest.TestCase):
    def setUp(self):
        self.objs = base.build(base.PC)
        self.pod = base.statefulset(self.objs)["spec"]["template"]["spec"]
        (self.c,) = self.pod["containers"]
        self.env = {e["name"]: e for e in self.c["env"]}

    def one(self, kind, prefix="t3code"):
        (o,) = [o for o in base.by_kind(self.objs, kind) if o["metadata"]["name"].startswith(prefix)]
        return o

    def test_on_in_agentbox_pc_and_in_no_other_overlay(self):
        self.assertEqual(self.env["AGENTBOX_T3CODE"]["value"], "on")
        for overlay in (base.LIVE, base.LAB, base.PROD, base.HUB):
            self.assertNotIn("t3code", json.dumps(base.build(overlay)).lower(), overlay)
        for f in base.DEPLOY.rglob("kustomization.yaml"):
            if f.parent not in (base.PC, COMPONENT):
                self.assertNotIn("t3code", f.read_text(), f)

    def test_listens_on_the_pods_address_and_leaves_tetherds_listener_off(self):
        self.assertEqual(self.env["AGENTBOX_T3CODE_ADDR"]["valueFrom"], {"fieldRef": {"fieldPath": "status.podIP"}})
        self.assertNotIn("POD_IP", self.env)
        self.assertEqual(self.c["ports"], [{"name": "t3code", "containerPort": 3773, "protocol": "TCP"}])
        self.assertFalse(self.pod.get("hostNetwork"))
        # A Service called t3code would otherwise put T3CODE_PORT=tcp://... in the environment.
        self.assertIs(self.pod["enableServiceLinks"], False)

    def test_the_limits_are_mounted_read_only_and_required(self):
        cm = self.one("ConfigMap")
        self.assertEqual({k: json.loads(v) for k, v in cm["data"].items()},
                         {f.name: json.loads(f.read_text()) for f in (POLICY, CLAUDE)})
        (vol,) = [v for v in self.pod["volumes"] if v["name"] == "t3code-policy"]
        self.assertEqual(vol["configMap"], {"name": cm["metadata"]["name"], "defaultMode": 0o444})  # not optional
        self.assertEqual({m["mountPath"]: (m["subPath"], m["readOnly"]) for m in self.c["volumeMounts"]
                          if m["name"] == "t3code-policy"},
                         {f"/etc/t3code/{f.name}": (f.name, True) for f in (POLICY, CLAUDE)})

    def test_only_traefiks_pods_on_3773_get_in(self):
        ingress = {p["metadata"]["name"]: p["spec"] for p in base.by_kind(self.objs, "NetworkPolicy")
                   if "Ingress" in p["spec"]["policyTypes"]}
        self.assertEqual(set(ingress), {"default-deny", "t3code-ingress"})
        self.assertNotIn("ingress", ingress["default-deny"])
        self.assertEqual(ingress["t3code-ingress"], {
            "podSelector": {"matchLabels": {"app": "agentbox"}}, "policyTypes": ["Ingress"],
            "ingress": [{"from": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "traefik"}},
                                   "podSelector": {"matchLabels": {"app.kubernetes.io/name": "traefik"}}}],
                         "ports": [{"protocol": "TCP", "port": 3773}]}]})
        svc = self.one("Service")["spec"]
        self.assertEqual(svc, {"type": "ClusterIP", "selector": {"app": "agentbox"},
                               "ports": [{"name": "http", "port": 3773, "targetPort": "t3code", "protocol": "TCP"}]})

    def test_the_route_is_https_behind_the_allow_list_with_its_dns_record(self):
        route = self.one("IngressRoute")
        self.assertEqual(route["metadata"]["annotations"], {
            "external-dns.alpha.kubernetes.io/hostname": HOST,
            "external-dns.alpha.kubernetes.io/target": "192.168.10.20",
            "external-dns.alpha.kubernetes.io/cloudflare-proxied": "false",
            "external-dns.alpha.kubernetes.io/ttl": "120",
            "kubernetes.io/ingress.class": "traefik-external"})
        self.assertEqual(route["spec"], {
            "entryPoints": ["websecure"],
            "routes": [{"match": f"Host(`{HOST}`)", "kind": "Rule",
                        # The address list first; the second is the box's own, so it names no namespace.
                        "middlewares": [{"name": "whitelist-auth", "namespace": "traefik"},
                                        {"name": "t3code-forwarded-https"}],
                        "services": [{"name": "t3code", "port": 3773}]}],
            "tls": {"secretName": "lab-apj-dev-tls"}})
        self.assertEqual(self.env["AGENTBOX_T3CODE_URL"]["value"], f"https://{HOST}")
        self.assertNotIn(".invalid", json.dumps(self.objs))  # the component's own host, never applied

    def test_a_web_socket_reaches_t3_code_marked_https(self):
        # Traefik marks one wss. T3 Code takes only "https" for https, and would refuse the app's
        # signature, which is for https://<host>/ws. This header and no other.
        (mw,) = base.by_kind(self.objs, "Middleware")
        self.assertEqual(mw["apiVersion"], "traefik.io/v1alpha1")
        self.assertEqual(mw["metadata"], {"name": "t3code-forwarded-https", "namespace": base.PC_NAMESPACE})
        self.assertEqual(mw["spec"], {"headers": {"customRequestHeaders": {"X-Forwarded-Proto": "https"}}})
        self.assertEqual(self.one("IngressRoute")["metadata"]["namespace"], mw["metadata"]["namespace"])

    def test_the_certificate_never_gets_into_the_pod(self):
        self.assertNotIn("lab-apj-dev-tls", json.dumps(self.pod))

    def test_the_platform_allows_the_middleware_and_labels_its_pods_so(self):
        traefik = base.platform("apps/networking/traefik/release.yaml").read_text()
        self.assertRegex(traefik, r"kubernetesCRD:\n(?:\s+\S.*\n)*?\s+allowCrossNamespace: true")
        self.assertIn("app.kubernetes.io/name: traefik", traefik)
        auth = base.docs(base.platform("apps/networking/traefik-kustomize/auth/middleware.yaml"))
        (mw,) = [d for d in auth if d["metadata"]["name"] == "whitelist-auth"]
        self.assertIn("192.168.1.0/24", mw["spec"]["ipAllowList"]["sourceRange"])


TOKEN = "PAIRINGSECRET42"
FAKE = """#!/usr/bin/env bash
# A stand-in for /opt/t3code/t3.
case "$1 ${2:-}" in
  "--version "*) echo "t3 v9.8.7"; exit 0 ;;
  "auth pairing")
    echo "[noise on stderr]" >&2
    [[ -e $T3_DIR/nolink ]] && { echo '{}'; exit 0; }
    printf '{"credential":"%s","pairUrl":"%s/pair#token=%s"}\\n' "$T3_TOKEN" "$5" "$T3_TOKEN"; exit 0 ;;
esac
echo run >>"$T3_DIR/runs"
printf '%s\\n' "$*" >"$T3_DIR/args"
env >"$T3_DIR/env"
echo "Pairing URL: http://x/pair#token=$T3_TOKEN"
echo "Pairing again: $T3_TOKEN" >&2
[[ -e $T3_DIR/flood ]] && for ((i = 0; i < 400; i++)); do printf 'line %0100d\\n' "$i"; done
[[ -e $T3_DIR/crash ]] && exit 7
if [[ -e $T3_DIR/deaf ]]; then trap '' TERM; else trap 'echo term >"$T3_DIR/term"; exit 0' TERM; fi
echo $$ >"$T3_DIR/pid"
while :; do sleep 0.1; done
"""


class Fixture(unittest.TestCase):
    """FAKE in place of the program, a home and a free port."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin = self.tmp / "t3"
        self.bin.write_text(FAKE)
        self.bin.chmod(0o755)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.data = self.home / ".t3code-server"
        self.policy = self.tmp / "policy.json"
        shutil.copy(POLICY, self.policy)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.home), "T3_DIR": str(self.tmp), "T3_TOKEN": TOKEN,
                    "AGENTBOX_T3CODE": "on", "AGENTBOX_T3CODE_ADDR": "127.0.0.1", "AGENTBOX_T3CODE_PORT": str(self.port),
                    "AGENTBOX_T3CODE_BIN": str(self.bin), "AGENTBOX_T3CODE_POLICY": str(self.policy),
                    "AGENTBOX_T3CODE_PAUSE": "1", "AGENTBOX_T3CODE_STOP": "1", "AGENTBOX_STOP_TIMEOUT": "30", "AGENTBOX_RUNTIME_DIR": str(self.tmp / "rt"),
                    "HERDR_PANE_ID": "p1", "TMUX_PANE": "%1", "TMUX": "x", "HC_TERMINAL_ID": "h"}


@needs_jq
class Shell(Fixture):
    """entrypoint.sh's start_t3code and shutdown."""

    def start(self, script, **env):
        """The entrypoint sourced, `script` run in it, as a process of its own; its output is the pod's log."""
        self.out = self.tmp / "pod.log"
        with self.out.open("w") as f:
            p = subprocess.Popen(["bash", "-c", 'source "$1"; ' + script, "bash", str(ENTRYPOINT)], stdout=f,
                                 stderr=subprocess.STDOUT, env={**self.env, **env}, start_new_session=True)
        self.addCleanup(self.reap, p)
        return p

    def reap(self, p):
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.wait()

    def until(self, check, what, seconds=15):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if check():
                return
            time.sleep(0.05)
        self.fail(f"never: {what}\n{self.out.read_text()}")

    def refused(self, why, **env):
        (self.tmp / "runs").unlink(missing_ok=True)  # another sub-test's start is not this one's
        p = self.start("start_t3code; wait", **env)
        try:
            self.assertEqual(p.wait(timeout=20), 0)
        except subprocess.TimeoutExpired:
            self.reap(p)
            self.fail(f"it was started:\n{self.out.read_text()}")
        self.assertIn(why, self.out.read_text())
        self.assertFalse((self.tmp / "runs").exists())

    def runs(self):
        f = self.tmp / "runs"
        return len(f.read_text().splitlines()) if f.exists() else 0

    def test_off_unless_the_switch_says_on(self):
        for value in ("", "off", "1", "true", "ON"):
            self.refused("agentbox: t3code off", AGENTBOX_T3CODE=value)
        del self.env["AGENTBOX_T3CODE"]
        self.refused("agentbox: t3code off")
        self.assertFalse(self.data.exists())

    def test_not_without_a_policy_that_turns_both_off(self):
        good = json.loads(POLICY.read_text())
        # Empty: jq 1.6 and older end with 0 for it, even with -e. Two: only one of them may be in force.
        bad = [None, "", "\n", "{", "[]", "{}", "true", json.dumps(good) * 2, json.dumps([good])]
        for change in ({"maxRuntimeMode": "full-access"}, {"maxRuntimeMode": None}, {"maxRuntimeMode": "new-mode"},
                       {"connect": True}, {"connect": None}, {"connect": "false"}):
            bad.append(json.dumps({**good, "limits": {**good["limits"], **change}}))
        bad.append(json.dumps({k: v for k, v in good.items() if k != "limits"}))
        for text in bad:
            with self.subTest(text):
                if text is None:
                    self.policy.unlink()
                else:
                    self.policy.write_text(text)
                self.refused("t3code not started: ")
                self.assertIn("full access and T3 Connect off", self.out.read_text())

    def test_not_on_every_address_nor_on_none(self):
        for addr in ("", "0.0.0.0", "::", "localhost", "127.0.0.1 --lan"):
            self.refused("not one IPv4 address", AGENTBOX_T3CODE_ADDR=addr)

    def test_not_when_the_port_is_taken(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", self.port))
            s.listen()
            self.refused(f"t3code not started: port {self.port} is taken")

    def test_nor_without_the_program_or_its_folder(self):
        self.data.write_text("in the way")
        self.refused("t3code not started: cannot write")
        self.refused("t3code not started: no /nowhere", AGENTBOX_T3CODE_BIN="/nowhere")

    def test_what_it_is_started_with(self):
        self.start("export TETHER_BEFORE=1; mapfile -d '' -t pane_env < <(env -0); export TETHERD_ONLY=1; "
                   "start_t3code; wait")
        self.until((self.tmp / "pid").exists, "started")
        self.assertEqual((self.tmp / "args").read_text().strip(), f"serve --host 127.0.0.1 --port {self.port}")
        env = dict(line.split("=", 1) for line in (self.tmp / "env").read_text().splitlines() if "=" in line)
        for name in ("HERDR_PANE_ID", "TMUX_PANE", "TMUX", "HC_TERMINAL_ID", "TETHERD_ONLY"):
            self.assertNotIn(name, env)
        self.assertEqual((env["T3CODE_HOME"], env["T3CODE_TELEMETRY_ENABLED"], env["T3CODE_NO_BROWSER"],
                          env["TETHER_BEFORE"]), (str(self.data), "false", "true", "1"))
        self.assertEqual(self.data.stat().st_mode & 0o777, 0o700)

    def test_the_pairing_link_is_in_a_private_file_and_not_in_the_pods_log(self):
        self.start("start_t3code; wait")
        log = self.data / "server.log"
        self.until(lambda: log.exists() and log.read_text().count(TOKEN) == 2, "both lines in the file")
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        out = self.out.read_text()
        self.assertNotIn(TOKEN, out)
        self.assertRegex(out, r"^agentbox: t3code started \(pid \d+, version 9\.8\.7\)\n$")

    def test_a_log_that_is_no_plain_file_neither_holds_up_the_start_nor_gets_the_link(self):
        # A pipe nobody reads would hang main() on every start; a link could lead to the pod's log.
        self.data.mkdir()
        log = self.data / "server.log"
        for make in (lambda: os.mkfifo(log), lambda: log.symlink_to("/dev/stdout"),
                     lambda: log.symlink_to(self.tmp / "elsewhere"), log.mkdir):
            make()
            self.refused("t3code not started: ")
            self.assertIn("server.log is not a plain file", self.out.read_text())
            self.assertFalse((self.tmp / "elsewhere").exists())
            log.rmdir() if log.is_dir() else log.unlink()

    def test_a_link_put_in_the_logs_place_while_it_runs_gets_nothing(self):
        log = self.data / "server.log"
        self.start("start_t3code; wait", AGENTBOX_T3CODE_LOG_MAX="10")
        self.until((self.tmp / "pid").exists, "started")
        self.until(lambda: log.exists() and TOKEN in log.read_text(), "the first lines")
        log.unlink()
        log.symlink_to("/dev/stdout")
        os.kill(int((self.tmp / "pid").read_text()), signal.SIGKILL)  # the next one opens the file again
        self.until(lambda: self.runs() >= 2, "a second start")
        self.until(lambda: "cannot write its log" in self.out.read_text(), "a line that says so")
        self.assertNotIn(TOKEN, self.out.read_text())

    def test_a_folder_in_the_old_logs_place_does_not_let_the_log_grow(self):
        (self.data / "server.log.1").mkdir(parents=True)
        (self.tmp / "flood").touch()
        self.start("start_t3code; wait", AGENTBOX_T3CODE_LOG_MAX="10000")
        log = self.data / "server.log"
        self.until(lambda: log.exists() and f"line {399:0100d}" in log.read_text(), "the last line")
        self.assertLess(log.stat().st_size, 10000 + 8193)

    def test_its_output_is_kept_small(self):
        (self.tmp / "flood").touch()
        self.start("start_t3code; wait", AGENTBOX_T3CODE_LOG_MAX="10000")
        log = self.data / "server.log"
        self.until(lambda: log.exists() and f"line {399:0100d}" in log.read_text(), "the last line")
        files = sorted(self.data.glob("server.log*"))
        self.assertEqual([f.name for f in files], ["server.log", "server.log.1"])
        for f in files:
            self.assertLess(f.stat().st_size, 10000 + 8193)
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)

    def test_a_crash_restarts_it_and_leaves_the_box_alone(self):
        (self.tmp / "crash").touch()
        p = self.start("start_t3code; wait")
        self.until(lambda: self.runs() >= 2, "a second start")
        self.assertIsNone(p.poll())
        out = self.out.read_text()
        self.assertIn("agentbox: t3code exited (7); restarting in 1s", out)
        (self.tmp / "crash").unlink()
        self.until((self.tmp / "pid").exists, "running again")
        self.assertIn("restarting in 2s", self.out.read_text())  # waits longer each time

    def test_a_kill_leaves_only_the_entrypoints_own_lines(self):
        self.start("start_t3code; wait")
        self.until((self.tmp / "pid").exists, "started")
        os.kill(int((self.tmp / "pid").read_text()), signal.SIGKILL)
        self.until(lambda: self.runs() >= 2, "a second start")
        out = self.out.read_text()
        self.assertIn("agentbox: t3code exited (137); restarting in 1s", out)
        for line in out.splitlines():
            self.assertRegex(line, r"^agentbox: t3code ")

    def shut_down(self):
        # Orphans come to this process, which does not collect them, as in a container whose PID 1 does
        # not: a T3 Code that the entrypoint killed and did not wait for stays there as a zombie.
        libc = ctypes.CDLL(None, use_errno=True)
        self.assertEqual(libc.prctl(36, 1, 0, 0, 0), 0)  # PR_SET_CHILD_SUBREAPER
        self.addCleanup(libc.prctl, 36, 0, 0, 0, 0)
        p = self.start("trap shutdown TERM; start_t3code; sleep 60 & wait $!")
        self.until((self.tmp / "pid").exists, "started")
        pid = int((self.tmp / "pid").read_text())
        p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(timeout=45), 0)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertIn("agentbox: t3code stopped", self.out.read_text())
        self.assertIn("agentbox: shutdown: done", self.out.read_text())
        self.assertEqual(self.runs(), 1)

    def test_shutdown_stops_it(self):
        self.shut_down()
        self.assertTrue((self.tmp / "term").exists())

    def test_shutdown_kills_one_that_does_not_listen(self):
        (self.tmp / "deaf").touch()
        self.shut_down()

    def test_main_starts_it_after_tetherd_and_the_hooks(self):
        main = ENTRYPOINT.read_text().split("main() {", 1)[1]
        order = [main.index(s) for s in ("  setup_claude_hooks", "< <(env -0) || true", "  start_tetherd\n", "  start_t3code || true\n")]
        self.assertEqual(order, sorted(order))
        stop = ENTRYPOINT.read_text().split("shutdown() {", 1)[1].split("\n}\n", 1)[0]
        self.assertLess(stop.index('kill -TERM "$t3code_sup_pid"'), stop.index('kill -TERM "$tetherd_pid"'))


@needs_jq
class Pair(Fixture):
    """agentbox-t3-pair."""

    def pair(self, **env):
        e = {**self.env, "AGENTBOX_T3CODE_URL": f"https://{HOST}", **env}
        return subprocess.run(["bash", str(PAIR)], env=e, capture_output=True, text=True, timeout=30)

    def serving(self):
        s = socket.socket()
        self.addCleanup(s.close)
        s.bind(("127.0.0.1", self.port))
        s.listen()

    def test_prints_the_link_for_the_https_address_and_nothing_else(self):
        self.serving()
        p = self.pair()
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, f"https://{HOST}/pair#token={TOKEN}\n", ""))

    def test_says_why_not(self):
        p = self.pair()
        self.assertIn("not running", p.stderr)
        self.serving()
        for env, why in (({"AGENTBOX_T3CODE": "off"}, "is off"), ({"CLAUDECODE": "1"}, "agent's session"),
                         ({"AGENTBOX_T3CODE_URL": f"http://{HOST}"}, "https"), ({"AGENTBOX_T3CODE_URL": ""}, "https")):
            p = self.pair(**env)
            self.assertIn(why, p.stderr)
            self.assertEqual((p.returncode, p.stdout), (1, ""))
        (self.tmp / "nolink").touch()
        p = self.pair()
        self.assertEqual((p.returncode, p.stdout), (1, ""))


if __name__ == "__main__":
    unittest.main()
