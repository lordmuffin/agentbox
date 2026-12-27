"""Static rules for the image, its entrypoint and its build workflow.

Ported from homelab-gitops tests/tdd/test_agentbox.py when the image moved here.

- Every FROM is pinned by digest, so a rebuild of the same VERSION gets the same base.
- tether and herd are private Forgejo repos. The read token for them reaches the
  build only through a BuildKit secret mount (`RUN --mount=type=secret`). An ARG,
  ENV or COPY would put it in the image's history or a layer, and the image is
  pulled by every node.
- It runs as `agent`, uid/gid 1000, because the PVC mounted at /home/agent is
  owned by that uid (fsGroup 1000).
- No GHCR build: the Forgejo build publishes git.apj.dev/lordmuffin/agentbox:sha-<7> for
  every main commit and moves deploy/lab; release.yml retags the image lab ran as
  v<VERSION> (never overwriting one) and moves deploy/live (deploy/README.md).
"""
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "Dockerfile"
VERSION = ROOT / "VERSION"
CURLRC = ROOT / "curlrc"
ENTRYPOINT = ROOT / "entrypoint.sh"
WORKFLOW = ROOT / ".forgejo/workflows/build.yml"
TESTS = ROOT / ".forgejo/workflows/test.yml"
RELEASE = ROOT / ".forgejo/workflows/release.yml"
TENANT = ROOT / ".forgejo/workflows/tenant.yml"
FORGEJO_IMAGE = "git.apj.dev/lordmuffin/agentbox"
SECRET_ID = "forgejo_read_token"
TOKENISH = re.compile(r"TOKEN|SECRET|PASSWORD|CREDENTIAL|_KEY\b", re.I)
ADDR = "tcp://buildkitd.buildkit.svc.cluster.local:1234"


def instructions():
    """The Dockerfile as (INSTRUCTION, args) pairs, continuations joined, comments dropped."""
    out, pending = [], ""
    for line in DOCKERFILE.read_text().splitlines():
        stripped = line.strip()
        if not pending and (not stripped or stripped.startswith("#")):
            continue
        if stripped.endswith("\\"):
            pending += stripped[:-1] + " "
            continue
        full = pending + stripped
        pending = ""
        word, _, rest = full.partition(" ")
        out.append((word.upper(), rest.strip()))
    return out


def triggers(wf):
    # PyYAML reads the bare key `on:` as True.
    return wf.get(True, wf.get("on"))


class Version(unittest.TestCase):
    def test_version_is_semver(self):
        self.assertRegex(VERSION.read_text().strip(), r"^\d+\.\d+\.\d+$")


class Dockerfile(unittest.TestCase):
    def setUp(self):
        self.ins = instructions()

    def test_every_from_is_pinned_by_digest(self):
        stages = set()
        for word, args in self.ins:
            if word != "FROM":
                continue
            ref = args.split()[0]
            if ref not in stages:  # else FROM <earlier stage>
                self.assertRegex(ref, r"@sha256:[0-9a-f]{64}$", args)
            if " AS " in args.upper():
                stages.add(args.split()[-1])

    def test_no_arg_or_env_carries_a_token(self):
        for word, args in self.ins:
            if word in ("ARG", "ENV"):
                names = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)=", args) or [args.split("=")[0]]
                for name in names:
                    self.assertNotRegex(name, TOKENISH, f"{word} {args}")

    def test_the_read_token_is_used_only_through_a_secret_mount(self):
        uses = [(w, a) for w, a in self.ins if SECRET_ID in a or "/run/secrets/" in a]
        self.assertTrue(uses, "the Dockerfile never reads the Forgejo read token")
        for word, args in uses:
            self.assertEqual(word, "RUN", args)
            self.assertIn(f"--mount=type=secret,id={SECRET_ID}", args)
        # Not copied in and not put in a URL, where git would keep it in .git/config.
        for word, args in self.ins:
            self.assertNotIn(SECRET_ID, args if word in ("COPY", "ADD") else "", args)
        self.assertNotRegex(DOCKERFILE.read_text(), r"https://[^/\s]*:[^@\s]*@")

    def test_runs_as_uid_1000(self):
        users = [a for w, a in self.ins if w == "USER"]
        self.assertTrue(users)
        self.assertIn(users[-1], ("1000", "1000:1000", "agent", "agent:agent"))
        text = DOCKERFILE.read_text()
        self.assertRegex(text, r"(?:groupadd|addgroup)[^\n]*(?:-g|--gid) 1000\b")
        self.assertRegex(text, r"(?:useradd|adduser)[^\n]*(?:-u|--uid) 1000\b")
        self.assertIn("/home/agent", text)

    def test_the_entrypoint_is_the_script(self):
        entry = [a for w, a in self.ins if w == "ENTRYPOINT"]
        self.assertEqual(len(entry), 1)
        self.assertIn("entrypoint.sh", entry[0])
        copied = " ".join(a for w, a in self.ins if w == "COPY")
        for f in ("entrypoint.sh", "resume.py", "prune_sessions.py", "resume-plan.sh",
                  "agentbox-plan.sh"):
            self.assertIn(f, copied)

    def test_final_stage_installs_pyyaml_for_the_agents_tests(self):
        # The pod has no PyPI egress, so `import yaml` works only if apt put it there.
        last = max(n for n, (i, _) in enumerate(self.ins) if i == "FROM")
        runs = " ".join(a for i, a in self.ins[last:] if i == "RUN")
        self.assertRegex(runs, r"apt-get install[^&]*\bpython3-yaml\b")

    def test_final_stage_can_run_make_test_offline(self):
        # homelab-gitops docs/agentbox.md §Test environment.
        last = max(n for n, (i, _) in enumerate(self.ins) if i == "FROM")
        final = self.ins[last:]
        runs = " ".join(a for i, a in final if i == "RUN")
        for pkg in ("python3-venv", "python3-pip", "xz-utils"):
            self.assertRegex(runs, r"apt-get install[^&]*\b" + pkg + r"\b")
        envs = " ".join(a for i, a in final if i == "ENV")
        self.assertIn("TDD_PREBAKED=/opt/homelab-test-env", envs)
        copies = " ".join(a for i, a in final if i == "COPY")
        self.assertIn("--from=testenv /opt/homelab-test-env /opt/homelab-test-env", copies)

    def test_final_stage_has_tethers_go_modules_without_network(self):
        # The pod's egress to proxy.golang.org drifts and GOMODCACHE is an emptyDir, so the
        # modules ship in the image as a file:// GOPROXY that falls back to the real one.
        last = max(n for n, (i, _) in enumerate(self.ins) if i == "FROM")
        final = self.ins[last:]
        envs = " ".join(a for i, a in final if i == "ENV")
        self.assertIn("GOPROXY=file:///opt/go-mod-seed,https://proxy.golang.org", envs)
        copies = " ".join(a for i, a in final if i == "COPY")
        self.assertIn("--from=gomod /out/go-mod-seed /opt/go-mod-seed", copies)
        text = DOCKERFILE.read_text()
        self.assertIn("FROM tether-src AS gomod", text)
        self.assertIn("go mod download", text)

    def test_testenv_bakes_from_a_commit_pinned_checkout(self):
        text = DOCKERFILE.read_text()
        self.assertRegex(text, r"ARG HOMELAB_GITOPS_REF=[0-9a-f]{40}\n")
        # The build bounds each attempt with `timeout`, so allow a wrapper between the env and the script.
        self.assertRegex(text, r"TDD_PREBAKED=/opt/homelab-test-env (?:timeout \d+ )?scripts/tdd/prebake\.sh")

    def test_every_curl_download_retries(self):
        # One dropped download (curl exit 92, a broken HTTP/2 stream) used to fail the whole build.
        settings = [line.strip() for line in CURLRC.read_text().splitlines()]
        self.assertIn("retry-all-errors", settings)  # plain retry does not cover exit 92
        for name in ("retry", "retry-delay", "connect-timeout", "speed-limit", "speed-time"):
            self.assertTrue(any(re.fullmatch(name + r" = [1-9]\d*", s) for s in settings), name)
        has_curlrc, stage, downloads = {}, None, 0  # stage name -> has the file by now
        for word, args in self.ins:
            if word == "FROM":
                stage = args.split()[-1]
                has_curlrc[stage] = has_curlrc.get(args.split()[0], False)
            elif word == "COPY" and args == "curlrc /root/.curlrc":
                has_curlrc[stage] = True
            elif word == "RUN":
                # curl as a command: at the start, or after a shell operator or `do`, not a package name.
                for cmd in re.findall(r"(?:^|[;&|(]|\b(?:do|then)\s)\s*(curl\s[^;&|]*)", args):
                    downloads += 1
                    self.assertTrue(has_curlrc[stage], f"stage {stage} has no curlrc: {cmd}")
                    if " -C - " in cmd:  # fj's own resume loop, checked in the next test
                        continue
                    # Only a file named by curl itself is emptied before a retry.
                    self.assertRegex(cmd, r"^curl -fsSLo \S+ ", cmd)
        self.assertGreater(downloads, 0)
        self.assertFalse(has_curlrc[stage], "the final image must not carry the build's curlrc")

    def test_fj_resumes_in_a_run_of_its_own(self):
        # Codeberg cancelled three tries in a row in one build, so a retry must not start from byte 0.
        runs = [a for w, a in self.ins if w == "RUN" and "codeberg.org" in a]
        self.assertEqual(len(runs), 1)
        run = runs[0]
        self.assertEqual(len(re.findall(r"\bcurl\s", run)), 1, "fj shares its RUN with another download")
        self.assertRegex(run, r"^for attempt in [\d ]+; do\s+curl --retry 0 -C - -fsSLo fj\.tgz \S+ && break;")
        # Checked after the loop, whichever way it ended, and before unpacking.
        self.assertRegex(run, r'done;\s+echo "\$\{FJ_SHA256\}  fj\.tgz" \| sha256sum -c -\s+&& tar -xzf fj\.tgz ')

    def test_tests_and_ci_stay_out_of_the_image(self):
        ignore = (ROOT / ".dockerignore").read_text().split()
        for entry in ("tests/", ".forgejo/", ".github/", ".git"):
            self.assertIn(entry, ignore)


class Entrypoint(unittest.TestCase):
    def setUp(self):
        self.text = ENTRYPOINT.read_text()

    def test_tetherd_needs_no_home_assistant_token(self):
        # Web Push only since tether #48: an HA token gate would keep tetherd down.
        start = self.text.split("start_tetherd() {", 1)[1].split("\n}\n", 1)[0]
        self.assertNotIn("HA_TOKEN", start)
        self.assertNotRegex(self.text, r"export TETHER_HA_")

    def test_app_sign_in_is_all_three_settings_or_none(self):
        # tetherd refuses to start on a partial --app-* set (homelab-gitops #895).
        start = self.text.split("start_tetherd() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn('private_copy "$AGENTBOX_APP_SESSION_KEY_FILE" app-session.key', start)
        self.assertIn("unset TETHER_APP_OIDC_ISSUER TETHER_APP_OIDC_CLIENT_ID TETHER_APP_SESSION_KEY_FILE", start)

    def test_vapid_key_is_a_private_copy_or_on_the_home_volume(self):
        start = self.text.split("start_tetherd() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn('private_copy "$AGENTBOX_VAPID_KEY_FILE" vapid.key', start)
        self.assertIn("TETHER_WEBPUSH_KEY=$HOME/.tether/vapid.key", start)

    def test_proxy_listens_on_the_pod_ip(self):
        # tetherd refuses 0.0.0.0 and names, so --proxy-addr comes from POD_IP
        # (homelab-gitops test_tether_proxy.py checks the StatefulSet sets it).
        self.assertIn("export TETHER_PROXY_ADDR=$POD_IP:7443", self.text)

    def test_jev_key_is_a_private_copy_and_jev_goes_off_without_it(self):
        # Same rule as suggestions: tetherd refuses a group-readable key file.
        start = self.text.split("start_tetherd() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn('private_copy "$TETHER_JEV_KEY_FILE" jev.key', start)
        self.assertIn("unset TETHER_JEV_URL TETHER_JEV_KEY_FILE", start)

    def test_blocks_are_on_for_tetherd_and_overridable(self):
        # tetherd registers list_blocks/get_block/run_block only when started with
        # --blocks (TETHER_BLOCKS=true); a plain `tetherd serve` leaves them out of TetherMCP.
        start = self.text.split("start_tetherd() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("export TETHER_BLOCKS=${TETHER_BLOCKS:-true}", start)
        self.assertLess(start.index("export TETHER_BLOCKS="), start.index("tetherd serve"))
        self.assertNotIn("--blocks", start)  # one way to set it: the env var

    def test_proxy_stays_off_without_a_pem_ca(self):
        # A non-empty file is not enough: the listener needs a PEM CA.
        self.assertIn("BEGIN CERTIFICATE", self.text)


    def test_tetherd_gets_a_private_copy_of_the_suggest_key(self):
        # tetherd refuses a group-readable key file and exits, and fsGroup makes the
        # mount 0440. So the entrypoint copies it to the runtime dir at 0600, and turns
        # suggestions off (rather than sending no key) when the item doesn't exist yet.
        self.assertIn('private_copy "$TETHER_SUGGEST_KEY_FILE" litellm.key', self.text)
        self.assertIn("unset TETHER_SUGGEST_URL TETHER_SUGGEST_KEY_FILE", self.text)


class Federation(unittest.TestCase):
    """Federation secrets (tether docs/federation.md): private copies, never a stopped hub."""

    def setUp(self):
        self.text = ENTRYPOINT.read_text()

    def test_start_tetherd_handles_federation_after_the_hmac_copy(self):
        start = self.text.split("start_tetherd() {", 1)[1].split("\n}\n", 1)[0]
        self.assertLess(start.index("export TETHER_HMAC_SECRET_FILE=$hmac"), start.index("federation_secrets"))
        self.assertLess(start.index("federation_secrets"), start.index("tetherd serve"))

    def test_every_secret_is_a_private_copy(self):
        body = self.text.split("federation_secrets() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn('private_copy "$file" "satellite-$name.secret"', body)
        self.assertIn('private_copy "$TETHER_HUB_SECRET_FILE" hub.secret', body)

    def test_sourcing_does_not_run_main(self):
        self.assertTrue(self.text.rstrip().endswith('if [[ ${BASH_SOURCE[0]} == "$0" ]]; then main "$@"; fi'))


class FederationShell(unittest.TestCase):
    """Sources entrypoint.sh and runs federation_secrets in a clean environment."""

    def setUp(self):
        # Without the guard, sourcing runs main(): it would start herdr, tetherd and sshd.
        if 'if [[ ${BASH_SOURCE[0]} == "$0" ]]; then main "$@"; fi' not in ENTRYPOINT.read_text():
            self.fail("entrypoint.sh runs main when sourced; not sourcing it")
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.run_dir = self.tmp / "run"
        self.run_dir.mkdir(mode=0o700)
        self.hmac = self.secret("hmac", "h" * 64)

    def secret(self, name, value, mode=0o440):
        path = self.tmp / "mnt" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(value + "\n")
        path.chmod(mode)
        return path

    def federate(self, **env):
        """Run federation_secrets; return (log lines, resulting TETHER_* env)."""
        script = (
            'source "$1" && TETHER_HMAC_SECRET_FILE=$(private_copy "$2" tether-hmac.key) '
            '&& federation_secrets && env | grep "^TETHER_" | grep -v "^TETHER_\\(HMAC\\|PROXY\\|APPROVAL\\|LOKI\\)" || true'
        )
        base = {"PATH": os.environ["PATH"], "HOME": str(self.tmp), "AGENTBOX_RUNTIME_DIR": str(self.run_dir)}
        p = subprocess.run(["bash", "-c", script, "bash", str(ENTRYPOINT), str(self.hmac)],
                           env={**base, **env}, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        logs = [l for l in p.stdout.splitlines() if l.startswith("agentbox: ")]
        out = dict(l.split("=", 1) for l in p.stdout.splitlines() if l.startswith("TETHER_"))
        return logs, out

    def test_satellites_are_rewritten_to_0600_copies(self):
        a, b = self.secret("pc", "a" * 64), self.secret("mac", "b" * 64)
        logs, out = self.federate(TETHER_SATELLITES=f" andrew-gamingpc={a}, Mac={b} ")
        pc, mac = self.run_dir / "satellite-andrew-gamingpc.secret", self.run_dir / "satellite-mac.secret"
        self.assertEqual(out["TETHER_SATELLITES"], f"andrew-gamingpc={pc},mac={mac}")
        for copy, src in ((pc, a), (mac, b)):
            self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)
            self.assertEqual(copy.read_text(), src.read_text())
        self.assertEqual(logs, ["agentbox: tetherd federation hub: satellites andrew-gamingpc,mac"])

    def test_a_missing_or_unusable_satellite_is_dropped_and_logged(self):
        good = self.secret("pc", "a" * 64)
        short, hmac_twin, twin = self.secret("short", "c" * 31), self.secret("hm", "h" * 64), self.secret("twin", "a" * 64)
        empty = self.secret("empty", "")
        sats = ",".join([f"andrew-gamingpc={good}", f"gone={self.tmp}/mnt/nope", f"empty={empty}",
                         f"short={short}", f"hm={hmac_twin}", f"twin={twin}", f"andrew-gamingpc={good}",
                         f"Bad_Name={good}", "garbage"])
        logs, out = self.federate(TETHER_SATELLITES=sats)
        self.assertEqual(out["TETHER_SATELLITES"], f"andrew-gamingpc={self.run_dir}/satellite-andrew-gamingpc.secret")
        text = "\n".join(logs)
        for name, why in (("gone", "no secret of at least 32 bytes"), ("empty", "no secret of at least 32 bytes"),
                          ("short", "no secret of at least 32 bytes"), ("hm", "its secret is the HMAC key"),
                          ("twin", "its secret is another satellite's"), ("andrew-gamingpc", "named twice"),
                          ('"bad_name"', "not a DNS label"), ('entry "garbage"', "not name=secret-file")):
            self.assertRegex(text, rf"satellite {re.escape(name)} dropped: {re.escape(why)}")
        self.assertEqual(sorted(p.name for p in self.run_dir.iterdir()),
                         ["satellite-andrew-gamingpc.secret", "tether-hmac.key"])
        for secret in ("a" * 32, "h" * 32, "c" * 31):
            self.assertNotIn(secret, text)

    def test_no_usable_satellite_turns_the_hub_off(self):
        logs, out = self.federate(TETHER_SATELLITES=f"andrew-gamingpc={self.tmp}/mnt/nope")
        self.assertNotIn("TETHER_SATELLITES", out)
        self.assertEqual(logs[-1], "agentbox: tetherd federation hub off: no usable satellite")

    def test_hub_wins_over_satellite_settings(self):
        a = self.secret("pc", "a" * 64)
        logs, out = self.federate(TETHER_SATELLITES=f"andrew-gamingpc={a}", TETHER_HUB_URL="https://hub.example",
                                  TETHER_HUB_SECRET_FILE=str(a), TETHER_SATELLITE_NAME="x")
        self.assertEqual(set(out), {"TETHER_SATELLITES"})
        self.assertIn("ignoring TETHER_HUB_URL", logs[0])

    def test_satellite_secret_is_a_0600_copy(self):
        s = self.secret("hub", "d" * 64)
        logs, out = self.federate(TETHER_HUB_URL="https://hub.example", TETHER_HUB_SECRET_FILE=str(s),
                                  TETHER_SATELLITE_NAME="agentbox")
        copy = self.run_dir / "hub.secret"
        self.assertEqual(out, {"TETHER_HUB_URL": "https://hub.example", "TETHER_HUB_SECRET_FILE": str(copy),
                               "TETHER_SATELLITE_NAME": "agentbox"})
        self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)
        self.assertEqual(logs, ["agentbox: tetherd federation satellite of https://hub.example as agentbox"])

    def test_satellite_without_a_usable_secret_is_off(self):
        for env in ({"TETHER_HUB_URL": "https://hub.example", "TETHER_HUB_SECRET_FILE": f"{self.tmp}/mnt/nope"},
                    {"TETHER_HUB_URL": "https://hub.example", "TETHER_HUB_SECRET_FILE": str(self.hmac)},
                    {"TETHER_HUB_SECRET_FILE": str(self.secret("hub", "d" * 64)), "TETHER_SATELLITE_NAME": "x",
                     "TETHER_HUB_HANDOFF_TIMEOUT": "5s"}):
            with self.subTest(env=env):
                logs, out = self.federate(**env)
                self.assertEqual(out, {})
                self.assertIn("tetherd federation satellite off", logs[-1])

    def test_hub_sessions_goes_with_the_satellite(self):
        # tetherd exits on --hub-sessions without --hub-url, so a satellite with no hub secret would not start.
        logs, out = self.federate(TETHER_HUB_URL="https://hub.example", TETHER_HUB_SECRET_FILE=f"{self.tmp}/mnt/nope",
                                  TETHER_HUB_SESSIONS="true")
        self.assertEqual(out, {})
        self.assertIn("tetherd federation satellite off", logs[-1])
        logs, out = self.federate(TETHER_HUB_URL="https://hub.example", TETHER_HUB_SESSIONS="true",
                                  TETHER_HUB_SECRET_FILE=str(self.secret("hub", "d" * 64)))
        self.assertEqual(out["TETHER_HUB_SESSIONS"], "true")

    def test_no_federation_settings_log_nothing(self):
        self.assertEqual(self.federate(), ([], {}))


class TsfShell(unittest.TestCase):
    """Sources entrypoint.sh and runs tsf_secrets (tether docs/tsf.md): 0600 copies, fail closed."""

    def setUp(self):
        if 'if [[ ${BASH_SOURCE[0]} == "$0" ]]; then main "$@"; fi' not in ENTRYPOINT.read_text():
            self.fail("entrypoint.sh runs main when sourced; not sourcing it")
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.run_dir = self.tmp / "run"
        self.run_dir.mkdir(mode=0o700)
        (self.tmp / "mnt").mkdir()
        self.ingress = self.tmp / "mnt" / "ingress"
        self.ingress.write_text("i" * 64 + "\n")
        self.ingress.chmod(0o440)
        self.key = self.tmp / "mnt" / "litellm"
        self.key.write_text("sk-" + "k" * 40 + "\n")
        self.key.chmod(0o440)
        self.url = "https://litellm.example"

    def run_tsf(self, **env):
        script = 'source "$1" && tsf_secrets && env | grep "^TETHER_" || true'
        base = {"PATH": os.environ["PATH"], "HOME": str(self.tmp), "AGENTBOX_RUNTIME_DIR": str(self.run_dir)}
        p = subprocess.run(["bash", "-c", script, "bash", str(ENTRYPOINT)],
                           env={**base, **env}, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        self.assertNotIn("i" * 32, p.stdout)
        self.assertNotIn("k" * 32, p.stdout)
        logs = [l for l in p.stdout.splitlines() if l.startswith("agentbox: ")]
        out = dict(l.split("=", 1) for l in p.stdout.splitlines() if l.startswith("TETHER_"))
        return logs, {k: v for k, v in out.items() if k not in ("TETHER_PROXY_CLIENT_CA", "TETHER_APPROVAL_TIMEOUT",
                                                                "TETHER_LOKI_URL")}

    def test_start_tetherd_runs_it_before_tetherd(self):
        start = ENTRYPOINT.read_text().split("start_tetherd() {", 1)[1].split("\n}\n", 1)[0]
        self.assertLess(start.index("tsf_secrets"), start.index("tetherd serve"))

    def test_both_secrets_become_0600_copies(self):
        logs, out = self.run_tsf(TETHER_TSF="1", TETHER_INGRESS_SECRET_FILE=str(self.ingress),
                                 TETHER_TSF_CLASSIFIER_URL=self.url, TETHER_TSF_CLASSIFIER_KEY_FILE=str(self.key),
                                 TETHER_TSF_REPOS="o/n=/r")
        ing, key = self.run_dir / "tsf-ingress.secret", self.run_dir / "tsf-classifier.key"
        self.assertEqual(out, {"TETHER_TSF": "1", "TETHER_INGRESS_SECRET_FILE": str(ing), "TETHER_TSF_CLASSIFIER_URL": self.url,
                               "TETHER_TSF_CLASSIFIER_KEY_FILE": str(key), "TETHER_TSF_REPOS": "o/n=/r"})
        for copy, src in ((ing, self.ingress), (key, self.key)):
            self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)
            self.assertEqual(copy.read_text(), src.read_text())
        self.assertEqual(logs, ["agentbox: tetherd tsf on (classifier on)"])

    def test_no_webhook_secret_turns_tsf_off(self):
        for path in (f"{self.tmp}/mnt/nope", None):
            with self.subTest(path=path):
                env = {"TETHER_TSF": "true", "TETHER_TSF_CLASSIFIER_URL": self.url}
                if path:
                    env["TETHER_INGRESS_SECRET_FILE"] = path
                logs, out = self.run_tsf(**env)
                self.assertNotIn("TETHER_TSF", out)
                self.assertNotIn("TETHER_INGRESS_SECRET_FILE", out)
                self.assertEqual(len(logs), 1)
                self.assertIn("tetherd tsf off: no webhook secret", logs[0])
                self.assertEqual(list(self.run_dir.iterdir()), [])

    def test_no_webhook_secret_takes_the_bench_with_it(self):
        # tetherd exits on --tsf-bench-repo without --tsf ("needs --tsf"), so a box whose webhook
        # secret is missing would not come up at all. The other TETHER_TSF_* do nothing alone.
        logs, out = self.run_tsf(TETHER_TSF="true", TETHER_INGRESS_SECRET_FILE=f"{self.tmp}/mnt/nope",
                                 TETHER_TSF_BENCH_REPO="/r/tsf-bench", TETHER_TSF_REPOS="o/n=/r", TETHER_TSF_MAX_RUNS="1")
        self.assertEqual(out, {"TETHER_TSF_REPOS": "o/n=/r", "TETHER_TSF_MAX_RUNS": "1"})
        self.assertEqual(len(logs), 1)

    def test_no_classifier_key_turns_the_classifier_off(self):
        logs, out = self.run_tsf(TETHER_TSF="1", TETHER_INGRESS_SECRET_FILE=str(self.ingress),
                                 TETHER_TSF_CLASSIFIER_URL=self.url, TETHER_TSF_CLASSIFIER_KEY_FILE=f"{self.tmp}/mnt/nope")
        self.assertEqual(set(out), {"TETHER_TSF", "TETHER_INGRESS_SECRET_FILE"})
        self.assertIn("tetherd tsf classifier off", logs[0])
        self.assertEqual(logs[-1], "agentbox: tetherd tsf on (classifier off)")

    def test_forge_token_becomes_a_0600_copy(self):
        tok = self.tmp / "mnt" / "forge"
        tok.write_text("t" * 40 + "\n")
        tok.chmod(0o440)
        logs, out = self.run_tsf(TETHER_TSF="1", TETHER_INGRESS_SECRET_FILE=str(self.ingress),
                                 TETHER_TSF_ALLOW_PR="1", TETHER_TSF_FORGE_TOKEN_FILE=str(tok))
        copy = self.run_dir / "tsf-forge.token"
        self.assertEqual(out["TETHER_TSF_FORGE_TOKEN_FILE"], str(copy))
        self.assertEqual(out["TETHER_TSF_ALLOW_PR"], "1")
        self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)
        self.assertEqual(copy.read_text(), tok.read_text())

    def test_no_forge_token_turns_pull_requests_off_only(self):
        logs, out = self.run_tsf(TETHER_TSF="1", TETHER_INGRESS_SECRET_FILE=str(self.ingress),
                                 TETHER_TSF_ALLOW_PR="1", TETHER_TSF_FORGE_URL="https://git.example",
                                 TETHER_TSF_FORGE_TOKEN_FILE=f"{self.tmp}/mnt/nope")
        self.assertEqual(set(out), {"TETHER_TSF", "TETHER_INGRESS_SECRET_FILE", "TETHER_TSF_FORGE_URL"})
        self.assertIn("tetherd tsf pull requests off", logs[-1])

    # -- runs from the hub (TETHER_TSF_FROM_HUB) ---------------------------------------------
    HUB = {"TETHER_HUB_URL": "https://hub.example", "TETHER_HUB_SECRET_FILE": "/run/hub.secret", "TETHER_HUB_SESSIONS": "true"}

    def from_hub(self, **env):
        return self.run_tsf(**{"TETHER_TSF": "true", "TETHER_TSF_FROM_HUB": "true", **self.HUB, **env})

    def checkout(self, origin):
        repo = self.tmp / "git" / "n"
        shutil.rmtree(repo, ignore_errors=True)
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        if origin:
            subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", origin], check=True)
        return f"o/n={repo}"

    def test_from_hub_needs_no_webhook_secret_and_no_classifier_key(self):
        for name, env in (("none", {}),
                          ("missing", {"TETHER_INGRESS_SECRET_FILE": f"{self.tmp}/mnt/nope", "TETHER_TSF_CLASSIFIER_URL": self.url,
                                       "TETHER_TSF_CLASSIFIER_KEY_FILE": f"{self.tmp}/mnt/nope"}),
                          ("there", {"TETHER_INGRESS_SECRET_FILE": str(self.ingress), "TETHER_TSF_CLASSIFIER_URL": self.url,
                                     "TETHER_TSF_CLASSIFIER_KEY_FILE": str(self.key)})):
            with self.subTest(name):
                logs, out = self.from_hub(TETHER_TSF_BENCH_REPO="/r/bench", TETHER_TSF_MAX_RUNS="1", **env)
                self.assertEqual(out, {**self.HUB, "TETHER_TSF": "true", "TETHER_TSF_FROM_HUB": "true",
                                       "TETHER_TSF_BENCH_REPO": "/r/bench", "TETHER_TSF_MAX_RUNS": "1"})
                self.assertEqual(logs, ["agentbox: tetherd tsf on (runs from the hub)"])
                self.assertEqual(list(self.run_dir.iterdir()), [])  # no copy of a secret nobody reads

    def test_from_hub_without_a_hub_turns_the_factory_off(self):
        # tetherd exits on --tsf-from-hub without --tsf, --hub-url or --hub-sessions, and on --tsf-bench-repo
        # without --tsf. federation_secrets has unset TETHER_HUB_URL when there is no usable hub secret.
        for name, gone in (("no hub", {"TETHER_HUB_URL": "", "TETHER_HUB_SECRET_FILE": ""}),
                           ("no sessions", {"TETHER_HUB_SESSIONS": "false"})):
            with self.subTest(name):
                logs, out = self.from_hub(TETHER_TSF_BENCH_REPO="/r/bench", TETHER_TSF_MAX_RUNS="1", **gone)
                self.assertEqual({k: v for k, v in out.items() if k.startswith(("TETHER_TSF", "TETHER_INGRESS"))},
                                 {"TETHER_TSF_MAX_RUNS": "1"})
                self.assertEqual(len(logs), 1)
                self.assertIn("tetherd tsf off: runs come from the hub", logs[0])

    def test_no_hub_secret_takes_the_factory_down_with_the_satellite(self):
        # The two functions in start_tetherd's order, as a box without its 1Password item runs them.
        start = ENTRYPOINT.read_text().split("start_tetherd() {", 1)[1].split("\n}\n", 1)[0]
        self.assertLess(start.index("\n  federation_secrets\n"), start.index("\n  tsf_secrets\n"))
        script = 'source "$1" && federation_secrets && tsf_secrets && env | grep "^TETHER_" || true'
        p = subprocess.run(["bash", "-c", script, "bash", str(ENTRYPOINT)], capture_output=True, text=True, timeout=30,
                           env={"PATH": os.environ["PATH"], "HOME": str(self.tmp), "AGENTBOX_RUNTIME_DIR": str(self.run_dir),
                                "TETHER_HMAC_SECRET_FILE": str(self.key), **self.HUB, "TETHER_TSF": "true",
                                "TETHER_HUB_SECRET_FILE": f"{self.tmp}/mnt/nope", "TETHER_TSF_FROM_HUB": "true"})
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assertIn("satellite off", p.stdout)
        self.assertIn("tetherd tsf off: runs come from the hub", p.stdout)
        for name in ("TETHER_TSF=", "TETHER_TSF_FROM_HUB=", "TETHER_HUB_URL="):
            self.assertNotIn("\n" + name, p.stdout)

    def test_from_hub_goes_when_the_factory_is_off(self):
        # Setting TETHER_TSF to false is how a box is taken out; from-hub alone would stop tetherd.
        for v in ("false", ""):
            logs, out = self.from_hub(TETHER_TSF=v)
            self.assertNotIn("TETHER_TSF_FROM_HUB", out)
            self.assertEqual(logs, [])

    def test_the_bench_goes_when_the_factory_is_off(self):
        # tetherd exits on --tsf-bench-repo without --tsf ("needs --tsf"). Said, so nobody looks for the bench.
        for v in (None, "false", "0", "", "off"):
            for from_hub in ({}, {"TETHER_TSF_FROM_HUB": "true"}):
                with self.subTest(v=v, from_hub=bool(from_hub)):
                    env = {} if v is None else {"TETHER_TSF": v}
                    logs, out = self.run_tsf(TETHER_TSF_BENCH_REPO="/r/bench", **self.HUB, **from_hub, **env)
                    self.assertEqual(out, self.HUB)  # nor TETHER_TSF itself: tetherd exits on a word like "off"
                    self.assertEqual(logs, ["agentbox: tetherd tsf bench off: the factory is off (TETHER_TSF)"])

    def test_tetherd_starts_with_the_factory_off_and_a_bench_path(self):
        # start_tetherd as a whole, against a tetherd with the real one's rules (tether internal/config/validate.go
        # and handout.go): both settings need --tsf, and a switch must be a Go bool.
        fake, started = self.tmp / "bin", self.tmp / "started"
        fake.mkdir()
        (fake / "tetherd").write_text("""#!/usr/bin/env bash
[[ $1 == serve ]] || exit 0
case ${TETHER_TSF:-false} in 1|true) on=1 ;; 0|false) on= ;; *) echo "bad bool" >&2; exit 2 ;; esac
[[ -n $on || -z ${TETHER_TSF_BENCH_REPO:-} ]] || { echo "bench needs --tsf" >&2; exit 2; }
[[ -n $on || ${TETHER_TSF_FROM_HUB:-false} != true ]] || { echo "from-hub needs --tsf" >&2; exit 2; }
env | grep "^TETHER_TSF" >"$STARTED"; echo ok >>"$STARTED"
""")
        (fake / "tetherd").chmod(0o755)
        script = 'source "$1" && start_tetherd && wait "$tetherd_pid"'
        for v in ("false", "off", ""):
            with self.subTest(v):
                started.unlink(missing_ok=True)
                p = subprocess.run(["bash", "-c", script, "bash", str(ENTRYPOINT)], capture_output=True, text=True, timeout=30,
                                   env={"PATH": f"{fake}:/usr/bin:/bin", "HOME": str(self.tmp), "STARTED": str(started),
                                        "AGENTBOX_RUNTIME_DIR": str(self.run_dir), "AGENTBOX_HMAC_KEY_FILE": str(self.key),
                                        "AGENTBOX_VAPID_KEY_FILE": f"{self.tmp}/none", "TETHER_TSF": v,
                                        "TETHER_TSF_BENCH_REPO": "/r/bench", "TETHER_TSF_FROM_HUB": "true"})
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(started.read_text(), "ok\n")
                self.assertIn("tetherd tsf bench off: the factory is off", p.stdout)

    def test_from_hub_false_is_as_without_it(self):
        logs, out = self.from_hub(TETHER_TSF_FROM_HUB="false")
        self.assertIn("tetherd tsf off: no webhook secret", logs[0])

    def test_from_hub_keeps_the_forge_token_rule(self):
        tok = self.tmp / "mnt" / "forge"
        tok.write_text("t" * 40 + "\n")
        tok.chmod(0o440)
        logs, out = self.from_hub(TETHER_TSF_ALLOW_PR="1", TETHER_TSF_FORGE_TOKEN_FILE=str(tok))
        self.assertEqual(out["TETHER_TSF_FORGE_TOKEN_FILE"], str(self.run_dir / "tsf-forge.token"))
        self.assertEqual(stat.S_IMODE((self.run_dir / "tsf-forge.token").stat().st_mode), 0o600)
        logs, out = self.from_hub(TETHER_TSF_ALLOW_PR="1", TETHER_TSF_FORGE_TOKEN_FILE=f"{self.tmp}/mnt/nope")
        self.assertEqual(out["TETHER_TSF"], "true")
        self.assertNotIn("TETHER_TSF_ALLOW_PR", out)
        self.assertIn("tetherd tsf pull requests off", logs[-1])

    def test_from_hub_says_when_a_checkout_is_missing_or_on_the_ssh_host(self):
        for origin, word in (("https://git.apj.dev/o/n.git", None), ("ssh://git@git.apj.dev/o/n.git", None),
                             ("ssh://git@git-ssh.apj.dev/o/n.git", "git-ssh.apj.dev"),
                             ("git@git-ssh.apj.dev:o/n.git", "git-ssh.apj.dev")):
            with self.subTest(origin):
                logs, _ = self.from_hub(TETHER_TSF_REPOS=self.checkout(origin))
                self.assertEqual(len(logs), 2 if word else 1, logs)
                if word:
                    self.assertIn(word, logs[1])
                    self.assertIn("o/n", logs[1])
        logs, out = self.from_hub(TETHER_TSF_REPOS=f"o/n={self.tmp}/git/nope")
        self.assertEqual(len(logs), 2)
        self.assertIn(f"no checkout at {self.tmp}/git/nope", logs[1])
        self.assertEqual(out["TETHER_TSF"], "true")  # said, not turned off: the clone can be made while it runs

    def test_the_settings_reach_tetherd_as_variables_only(self):
        # A tetherd older than tether #801 ignores a variable it does not know and exits on a flag.
        self.assertIn("\n  tetherd serve </dev/null &\n", ENTRYPOINT.read_text())

    def test_tsf_off_touches_nothing(self):
        for v in (None, "0", "false"):
            with self.subTest(v=v):
                env = {"TETHER_INGRESS_SECRET_FILE": str(self.ingress)}
                if v is not None:
                    env["TETHER_TSF"] = v
                logs, out = self.run_tsf(**env)
                self.assertEqual(logs, [])
                self.assertEqual(out["TETHER_INGRESS_SECRET_FILE"], str(self.ingress))
                self.assertEqual(list(self.run_dir.iterdir()), [])


class AutoMergeShell(unittest.TestCase):
    """Sources entrypoint.sh and runs auto_merge_token (tether docs/auto-merge.md): a 0600 copy of the
    token, or neither setting. tetherd refuses to start on half of them or on the 0440 mount."""

    TOKEN = "0123456789abcdefMERGETOKEN0123456789abcd"
    URL = "https://git.example"
    URL_NAME, FILE_NAME = "TETHER_AUTO_MERGE_FORGE_URL", "TETHER_AUTO_MERGE_FORGE_TOKEN_FILE"

    def setUp(self):
        if 'if [[ ${BASH_SOURCE[0]} == "$0" ]]; then main "$@"; fi' not in ENTRYPOINT.read_text():
            self.fail("entrypoint.sh runs main when sourced; not sourcing it")
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.run_dir = self.tmp / "run"
        self.run_dir.mkdir(mode=0o700)
        (self.tmp / "mnt").mkdir()
        self.token = self.tmp / "mnt" / "token"
        self.copy = self.run_dir / "auto-merge.token"
        self.settings = self.tmp / ".claude" / "settings.json"

    def mount(self, text):
        self.token.unlink(missing_ok=True)
        self.token.write_text(text)
        self.token.chmod(0o440)

    def shell(self, script, **env):
        base = {"PATH": os.environ["PATH"], "HOME": str(self.tmp), "AGENTBOX_RUNTIME_DIR": str(self.run_dir)}
        p = subprocess.run(["bash", "-c", 'source "$1" && ' + script, "bash", str(ENTRYPOINT)],
                           env={**base, **env}, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        self.assertNotIn("MERGETOKEN", p.stdout)
        logs = [l for l in p.stdout.splitlines() if l.startswith("agentbox: ")]
        out = dict(l.split("=", 1) for l in p.stdout.splitlines() if l.startswith("TETHER_AUTO_MERGE"))
        return logs, out

    def run_token(self, **env):
        return self.shell('auto_merge_token && { env | grep "^TETHER_AUTO_MERGE" || true; }', **env)

    def assertOff(self, logs, out):
        self.assertEqual(out, {})
        self.assertEqual(len(logs), 1, logs)
        self.assertIn("tetherd self-merging off: ", logs[0])
        self.assertFalse(self.copy.exists())

    def test_the_token_becomes_a_0600_copy_and_the_mount_is_left_alone(self):
        self.mount(self.TOKEN + "\n")
        logs, out = self.run_token(**{self.URL_NAME: self.URL, self.FILE_NAME: str(self.token)})
        self.assertEqual(out, {self.URL_NAME: self.URL, self.FILE_NAME: str(self.copy)})
        self.assertEqual(stat.S_IMODE(self.copy.stat().st_mode), 0o600)
        self.assertEqual(self.copy.read_text(), self.TOKEN + "\n")
        self.assertEqual(stat.S_IMODE(self.token.stat().st_mode), 0o440)
        self.assertEqual(self.token.read_text(), self.TOKEN + "\n")
        self.assertEqual(len(logs), 1)
        self.assertIn(f"tetherd self-merging: merge_pull_request is offered for {self.URL}", logs[0])

    def test_a_missing_empty_or_blank_token_unsets_both(self):
        for content in (None, "", " \n\t\n"):
            with self.subTest(content=content):
                if content is not None:
                    self.mount(content)
                logs, out = self.run_token(**{self.URL_NAME: self.URL, self.FILE_NAME: str(self.token)})
                self.assertOff(logs, out)
                self.assertIn(str(self.token), logs[0])

    def test_only_one_of_the_two_settings_unsets_both(self):
        self.mount(self.TOKEN)
        for env in ({self.URL_NAME: self.URL}, {self.FILE_NAME: str(self.token)},
                    {self.URL_NAME: self.URL, self.FILE_NAME: ""}, {self.URL_NAME: "", self.FILE_NAME: str(self.token)}):
            with self.subTest(env=env):
                self.assertOff(*self.run_token(**env))

    def test_neither_setting_does_nothing_and_logs_nothing(self):
        self.mount(self.TOKEN)
        self.assertEqual(self.run_token(), ([], {}))
        self.assertEqual(list(self.run_dir.iterdir()), [])
        self.assertEqual(self.shell("allow_merge_tools"), ([], {}))
        self.assertFalse(self.settings.exists())

    def test_start_tetherd_runs_it_before_tetherd(self):
        start = ENTRYPOINT.read_text().split("start_tetherd() {", 1)[1].split("\n}\n", 1)[0]
        self.assertLess(start.index("\n  auto_merge_token\n"), start.index("\n  allow_merge_tools || true\n"))
        self.assertLess(start.index("\n  allow_merge_tools || true\n"), start.index("tetherd serve"))

    def test_tetherd_starts_either_way(self):
        # The whole of start_tetherd, with a tetherd that says what it was given.
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "tetherd"
        fake.write_text('#!/bin/sh\necho "serve=$1 url=$TETHER_AUTO_MERGE_FORGE_URL file=$TETHER_AUTO_MERGE_FORGE_TOKEN_FILE"\n')
        fake.chmod(0o755)
        hmac = self.tmp / "mnt" / "hmac"
        hmac.write_text("h" * 64)
        env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "AGENTBOX_HMAC_KEY_FILE": str(hmac), "AGENTBOX_TETHER_MCP": "0",
               self.URL_NAME: self.URL, self.FILE_NAME: str(self.token)}
        script = '{ start_tetherd; wait "$tetherd_pid"; }'
        for content, want in ((None, "serve=serve url= file="), (self.TOKEN, f"serve=serve url={self.URL} file={self.copy}")):
            with self.subTest(content=content is not None):
                if content:
                    self.mount(content)
                self.shell(script + f' | tee "{self.tmp}/out"', **env)
                self.assertIn(want, (self.tmp / "out").read_text().splitlines())

    # -- Claude's own question ---------------------------------------------------------------
    TOOLS = ["mcp__tether__merge_pull_request", "mcp__tether__list_auto_merges"]

    def allow(self, settings):
        self.settings.parent.mkdir(exist_ok=True)
        if settings is not None:
            self.settings.write_text(settings if isinstance(settings, str) else json.dumps(settings))
        return self.shell("allow_merge_tools", **{self.URL_NAME: self.URL})[0]

    def test_the_two_tools_are_allowed_and_everything_else_is_kept(self):
        before = {"model": "opus", "hooks": {"Stop": []},
                  "permissions": {"allow": ["mcp__forgejo__get_issue", "mcp__tether__get_status"], "deny": ["Bash(x)"], "ask": ["Read(y)"]}}
        self.allow(before)
        got = json.loads(self.settings.read_text())
        self.assertEqual(got["permissions"].pop("allow"), before["permissions"].pop("allow") + self.TOOLS)
        self.assertEqual(got, before)
        text = self.settings.read_text()
        self.allow(None)
        self.assertEqual(self.settings.read_text(), text)  # a second start changes nothing

    def test_no_settings_file_yet(self):
        self.allow(None)
        self.assertEqual(json.loads(self.settings.read_text()), {"permissions": {"allow": self.TOOLS}})

    def test_settings_that_cannot_be_used_are_left_alone(self):
        for text in ("{not json", "[]", '{"permissions": []}', '{"permissions": {"allow": "x"}}'):
            with self.subTest(text=text):
                logs = self.allow(text)
                self.assertEqual(self.settings.read_text(), text)
                self.assertIn("WARNING", logs[0])


class ArenaShell(unittest.TestCase):
    """Sources entrypoint.sh and runs arena_setup (tether docs/arena.md) against a fake claude."""

    def setUp(self):
        if 'if [[ ${BASH_SOURCE[0]} == "$0" ]]; then main "$@"; fi' not in ENTRYPOINT.read_text():
            self.fail("entrypoint.sh runs main when sourced; not sourcing it")
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.calls = self.tmp / "claude.calls"
        claude = self.bin / "claude"
        claude.write_text(f'#!/bin/sh\necho "$*" >>{self.calls}\n')
        claude.chmod(0o755)

    def run_arena(self, **env):
        script = 'source "$1" && arena_setup && env | grep "^TETHER_ARENA" || true'
        base = {"PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(self.tmp)}
        p = subprocess.run(["bash", "-c", script, "bash", str(ENTRYPOINT)],
                           env={**base, **env}, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        logs = [l for l in p.stdout.splitlines() if l.startswith("agentbox: ")]
        out = dict(l.split("=", 1) for l in p.stdout.splitlines() if l.startswith("TETHER_ARENA"))
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        return logs, out, calls

    def test_start_tetherd_runs_it_before_tetherd(self):
        start = ENTRYPOINT.read_text().split("start_tetherd() {", 1)[1].split("\n}\n", 1)[0]
        self.assertLess(start.index("arena_setup"), start.index("tetherd serve"))

    def test_start_tetherd_registers_the_mcp_server_arena_or_not(self):
        start = ENTRYPOINT.read_text().split("start_tetherd() {", 1)[1].split("\n}\n", 1)[0]
        self.assertLess(start.index("tether_mcp_setup"), start.index("tetherd serve"))
        # Not inside the arena's own gate: a satellite has no arena and still needs the tools.
        arena = ENTRYPOINT.read_text().split("arena_setup() {", 1)[1].split("\n}\n", 1)[0]
        self.assertNotIn("mcp add", arena)

    def run_mcp(self, **env):
        base = {"PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(self.tmp)}
        p = subprocess.run(["bash", "-c", 'source "$1" && tether_mcp_setup', "bash", str(ENTRYPOINT)],
                           env={**base, **env}, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        logs = [l for l in p.stdout.splitlines() if l.startswith("agentbox: ")]
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        return logs, calls

    def test_registers_tetherd_mcp_without_the_arena(self):
        logs, calls = self.run_mcp()  # TETHER_ARENA unset, as on a satellite
        self.assertEqual(calls, ["mcp remove --scope user tether", "mcp add --scope user tether -- tetherd mcp"])
        self.assertEqual(logs, ["agentbox: tetherd mcp: registered for claude"])

    def test_tether_mcp_can_be_turned_off(self):
        logs, calls = self.run_mcp(AGENTBOX_TETHER_MCP="0")
        self.assertEqual(calls, [])
        self.assertEqual(logs, ["agentbox: tetherd mcp: registration off"])

    def test_tether_mcp_without_claude_is_skipped_not_fatal(self):
        (self.bin / "claude").unlink()
        logs, calls = self.run_mcp(PATH=f"{self.bin}:/usr/bin:/bin")
        self.assertEqual(calls, [])
        self.assertEqual(logs, ["agentbox: tetherd mcp: claude not installed; not registered"])

    def test_creates_the_default_scratch_repo(self):
        logs, out, calls = self.run_arena(TETHER_ARENA="true")
        repo = self.tmp / "git" / "arena-scratch"
        self.assertEqual(out, {"TETHER_ARENA": "true", "TETHER_ARENA_REPO": "git/arena-scratch"})
        self.assertTrue((repo / ".git").is_dir())
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(head, "main")
        self.assertEqual(calls, [])  # the MCP server is tether_mcp_setup's, not the arena's
        self.assertEqual(logs, [f"agentbox: tetherd arena: created {repo}",
                                "agentbox: tetherd arena on (repo git/arena-scratch)"])
        # A second start keeps the repo as it is.
        logs, out, _ = self.run_arena(TETHER_ARENA="true")
        self.assertEqual(logs, ["agentbox: tetherd arena on (repo git/arena-scratch)"])

    def test_an_absolute_repo_is_used_as_given(self):
        repo = self.tmp / "elsewhere"
        logs, out, _ = self.run_arena(TETHER_ARENA="1", TETHER_ARENA_REPO=str(repo))
        self.assertEqual(out["TETHER_ARENA_REPO"], str(repo))
        self.assertTrue((repo / ".git").is_dir())

    def test_a_repo_that_cannot_be_created_turns_the_arena_off(self):
        (self.tmp / "blocked").write_text("a file, not a directory")
        logs, out, calls = self.run_arena(TETHER_ARENA="true", TETHER_ARENA_REPO="blocked/arena",
                                          TETHER_ARENA_MAX_TURNS="20")
        self.assertEqual(out, {"TETHER_ARENA_MAX_TURNS": "20"})
        self.assertEqual(calls, [])
        self.assertIn("tetherd arena off: could not create", logs[-1])

    def test_arena_off_touches_nothing(self):
        for v in (None, "0", "false"):
            with self.subTest(v=v):
                env = {} if v is None else {"TETHER_ARENA": v}
                logs, out, calls = self.run_arena(**env)
                self.assertEqual((logs, calls), ([], []))
                self.assertNotIn("TETHER_ARENA_REPO", out)
                self.assertFalse((self.tmp / "git").exists())


class ForgejoCliShell(unittest.TestCase):
    """Sources entrypoint.sh and runs setup_forgejo_cli against a fake fj."""

    TOKEN = "0123456789abcdefSECRETTOKEN0123456789ab"
    # Like the real fj: add-token reads stdin and refuses a host that already has a key.
    FAKE_FJ = """#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$FJ_LOG"
case "$*" in
  "auth logout git.apj.dev") rm -f "$FJ_KEY" ;;
  "-H git.apj.dev auth add-token")
    [[ -e $FJ_KEY ]] && { echo "key for git.apj.dev already exists" >&2; exit 1; }
    cat >"$FJ_KEY" ;;
  *) exit 2 ;;
esac
"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        fj = self.bin / "fj"
        fj.write_text(self.FAKE_FJ)
        fj.chmod(0o755)
        self.token = self.tmp / "token"
        self.key = self.tmp / "fj-key"
        self.log = self.tmp / "fj.log"

    def run_setup(self, with_fj=True, cmd='source "$1" && setup_forgejo_cli', script=ENTRYPOINT):
        path = (str(self.bin) + ":" if with_fj else "") + "/usr/bin:/bin"
        env = {"PATH": path, "HOME": str(self.tmp),
               "AGENTBOX_FORGEJO_TOKEN_FILE": str(self.token),
               "FJ_LOG": str(self.log), "FJ_KEY": str(self.key)}
        p = subprocess.run(["bash", "-c", cmd, "bash", str(script)],
                           env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        lines = p.stdout.splitlines()
        self.assertTrue(all(l.startswith("agentbox: fj") for l in lines), lines)
        self.assertNotIn("SECRETTOKEN", p.stdout)
        return lines

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_loads_the_token_via_stdin_not_argv(self):
        self.token.write_text(self.TOKEN + "\n")
        lines = self.run_setup()
        self.assertEqual(len(lines), 1)
        self.assertIn("logged in to git.apj.dev", lines[0])
        self.assertEqual(self.key.read_text(), self.TOKEN)
        self.assertNotIn("SECRETTOKEN", " ".join(self.calls()))

    def test_replaces_an_existing_login(self):
        self.key.write_text("stale")
        self.token.write_text(self.TOKEN)
        lines = self.run_setup()
        self.assertIn("logged in", lines[0])
        self.assertEqual(self.key.read_text(), self.TOKEN)
        self.assertEqual(self.calls(), ["auth logout git.apj.dev", "-H git.apj.dev auth add-token"])

    def test_absent_empty_or_blank_token_is_a_logged_no_op(self):
        for content in (None, "", " \n"):
            if content is not None:
                self.token.write_text(content)
            lines = self.run_setup()
            self.assertEqual(len(lines), 1)
            self.assertIn("no token", lines[0])
        self.assertEqual(self.calls(), [])

    def test_no_fj_binary_is_a_logged_no_op(self):
        self.token.write_text(self.TOKEN)
        lines = self.run_setup(with_fj=False)
        self.assertEqual(len(lines), 1)
        self.assertIn("not installed", lines[0])

    def test_fj_failure_warns_and_does_not_stop_the_start(self):
        self.token.write_text(self.TOKEN)
        (self.bin / "fj").write_text("#!/usr/bin/env bash\necho boom >&2; exit 1\n")
        lines = self.run_setup()
        self.assertIn("WARNING", lines[0])

    def test_fj_reauth_reruns_the_same_step(self):
        self.key.write_text("stale")
        self.token.write_text(self.TOKEN)
        lines = self.run_setup(cmd='"$1"', script=ROOT / "fj-reauth.sh")
        self.assertIn("logged in", lines[0])
        self.assertEqual(self.key.read_text(), self.TOKEN)

    def test_runs_at_start_and_ships_fj_reauth(self):
        text = ENTRYPOINT.read_text()
        self.assertIn("  setup_forgejo_cli || true\n", text)
        docker = DOCKERFILE.read_text()
        self.assertRegex(docker, r"COPY --chmod=0755 [^\n]*fj-reauth\.sh /opt/agentbox/")
        self.assertIn("ln -s /opt/agentbox/fj-reauth.sh /usr/local/bin/fj-reauth", docker)

# --- NetBird join to prod-k3s (README §NetBird) -----------------------------------------
NETBIRD_JOIN = ROOT / "netbird-join.sh"


class ForgejoMcpImage(unittest.TestCase):
    def test_pinned_by_version_and_sha256_args(self):
        text = DOCKERFILE.read_text()
        self.assertRegex(text, r"ARG FORGEJO_MCP_VERSION=\d+\.\d+\.\d+\n")
        self.assertRegex(text, r"ARG FORGEJO_MCP_SHA256=[0-9a-f]{64}\n")

    def test_url_uses_the_version_arg_and_the_sha256_is_checked_first(self):
        text = DOCKERFILE.read_text()
        self.assertIn(
            "raohwork/forgejo-mcp/releases/download/v${FORGEJO_MCP_VERSION}/forgejo-mcp.linux.amd64",
            text)
        fetch = text.index('curl -fsSLo /out/bin/forgejo-mcp ')
        check = text.index('echo "${FORGEJO_MCP_SHA256}  /out/bin/forgejo-mcp" | sha256sum -c -')
        self.assertLess(fetch, check)
        # ...and before anything else runs it: the toolchains chmod comes after, the smoke run later still.
        self.assertLess(check, text.index("chmod 0755 /out/bin/*"))

    def test_final_stage_smoke_runs_it(self):
        text = DOCKERFILE.read_text()
        self.assertIn("&& forgejo-mcp --help >/dev/null", text)
        self.assertGreater(text.index("forgejo-mcp --help"), text.rindex("\nFROM "))

    def test_header_comment_lists_it_among_the_pins(self):
        header = DOCKERFILE.read_text().split("\nFROM ")[0]
        self.assertIn("forgejo-mcp", header)

    def test_tools_fixture_parses_and_lists_a_tool(self):
        fixture = json.loads((ROOT / "tests" / "fixtures" / "forgejo-mcp-tools.json").read_text())
        names = [t["name"] for t in fixture["tools"]]
        self.assertTrue(names)
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(fixture["version"], re.search(
            r"ARG FORGEJO_MCP_VERSION=(\S+)", DOCKERFILE.read_text()).group(1))

    def test_wrapper_is_copied_executable_and_linked_into_the_path(self):
        text = DOCKERFILE.read_text()
        self.assertIn("COPY --chmod=0755 forgejo-mcp-agentbox.sh /opt/agentbox/", text)
        self.assertIn(
            "ln -s /opt/agentbox/forgejo-mcp-agentbox.sh /usr/local/bin/forgejo-mcp-agentbox", text)

    def test_capture_script_ships_executable(self):
        script = ROOT / "tests" / "capture_forgejo_mcp_tools.sh"
        self.assertTrue(script.stat().st_mode & stat.S_IXUSR)


class NetbirdImage(unittest.TestCase):
    def test_netbird_is_pinned_and_checked_by_sha256(self):
        text = DOCKERFILE.read_text()
        self.assertRegex(text, r"ARG NETBIRD_VERSION=0\.81\.3\n")
        self.assertRegex(text, r"ARG NETBIRD_SHA256=[0-9a-f]{64}\n")
        self.assertRegex(text, r'echo "\$\{NETBIRD_SHA256\}  netbird\.tgz" \| sha256sum -c -')
        self.assertIn("releases/download/v${NETBIRD_VERSION}/", text)
        self.assertNotIn("latest", text.lower().split("netbird_version")[1].split("\n")[0])

    def test_scripts_ship_in_the_image(self):
        docker = DOCKERFILE.read_text()
        self.assertRegex(docker, r"COPY --chmod=0755 netbird-join\.sh socks5-connect\.py /opt/agentbox/")
        self.assertIn("netbird version", docker)

    def test_started_after_herdr_never_fatal_and_key_leaves_the_environment_first(self):
        text = ENTRYPOINT.read_text()
        self.assertIn("  setup_netbird || true\n", text)
        self.assertLess(text.index("  nb_key=${NB_SETUP_KEY:-}\n  unset NB_SETUP_KEY\n"),
                        text.index("\n  start_herdr || exit 1"))
        self.assertIn("kill -TERM \"$netbird_pid\"", text)

    def test_the_script_never_puts_the_key_on_argv_or_in_the_log(self):
        code = re.sub(r"(?m)^\s*#.*$", "", NETBIRD_JOIN.read_text())
        self.assertNotRegex(code, r"--setup-key[ =]")
        self.assertIn("--setup-key-file", code)
        for msg in re.findall(r'log "[^"]*"', code):
            self.assertNotRegex(msg, r"\$\{?key\b")
        self.assertIn("unset NB_SETUP_KEY", code)


class NetbirdShell(unittest.TestCase):
    """Runs netbird-join.sh against a fake netbird."""

    KEY = "FAKE-SETUP-KEY-0123456789abcdef"
    FAKE = """#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$NB_LOG"
env | grep -c '^NB_SETUP_KEY=' >>"$NB_LOG" || true
all="$*"
case " $all " in
  *" service run "*)
    sock=${all#*--daemon-addr unix://}; sock=${sock%% *}
    python3 -c 'import socket,sys,time; s=socket.socket(socket.AF_UNIX); s.bind(sys.argv[1]); time.sleep(2)' "$sock" ;;
  *" up "*)
    f=${all#*--setup-key-file }; f=${f%% *}
    cat "$f" >"$NB_SEEN_KEY"
    ls -l "$f" | cut -c1-10 >"$NB_SEEN_MODE"
    [[ ${NB_FAIL:-} == 1 ]] && { echo "login failed" >&2; exit 1; }
    exit 0 ;;
esac
"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        nb = self.bin / "netbird"
        nb.write_text(self.FAKE)
        nb.chmod(0o755)
        self.log = self.tmp / "log"

    def run_join(self, args=(), fail=False, **env):
        e = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.tmp / "home"),
             "AGENTBOX_RUNTIME_DIR": str(self.tmp / "rt"), "NB_LOG": str(self.log),
             "NB_SEEN_KEY": str(self.tmp / "seen"), "NB_SEEN_MODE": str(self.tmp / "mode"),
             "NB_SETUP_KEY_FILE": str(self.tmp / "nokey"), "NB_UP_TIMEOUT": "10"}
        if fail:
            e["NB_FAIL"] = "1"
        e.update(env)
        p = subprocess.run(["bash", str(NETBIRD_JOIN), *args], env=e, capture_output=True,
                           text=True, timeout=60)
        self.assertNotIn(self.KEY, p.stdout + p.stderr)
        self.assertTrue(all(l.startswith("agentbox: netbird") for l in p.stdout.splitlines()), p.stdout)
        return p

    def test_without_a_key_it_is_off_and_starts_nothing(self):
        p = self.run_join()
        self.assertEqual(p.returncode, 0)
        self.assertIn("off: no setup key", p.stdout)
        self.assertFalse(self.log.exists())

    def test_an_unknown_mode_is_off(self):
        p = self.run_join(["bogus"], NB_SETUP_KEY=self.KEY)
        self.assertEqual(p.returncode, 0)
        self.assertFalse(self.log.exists())

    def test_kernel_mode_without_root_does_not_join(self):
        if os.geteuid() == 0:
            self.skipTest("running as root")
        p = self.run_join(["kernel"], NB_SETUP_KEY=self.KEY)
        self.assertEqual(p.returncode, 1)
        self.assertIn("kernel mode needs root", p.stdout)
        self.assertFalse(self.log.exists())

    def test_a_key_in_the_environment_joins_in_netstack_mode_via_a_0600_file(self):
        p = self.run_join(NB_SETUP_KEY=self.KEY)
        self.assertEqual(p.returncode, 1)  # the fake daemon exits after 2 s, which the script reports
        log = self.log.read_text()
        self.assertIn("up --management-url https://netbird.apj.dev --hostname agentbox", log)
        self.assertIn("--block-inbound --disable-dns --disable-firewall --disable-server-routes", log)
        self.assertNotIn(self.KEY, log)  # not on argv
        self.assertEqual((self.tmp / "seen").read_text(), self.KEY)
        self.assertEqual((self.tmp / "mode").read_text().strip(), "-rw-------")
        self.assertIn("joined https://netbird.apj.dev as agentbox (netstack", p.stdout)
        self.assertFalse((self.tmp / "rt" / "netbird-setup-key").exists())

    def test_a_mounted_key_file_works_and_the_daemon_never_sees_the_key_in_its_env(self):
        key = self.tmp / "key"
        key.write_text(self.KEY + "\n")
        p = self.run_join(NB_SETUP_KEY_FILE=str(key))
        self.assertIn("joined", p.stdout)
        self.assertEqual((self.tmp / "seen").read_text(), self.KEY)
        # every fake invocation logs how many NB_SETUP_KEY variables it inherited
        self.assertEqual({l for l in self.log.read_text().splitlines() if l.isdigit()}, {"0"})

    def test_a_failed_join_is_logged_without_the_key_and_leaves_no_file(self):
        p = self.run_join(fail=True, NB_SETUP_KEY=self.KEY)
        self.assertEqual(p.returncode, 1)
        self.assertIn("WARNING join failed: login failed", p.stdout)
        self.assertFalse((self.tmp / "rt" / "netbird-setup-key").exists())


class NetbirdEntrypoint(unittest.TestCase):
    def run_setup(self, **env):
        e = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"}
        e.update(env)
        script = 'source "$1"; nb_key=${NB_SETUP_KEY:-}; unset NB_SETUP_KEY; setup_netbird; wait; echo "env:[${NB_SETUP_KEY:-}]"'
        p = subprocess.run(["bash", "-c", script, "bash", str(ENTRYPOINT)], env=e,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_off_switch_and_no_key_start_nothing_and_never_fail(self):
        self.assertIn("netbird: off", self.run_setup(AGENTBOX_NETBIRD="off", NB_SETUP_KEY="x" * 40))
        out = self.run_setup(AGENTBOX_LIB=str(ROOT), NB_SETUP_KEY_FILE="/nonexistent")
        self.assertIn("agentbox: netbird off: no setup key", out)
        self.assertIn("env:[]", out)

    def test_the_key_is_not_in_the_entrypoints_environment(self):
        out = self.run_setup(AGENTBOX_LIB=str(ROOT), NB_SETUP_KEY="k" * 40, NB_MODE="bogus")
        self.assertIn("env:[]", out)
        self.assertNotIn("k" * 40, out)


# --- sshd for the PC's herdr (homelab-gitops docs/agentbox.md §herdr machine) -----------
# tests/test_sshd_config.py pins sshd_config itself; these pin how the image and the
# entrypoint use it. homelab-gitops tests the workload, RBAC and port-forward side.
class GitSshShell(unittest.TestCase):
    """Sources entrypoint.sh and runs setup_git_ssh with a throwaway HOME."""

    PRIVATE = "-----BEGIN OPENSSH PRIVATE KEY-----\nSECRETBODYSECRETBODY\n-----END OPENSSH PRIVATE KEY-----"
    HOST = "git-ssh.apj.dev ssh-ed25519 AAAAFAKEHOSTKEY"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.key = self.tmp / "key"
        self.kh = self.tmp / "known_hosts"

    def setup_ssh(self):
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home),
               "AGENTBOX_GIT_SSH_KEY_FILE": str(self.key),
               "AGENTBOX_GIT_SSH_KNOWN_HOSTS_FILE": str(self.kh)}
        p = subprocess.run(["bash", "-c", 'source "$1" && setup_git_ssh', "bash", str(ENTRYPOINT)],
                           env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        lines = p.stdout.splitlines()
        self.assertTrue(all(l.startswith("agentbox: git ssh") for l in lines), lines)
        self.assertNotIn("SECRETBODY", p.stdout)
        return lines

    def mode(self, name):
        return stat.S_IMODE((self.home / ".ssh" / name).stat().st_mode)

    def test_installs_key_known_hosts_and_config(self):
        self.key.write_text(self.PRIVATE)  # no trailing newline
        self.key.chmod(0o440)
        self.kh.write_text(self.HOST + "\n")
        lines = self.setup_ssh()
        self.assertEqual(len(lines), 1)
        self.assertEqual(self.mode("") & 0o777, 0o700)
        self.assertEqual((self.home / ".ssh/id_ed25519").read_text(), self.PRIVATE + "\n")
        self.assertEqual(self.mode("id_ed25519"), 0o600)
        self.assertEqual((self.home / ".ssh/known_hosts").read_text(), self.HOST + "\n")
        self.assertEqual(self.mode("known_hosts"), 0o644)
        conf = (self.home / ".ssh/config").read_text().split()
        self.assertEqual(conf[:2], ["Host", "git-ssh.apj.dev"])
        text = " ".join(conf)
        for want in ("IdentityFile ~/.ssh/id_ed25519", "IdentitiesOnly yes",
                     "StrictHostKeyChecking yes", "BatchMode yes"):
            self.assertIn(want, text)

    def test_existing_trailing_newline_is_not_doubled(self):
        self.key.write_text(self.PRIVATE + "\n")
        self.kh.write_text(self.HOST + "\n")
        self.setup_ssh()
        self.assertEqual((self.home / ".ssh/id_ed25519").read_text(), self.PRIVATE + "\n")

    def test_idempotent_and_the_secret_wins(self):
        self.key.write_text(self.PRIVATE + "\n")
        self.kh.write_text(self.HOST + "\n")
        self.setup_ssh()
        first = {n: (self.home / ".ssh" / n).read_bytes() for n in ("id_ed25519", "known_hosts", "config")}
        (self.home / ".ssh/config").write_text("junk\n")
        (self.home / ".ssh/id_ed25519").write_text("old\n")
        (self.home / ".ssh/id_ed25519").chmod(0o644)
        self.setup_ssh()
        self.assertEqual(first, {n: (self.home / ".ssh" / n).read_bytes() for n in first})
        self.assertEqual(self.mode("id_ed25519"), 0o600)
        self.assertEqual(sorted(p.name for p in (self.home / ".ssh").iterdir()),
                         ["config", "id_ed25519", "known_hosts"])

    def test_absent_or_empty_key_is_a_logged_no_op(self):
        self.kh.write_text(self.HOST + "\n")
        for create in (False, True):
            if create:
                self.key.write_text("")
            lines = self.setup_ssh()
            self.assertEqual(len(lines), 1)
            self.assertIn("no key", lines[0])
            self.assertFalse((self.home / ".ssh").exists())

    def test_missing_known_hosts_installs_the_key_and_warns(self):
        self.key.write_text(self.PRIVATE + "\n")
        lines = self.setup_ssh()
        self.assertEqual(len(lines), 1)
        self.assertIn("WARNING", lines[0])
        self.assertIn("host verification will fail", lines[0])
        self.assertTrue((self.home / ".ssh/id_ed25519").is_file())
        self.assertFalse((self.home / ".ssh/known_hosts").exists())

    def test_runs_before_tetherd_and_never_scans_host_keys(self):
        text = ENTRYPOINT.read_text()
        self.assertLess(text.index("  setup_git_ssh || true"), text.index("\n  start_tetherd\n"))
        code = re.sub(r"(?m)^\s*#.*$", "", text)
        self.assertNotIn("ssh-keyscan", code)
        self.assertNotIn("accept-new", code)
        self.assertNotIn("ssh-agent", code)


class SshdImage(unittest.TestCase):
    def setUp(self):
        self.steps = instructions()
        self.runs = " ".join(a for i, a in self.steps if i == "RUN")
        self.entry = ENTRYPOINT.read_text()

    def test_openssh_server_installed_and_its_build_host_keys_deleted(self):
        self.assertRegex(self.runs, r"apt-get install[^&]*\bopenssh-server\b")
        self.assertIn("rm -f /etc/ssh/ssh_host_*", self.runs)

    def test_config_is_root_owned_in_the_image(self):
        at = [n for n, (i, a) in enumerate(self.steps) if i == "COPY" and "sshd_config" in a]
        self.assertEqual([self.steps[n][1] for n in at], ["--chmod=0644 sshd_config /etc/agentbox/sshd_config"])
        # Copied before USER 1000, so root owns it and `agent` can't edit it.
        user_at = max(n for n, (i, _) in enumerate(self.steps) if i == "USER")
        self.assertLess(at[0], user_at)
        # COPY --chmod=0644 makes /etc/agentbox 0644 too, which nobody can enter.
        self.assertIn("chmod 0755 /etc/agentbox", self.runs)

    def test_entrypoint_runs_sshd_with_that_config_in_the_foreground(self):
        self.assertIn("AGENTBOX_SSHD_CONFIG=${AGENTBOX_SSHD_CONFIG:-/etc/agentbox/sshd_config}", self.entry)
        # sshd re-execs itself, so it must be started by absolute path.
        self.assertIn("AGENTBOX_SSHD_BIN=${AGENTBOX_SSHD_BIN:-/usr/sbin/sshd}", self.entry)
        self.assertIn('"$AGENTBOX_SSHD_BIN" -D -e -f "$AGENTBOX_SSHD_CONFIG" -h "$key"', self.entry)
        self.assertIn('"$AGENTBOX_SSHD_BIN" -T -f "$AGENTBOX_SSHD_CONFIG" -h "$key"', self.entry)

    def test_host_key_is_ed25519_on_the_home_volume_and_private(self):
        self.assertIn("AGENTBOX_SSHD_DIR=${AGENTBOX_SSHD_DIR:-$HOME/.config/agentbox/sshd}", self.entry)
        self.assertIn("ssh-keygen -q -t ed25519 -N ''", self.entry)
        self.assertIn('chmod 600 "$key"', self.entry)
        self.assertIn('umask 077 && mkdir -p "$AGENTBOX_SSHD_DIR"', self.entry)

    def test_every_sshd_log_line_is_prefixed(self):
        body = self.entry.split("# --- 2b. sshd", 1)[1].split("# --- 2c. lifeos", 1)[0]
        msgs = re.findall(r'\blog "([^"]*)"', body)
        self.assertTrue(msgs)
        for m in msgs:
            self.assertTrue(m.startswith("sshd"), m)
        # sshd's own -e log goes through the same prefix.
        self.assertIn("printf 'agentbox: sshd %s\\n'", body)
        self.assertIn("2> >(sshd_log)", body)

    def test_herdr_server_is_a_detached_daemon(self):
        # Saved SSH machines refuse a server that isn't a session leader
        # (detached_server_daemon: false); `machine add` would offer to replace it.
        self.assertIn('setsid herdr server >>"$HOME/.config/herdr/agentbox-server.log" 2>&1 </dev/null &', self.entry)
        self.assertNotIn("setsid -f", self.entry)  # -f forks: $! would no longer be herdr

    def test_supervised_and_stopped_on_shutdown(self):
        self.assertIn("  start_sshd\n", self.entry.split("main() {", 1)[1])
        stop = self.entry.split("shutdown() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn('kill -TERM "$sshd_sup_pid"', stop)
        self.assertIn("for p in $sshd_sup_pid ", stop)


class BuildWorkflow(unittest.TestCase):
    def setUp(self):
        self.wf = yaml.safe_load(WORKFLOW.read_text())
        self.text = WORKFLOW.read_text()
        self.on = triggers(self.wf)

    def build_job(self):
        return self.wf["jobs"]["build-and-push-buildkit"]

    def test_builds_on_push_to_main_and_dispatch(self):
        self.assertIn("workflow_dispatch", self.on)
        self.assertEqual(self.on["push"]["branches"], ["main"])
        self.assertNotIn("pull_request", self.on)

    def test_every_push_to_main_reaches_lab(self):
        # No paths-ignore: a deploy/-only merge must move deploy/lab too. What keeps that
        # cheap is the input key below, not skipping the workflow.
        self.assertNotIn("paths-ignore", self.on["push"])
        self.assertNotIn("paths", self.on["push"])

    def test_publishes_the_commit_image_at_sha_7(self):
        # The lab channel's image is the commit's own; v<VERSION> is release.yml's retag.
        self.assertIn(f"IMAGE: {FORGEJO_IMAGE}", self.text)
        self.assertIn('tag=sha-${GITHUB_SHA::7}', self.text)
        self.assertNotIn('tag=v$(', self.text)

    def test_retags_instead_of_rebuilding_when_no_input_changed(self):
        self.assertIn("key=ctx-$(python3 deploy/channel.py key HEAD)", self.text)
        self.assertIn("Retag an image with the same inputs", [s.get("name") for s in self.build_job()["steps"]])
        # A build pushes both names, so the next commit with the same inputs finds it.
        self.assertIn('\\"name=$IMAGE:${{ steps.version.outputs.tag }},$IMAGE:${{ steps.version.outputs.key }}\\"', self.text)

    def test_builds_the_repo_root_for_amd64_only(self):
        self.assertIn("--local context=. --local dockerfile=.", self.text)
        self.assertIn("--opt platform=linux/amd64", self.text)

    def test_refuses_to_overwrite_a_tag(self):
        self.assertIn("git.apj.dev/v2/lordmuffin/agentbox/manifests/", self.text)
        self.assertIn("already exists", self.text)
        steps = {s.get("name"): s for s in self.build_job()["steps"]}
        self.assertEqual(steps["Build and push"]["if"], "steps.tag.outputs.action == 'build'")

    def test_moves_deploy_lab_after_the_build(self):
        job = self.wf["jobs"]["move-lab"]
        self.assertEqual(job["needs"], "build-and-push-buildkit")
        self.assertEqual(job["permissions"], {"contents": "write"})
        self.assertEqual(self.wf["permissions"], {"contents": "read"})
        run = "\n".join(s.get("run", "") for s in job["steps"])
        self.assertIn('deploy/channel.py pin deploy/k8s/components/image-lab "$TAG" "$DIGEST"', run)
        self.assertIn('git push --force origin "HEAD:refs/heads/deploy/lab"', run)
        # Only the lab pin: deploy/live is release.yml's alone.
        self.assertNotIn("deploy/live", run)
        self.assertNotIn("image-live", run)

    def test_hands_the_read_token_to_buildctl_as_a_secret(self):
        self.assertIn("${{ secrets.SOURCE_READ_TOKEN }}", self.text)
        self.assertIn(f"--secret id={SECRET_ID},", self.text)
        # Never as a build arg, where it would land in the image's history.
        self.assertNotRegex(self.text, r"build-arg:[A-Z_]*TOKEN")

    def test_secret_names_forgejo_accepts(self):
        # Forgejo refuses Actions secret names starting FORGEJO_, GITEA_ or GITHUB_.
        for name in re.findall(r"secrets\.([A-Za-z0-9_]+)", self.text):
            self.assertNotRegex(name, r"^(FORGEJO|GITEA|GITHUB)_", name)

    def test_buildkit_job_on_a_k3s2_runner_pod_and_move_lab_on_the_light_lane(self):
        # buildkitd's NetworkPolicy admits only the forgejo-runner namespace, and
        # runner-01 also offers self-hosted.
        self.assertEqual(set(self.wf["jobs"]), {"build-and-push-buildkit", "move-lab"})
        self.assertIn(self.wf["jobs"]["build-and-push-buildkit"]["runs-on"], ("docker", "ubuntu-latest"))
        # move-lab only edits a file and pushes a branch, so it takes the light lane.
        self.assertEqual(self.wf["jobs"]["move-lab"]["runs-on"], LIGHT_RUNS_ON)

    def test_unit_tests_run_before_the_build(self):
        names = [s.get("name", "") for s in self.build_job()["steps"]]
        self.assertLess(names.index("Unit and static tests"), names.index("Build and push"))
        self.assertLess(names.index("Unit and static tests"), names.index("Retag an image with the same inputs"))

    def step_command(self, name):
        steps = {s.get("name"): s for s in self.build_job()["steps"]}
        run = steps[name]["run"].replace("\\\n", " ")
        (cmd,) = [l for l in run.splitlines() if " build --frontend" in l]
        return cmd

    def build_command(self):
        return self.step_command("Build and push")

    def cache_command(self):
        return self.step_command("Export the build cache")

    def test_the_build_imports_the_registry_cache_and_does_not_export_it(self):
        cmd = self.build_command()
        self.assertIn('--import-cache "type=registry,ref=$IMAGE:buildcache"', cmd)
        # Exported with the image, a layer new to both is uploaded twice at once and
        # Forgejo panics on the second upload, failing the image push (run 616).
        self.assertNotIn("--export-cache", cmd)

    def test_the_cache_is_exported_after_the_image_in_a_step_that_cannot_fail_the_job(self):
        steps = self.build_job()["steps"]
        names = [s.get("name", "") for s in steps]
        self.assertEqual(names.index("Export the build cache"), names.index("Build and push") + 1)
        step = steps[names.index("Export the build cache")]
        self.assertEqual(step["if"], "steps.tag.outputs.action == 'build'")
        self.assertIs(step["continue-on-error"], True)
        cmd = self.cache_command()
        self.assertIn('--import-cache "type=registry,ref=$IMAGE:buildcache"', cmd)
        self.assertRegex(cmd, r'--export-cache "type=registry,ref=\$IMAGE:buildcache,[^"]*"')
        self.assertIn("--output type=cacheonly", cmd)
        self.assertNotIn("push=true", cmd)

    def test_the_cache_build_has_the_image_builds_inputs(self):
        # The same inputs, so every step is a hit in buildkitd and the cache matches the image.
        inputs = lambda c: c.split(" --import-cache ")[0]
        self.assertIn("--secret id=", inputs(self.cache_command()))
        self.assertEqual(inputs(self.build_command()), inputs(self.cache_command()))

    def test_the_cache_export_is_min_and_cannot_fail_the_build(self):
        (opts,) = re.findall(r'--export-cache "([^"]*)"', self.cache_command())
        opts = opts.split(",")
        self.assertIn("mode=min", opts)
        self.assertNotIn("mode=max", opts)  # max would export the private clones
        self.assertIn("ignore-error=true", opts)
        self.assertIn("image-manifest=true", opts)
        self.assertIn("oci-mediatypes=true", opts)

    def test_no_other_tag_is_a_cache_ref(self):
        self.assertEqual(re.findall(r'ref=([^,"\s]+)', self.build_command()), ["$IMAGE:buildcache"])  # import
        self.assertEqual(re.findall(r'ref=([^,"\s]+)', self.cache_command()),
                         ["$IMAGE:buildcache", "$IMAGE:buildcache"])  # import, export
        self.assertNotRegex(self.text, r"cache-(from|to)")

    def test_buildcache_is_not_a_deployable_or_checked_tag(self):
        spec = importlib.util.spec_from_file_location("channel_under_test", ROOT / "deploy/channel.py")
        channel = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(channel)
        self.assertIsNone(channel.TAG.match("buildcache"))  # v<semver> or sha-<7>
        # ctx-<key> is 16 hex characters (channel.py key).
        self.assertIsNone(re.fullmatch(r"ctx-[0-9a-f]{16}", "buildcache"))

    def test_the_cache_adds_no_secret(self):
        self.assertEqual(set(re.findall(r"secrets\.([A-Za-z0-9_]+)", self.text)),
                         {"BUILDKIT_CA", "BUILDKIT_CERT", "BUILDKIT_KEY", "REGISTRY_TOKEN", "SOURCE_READ_TOKEN"})

    def test_talks_mtls_to_the_cluster_builder(self):
        for needle in (ADDR, "--tlscacert", "--tlscert", "--tlskey",
                       "--tlsservername buildkitd.buildkit.svc.cluster.local"):
            self.assertIn(needle, self.text)

    def test_buildctl_is_a_release_checked_by_sha256(self):
        m = re.search(r"buildkit-(v[\d.]+)\.linux-amd64\.tar\.gz", self.text)
        self.assertTrue(m)
        self.assertRegex(self.text, rf"[0-9a-f]{{64}}  buildkit-{re.escape(m[1])}\.linux-amd64")
        self.assertIn("curl -K curlrc -fsSLO https://github.com/moby/buildkit/", self.text)


class ReleaseWorkflow(unittest.TestCase):
    """release.yml: a v<VERSION> tag promotes lab's image to live, never rebuilding."""

    def setUp(self):
        self.text = RELEASE.read_text()
        self.wf = yaml.safe_load(self.text)
        self.on = triggers(self.wf)
        (self.job,) = self.wf["jobs"].values()
        self.run = "\n".join(s.get("run", "") for s in self.job["steps"])

    def test_runs_on_a_release_tag_or_a_dispatch_with_one(self):
        self.assertEqual(self.on["push"], {"tags": ["v*"]})
        self.assertIs(self.on["workflow_dispatch"]["inputs"]["tag"]["required"], True)
        self.assertNotIn("pull_request", self.on)

    def test_the_tag_is_semver_on_main_and_matches_version(self):
        self.assertIn("^v[0-9]+\\.[0-9]+\\.[0-9]+$", self.run)
        self.assertIn('git show "$commit:VERSION"', self.run)
        self.assertIn('git merge-base --is-ancestor "$commit" origin/main', self.run)

    def test_waits_until_lab_has_the_commit(self):
        names = [s.get("name") for s in self.job["steps"]]
        self.assertLess(names.index("Wait until lab has run it"), names.index("Give lab's image the release tag"))
        self.assertIn("git fetch -q origin deploy/lab", self.run)
        self.assertIn("merge-base --is-ancestor", self.run)

    def test_retags_and_never_builds(self):
        self.assertNotIn("buildctl", self.text)
        self.assertNotIn("docker build", self.text)
        self.assertIn("-X PUT", self.run)
        self.assertIn("git.apj.dev/v2/lordmuffin/agentbox/manifests", self.run)

    def test_refuses_to_overwrite_a_release_tag(self):
        self.assertIn("already exists", self.run)
        self.assertIn("Refusing to overwrite", self.run)

    def test_moves_deploy_live_with_the_live_pin(self):
        self.assertEqual(self.job["permissions"], {"contents": "write"})
        self.assertIn("deploy/channel.py pin deploy/k8s/components/image-live", self.run)
        self.assertIn('git push --force origin "HEAD:refs/heads/deploy/live"', self.run)
        self.assertNotIn("deploy/lab\"", self.run)
        self.assertNotIn("image-lab", self.run)

    def test_secret_names_forgejo_accepts(self):
        for name in re.findall(r"secrets\.([A-Za-z0-9_]+)", self.text):
            self.assertNotRegex(name, r"^(FORGEJO|GITEA|GITHUB)_", name)

    def test_on_the_light_lane(self):
        # Polls and retags with curl and git; builds nothing.
        self.assertEqual(self.job["runs-on"], LIGHT_RUNS_ON)


class TenantWorkflow(unittest.TestCase):
    """tenant.yml: the platform's lint and the deploy tests, against pinned homelab-gitops."""

    def setUp(self):
        self.text = TENANT.read_text()
        self.wf = yaml.safe_load(self.text)
        (self.job,) = self.wf["jobs"].values()
        self.run = "\n".join(s.get("run", "") for s in self.job["steps"])

    def test_runs_on_every_pr_and_by_hand_not_on_push(self):
        # On purpose, since the once-per-push change: a push to main is covered by build.yml,
        # and a push to a PR branch by its pull_request run.
        on = triggers(self.wf)
        self.assertIn("pull_request", on)
        self.assertIn("workflow_dispatch", on)
        self.assertNotIn("push", on)

    def test_newer_push_cancels_the_run_in_flight(self):
        group = self.wf["concurrency"]
        self.assertTrue(group["group"].startswith("tenant-"))
        self.assertIn("github.event.pull_request.number", group["group"])
        self.assertIs(group["cancel-in-progress"], True)

    def test_homelab_gitops_is_pinned_to_a_commit(self):
        self.assertRegex(self.wf["env"]["HOMELAB_GITOPS_SHA"], r"^[0-9a-f]{40}$")
        self.assertIn('"$HOMELAB_GITOPS_SHA"', self.run)

    def test_read_token_is_a_header_never_a_url(self):
        self.assertIn('http.extraHeader="Authorization: token $SOURCE_READ_TOKEN"', self.run)
        self.assertNotRegex(self.text, r"https://[^\s\"']*\$\{?\{?\s*(secrets\.|SOURCE_READ_TOKEN)")
        for name in re.findall(r"secrets\.([A-Za-z0-9_]+)", self.text):
            self.assertNotRegex(name, r"^(FORGEJO|GITEA|GITHUB)_", name)

    def test_lints_both_clusters(self):
        for cluster in ("k3s2", "prod"):
            self.assertIn(f"python3 -m scripts.flux_tenant_lint --cluster {cluster} --root ../app", self.run)

    def test_deploy_tests_see_the_platform(self):
        (step,) = [s for s in self.job["steps"] if s.get("name") == "Deploy tests against the platform"]
        self.assertIn("HOMELAB_GITOPS", step["env"])
        self.assertIn("unittest discover -s tests/deploy", step["run"])


class NoGitHubBuild(unittest.TestCase):
    def test_github_holds_no_workflow_file(self):
        wf = ROOT / ".github/workflows"
        self.assertEqual(sorted(wf.iterdir()) if wf.exists() else [], [])


class SourceClone(unittest.TestCase):
    def test_source_host_is_an_arg_defaulting_to_forgejo(self):
        text = DOCKERFILE.read_text()
        self.assertIn("ARG SOURCE_BASE=https://git.apj.dev/lordmuffin", text)
        self.assertIn('clone --quiet "$SOURCE_BASE/tether.git" tether', text)
        self.assertIn('clone --quiet "$SOURCE_BASE/herd.git" herd', text)
        # GitHub's git-over-HTTPS takes the token as basic auth, Forgejo as `token`.
        self.assertIn("x-access-token:%s", text)


class TestWorkflow(unittest.TestCase):
    def test_runs_on_every_pr_and_by_hand_without_secrets(self):
        # On purpose, since the once-per-push change: no `push` trigger. A push to main is
        # tested by build.yml's first step, a push to a PR branch by the pull_request run.
        text = TESTS.read_text()
        wf = yaml.safe_load(text)
        on = triggers(wf)
        self.assertIn("pull_request", on)
        self.assertIn("workflow_dispatch", on)
        self.assertNotIn("push", on)
        self.assertNotIn("${{ secrets.", text)

    def test_newer_push_cancels_the_run_in_flight(self):
        group = yaml.safe_load(TESTS.read_text())["concurrency"]
        self.assertTrue(group["group"].startswith("test-"))
        self.assertIn("github.event.pull_request.number", group["group"])
        self.assertIs(group["cancel-in-progress"], True)


FORGEJO_WORKFLOWS = sorted((ROOT / ".forgejo/workflows").glob("*.yml"))
UNIT_TEST_COMMAND = "unittest discover -s tests -t ."


def fires_on(wf, event, branch=None):
    """Does a workflow's `on:` start it for this event (and, for a push, this branch)?"""
    on = triggers(wf)
    if isinstance(on, str):
        return on == event
    if isinstance(on, list):
        return event in on
    if event not in on:
        return False
    spec = on[event] or {}
    branches = spec.get("branches")
    return branch is None or branches is None or branch in branches


LIGHT_RUNS_ON = "${{ vars.LIGHT_RUNNER || 'ubuntu-latest' }}"


class WorkflowEfficiency(unittest.TestCase):
    """The unit tests run once per event, and no job can hang a runner."""

    def test_no_workflow_uses_a_bare_light_label(self):
        # `light` alone has no fallback: with the lane absent the job would wait forever.
        for path in FORGEJO_WORKFLOWS:
            for name, job in yaml.safe_load(path.read_text())["jobs"].items():
                self.assertNotEqual(str(job["runs-on"]).strip(), "light", f"{path.name}:{name}")
            self.assertNotRegex(path.read_text(), r"runs-on:\s*light\s*$", path.name)

    def test_light_lane_jobs_are_light(self):
        heavy = ("buildctl", "docker", "unittest", "pip install", "npm", "go")
        seen = []
        for path in FORGEJO_WORKFLOWS:
            for name, job in yaml.safe_load(path.read_text())["jobs"].items():
                if "LIGHT_RUNNER" not in str(job["runs-on"]):
                    continue
                seen.append(f"{path.name}:{name}")
                self.assertEqual(job["runs-on"], LIGHT_RUNS_ON)
                self.assertIsInstance(job.get("timeout-minutes"), int, f"{path.name}:{name}")
                for step in job.get("steps", []):
                    for word in heavy:
                        self.assertNotRegex(
                            step.get("run", ""),
                            rf"(?<![\w/.-]){re.escape(word)}(?![\w-])",
                            f"{path.name}:{name} runs {word}",
                        )
        self.assertEqual(
            sorted(seen), ["build.yml:move-lab", "bump-tether.yml:release", "release.yml:promote"]
        )

    def test_a_raised_version_cuts_the_release(self):
        # Any push to main that raises VERSION (the merged tether pin PR, or a hand bump) is
        # tagged by the release job; a lowered or unchanged VERSION is not.
        # The tag must be pushed with the user token: a job-token push starts no workflow,
        # so release.yml would never run.
        path = next(p for p in FORGEJO_WORKFLOWS if p.name == "bump-tether.yml")
        wf = yaml.safe_load(path.read_text())
        self.assertEqual(wf[True]["push"], {"branches": ["main"], "paths": ["VERSION"]})
        self.assertEqual(wf["jobs"]["bump"]["if"], "github.event_name != 'push'")
        release = wf["jobs"]["release"]
        self.assertEqual(release["if"], "github.event_name == 'push'")
        self.assertEqual(release["steps"][0]["with"]["token"], "${{ secrets.BUMP_TOKEN }}")
        script = release["steps"][1]["run"]
        for needle in ("HEAD^ HEAD -- VERSION", "git show HEAD^:VERSION", "sort -V", 'refs/tags/$tag', "git push origin"):
            self.assertIn(needle, script)
        self.assertNotIn("tether: pin ", script)

    def test_the_pin_check_runs_twice_a_day(self):
        # 12:17 and 18:17 UTC: 6:17 AM and 12:17 PM in Chicago in winter (an hour later in summer).
        path = next(p for p in FORGEJO_WORKFLOWS if p.name == "bump-tether.yml")
        wf = yaml.safe_load(path.read_text())
        self.assertEqual(wf[True]["schedule"], [{"cron": "17 12,18 * * *"}])

    def test_the_hold_variable_stops_only_the_scheduled_run(self):
        path = next(p for p in FORGEJO_WORKFLOWS if p.name == "bump-tether.yml")
        wf = yaml.safe_load(path.read_text())
        step = next(s for s in wf["jobs"]["bump"]["steps"] if s.get("name") == "Skip when already pinned")
        self.assertEqual(step["env"]["EVENT"], "${{ github.event_name }}")
        self.assertEqual(step["env"]["TRAIN"], "${{ vars.TETHER_TRAIN }}")
        # Run the step's own script; the pin expressions stand in for a release not yet pinned.
        script = step["run"].replace("${{ steps.rel.outputs.sha }}", "f" * 40).replace(
            "${{ steps.rel.outputs.tag }}", "v9.9.9")
        self.assertNotIn("${{", script)

        def run(event, train):
            with tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "out"
                out.touch()
                (Path(tmp) / "Dockerfile").write_text("ARG TETHER_REF=" + "0" * 40 + "\n")
                env = {k: v for k, v in os.environ.items() if k not in ("EVENT", "TRAIN")}
                env.update(EVENT=event, TRAIN=train, GITHUB_OUTPUT=str(out))
                res = subprocess.run(["bash", "-c", script], cwd=tmp, env=env, capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, res.stderr)
                return out.read_text().split()

        self.assertEqual(run("schedule", "hold"), ["bump=no"])
        self.assertEqual(run("workflow_dispatch", "hold"), ["bump=yes"])
        self.assertEqual(run("schedule", ""), ["bump=yes"])
        self.assertEqual(run("schedule", "go"), ["bump=yes"])

    def test_every_job_has_a_timeout(self):
        self.assertTrue(FORGEJO_WORKFLOWS)
        for path in FORGEJO_WORKFLOWS:
            for name, job in yaml.safe_load(path.read_text())["jobs"].items():
                timeout = job.get("timeout-minutes")
                self.assertIsInstance(timeout, int, f"{path.name}:{name} has no integer timeout-minutes")
                self.assertNotIsInstance(timeout, bool)
                self.assertGreater(timeout, 0, f"{path.name}:{name}")

    def test_unit_tests_run_once_per_event(self):
        for event, branch in (("push", "main"), ("pull_request", None)):
            runs = []
            for path in FORGEJO_WORKFLOWS:
                wf = yaml.safe_load(path.read_text())
                if not fires_on(wf, event, branch):
                    continue
                for name, job in wf["jobs"].items():
                    if any(UNIT_TEST_COMMAND in s.get("run", "") for s in job.get("steps", [])):
                        runs.append(f"{path.name}:{name}")
            self.assertEqual(len(runs), 1, f"{event}: the unit tests run in {runs or 'no job'}")

    def test_fires_on_reads_branch_filters(self):
        # The helper the test above stands on: a push filter for main must not match a branch.
        wf = {True: {"push": {"branches": ["main"]}, "workflow_dispatch": None}}
        self.assertTrue(fires_on(wf, "push", "main"))
        self.assertFalse(fires_on(wf, "push", "feat/x"))
        self.assertFalse(fires_on(wf, "pull_request"))
        self.assertTrue(fires_on({True: {"push": None}}, "push", "feat/x"))
        self.assertTrue(fires_on({True: ["push"]}, "push", "main"))


# --- LifeOS core services (README §LifeOS) ------------------------------------------------
LIFEOS_SERVICES = ROOT / "lifeos-services.sh"
LIFEOS_CMD = ROOT / "lifeos"


class LifeosCommand(unittest.TestCase):
    """The `lifeos` wrapper, against a fake bun that prints its argv."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        fake = self.bin / "bun"
        fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        fake.chmod(0o755)
        self.root = self.tmp / ".claude"

    def run_cmd(self, *args, path=None):
        env = {"HOME": str(self.tmp), "PATH": path or f"{self.bin}:/usr/bin:/bin"}
        return subprocess.run([str(LIFEOS_CMD), *args], env=env, capture_output=True, text=True, timeout=30)

    def install(self):
        (self.root / "LIFEOS/TOOLS").mkdir(parents=True)
        (self.root / "LIFEOS/TOOLS/lifeos.ts").write_text("")
        (self.root / "LIFEOS/LIFEOS_SYSTEM_PROMPT.md").write_text("")

    def test_not_installed_says_how_to_install(self):
        p = self.run_cmd()
        self.assertEqual(p.returncode, 1)
        self.assertIn("LifeOS is not installed", p.stderr)
        self.assertIn("/LifeOS setup", p.stderr)

    def test_runs_the_launcher_with_the_system_prompt_and_passes_args(self):
        self.install()
        p = self.run_cmd("--local", "-r")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.splitlines(), [
            str(self.root / "LIFEOS/TOOLS/lifeos.ts"), "-s",
            str(self.root / "LIFEOS/LIFEOS_SYSTEM_PROMPT.md"), "--local", "-r"])

    def test_no_bun_is_a_clear_error(self):
        self.install()
        self.assertIsNone(shutil.which("bun", path="/usr/bin:/bin"))  # bun lives in /usr/local/bin
        p = self.run_cmd(path="/usr/bin:/bin")
        self.assertEqual(p.returncode, 1)
        self.assertIn("bun is not on PATH", p.stderr)


class LifeosHomeBun(unittest.TestCase):
    """entrypoint.sh's lifeos_home_bun, against a fake image bun."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = self.tmp / "image-bin"
        self.bin.mkdir()
        (self.bin / "bun").write_text("#!/bin/sh\n")
        (self.bin / "bun").chmod(0o755)
        self.home_bun = self.tmp / ".bun/bin/bun"

    def run_fn(self):
        env = {**os.environ, "HOME": str(self.tmp), "PATH": f"{self.bin}:/usr/bin:/bin"}
        return subprocess.run(["bash", "-c", 'source "$1" && lifeos_home_bun', "bash", str(ENTRYPOINT)],
                              env=env, capture_output=True, text=True, timeout=30)

    def test_links_the_image_bun_on_a_fresh_volume(self):
        p = self.run_fn()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(os.readlink(self.home_bun), str(self.bin / "bun"))
        self.assertIn("agentbox: lifeos: linked", p.stdout)

    def test_keeps_a_bun_the_volume_already_has(self):
        self.home_bun.parent.mkdir(parents=True)
        self.home_bun.write_text("mine")
        p = self.run_fn()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(self.home_bun.is_symlink())
        self.assertEqual(self.home_bun.read_text(), "mine")
        self.assertEqual(p.stdout, "")


class LifeosImage(unittest.TestCase):
    def test_bun_is_pinned_and_checked_by_sha256(self):
        text = DOCKERFILE.read_text()
        self.assertRegex(text, r"ARG BUN_VERSION=\d+\.\d+\.\d+\n")
        self.assertRegex(text, r"ARG BUN_SHA256=[0-9a-f]{64}\n")
        self.assertIn('releases/download/bun-v${BUN_VERSION}/bun-linux-x64.zip', text)
        self.assertRegex(text, r'echo "\$\{BUN_SHA256\}  bun\.zip" \| sha256sum -c -')
        self.assertIn("bun --version", text)

    def test_the_release_is_pinned_and_checked(self):
        # v10 dropped LIFEOS_SYSTEM_PROMPT.md, which the `lifeos` command needs.
        text = DOCKERFILE.read_text()
        self.assertIn("ARG LIFEOS_VERSION=8.761.0\n", text)
        self.assertIn("ARG LIFEOS_REF=fb9aef4640a73feae4c2e6483b26f58491ce2665\n", text)
        self.assertIn("ARG LIFEOS_REPO=https://github.com/danielmiessler/LifeOS.git\n", text)
        stage = text.split("FROM sources AS lifeos\n", 1)[1].split("\nFROM ", 1)[0]
        self.assertIn('test "$(git -C lifeos rev-parse HEAD)" = "${LIFEOS_REF}"', stage)
        self.assertIn('< lifeos/LifeOS/install/LIFEOS/VERSION)" = "${LIFEOS_VERSION}"', stage)
        self.assertIn("test -f lifeos/LifeOS/install/LIFEOS/LIFEOS_SYSTEM_PROMPT.md", stage)

    def test_the_release_ships_read_only_and_without_git(self):
        text = DOCKERFILE.read_text()
        self.assertIn("cp -r lifeos/LifeOS /out/lifeos", text)  # that directory, not the clone
        self.assertIn("rm -rf /out/lifeos/.git", text)
        self.assertIn("chmod -R u=rwX,go=rX /out/lifeos", text)
        copies = [a for i, a in final_stage() if i == "COPY"]
        (copy,) = [n for n, a in enumerate(copies) if "/opt/lifeos" in a]
        self.assertEqual(copies[copy], "--from=lifeos /out/lifeos /opt/lifeos")  # no --chown: root's
        herd = next(n for n, a in enumerate(copies) if a.startswith("--from=herd "))
        self.assertLess(copy, herd, "a herd or tetherd bump must not copy it again")

    def test_scripts_ship_in_the_image(self):
        docker = DOCKERFILE.read_text()
        self.assertRegex(docker, r"COPY --chmod=0755 lifeos-services\.sh lifeos /opt/agentbox/")
        # On PATH for every shell, login shells included: no dotfile on the PVC is needed.
        self.assertIn("ln -s /opt/agentbox/lifeos /usr/local/bin/lifeos", docker)
        self.assertTrue(os.access(LIFEOS_CMD, os.X_OK))
        self.assertTrue(os.access(LIFEOS_SERVICES, os.X_OK))

    def test_doctor_tools_are_installed_and_checked(self):
        text = DOCKERFILE.read_text()
        apt = text.split("--no-install-recommends \\\n      bash ", 1)[1].split("\\\n && rm -f /etc/ssh", 1)[0]
        for pkg, check in (("ffmpeg", "ffmpeg -version"), ("gh", "gh --version"),
                           ("imagemagick", "magick -version"), ("yt-dlp", "yt-dlp --version")):
            self.assertRegex(apt, rf"(^|\s){re.escape(pkg)}(\s|$)", pkg)
            self.assertIn(check, text)

    def test_entrypoint_starts_it_and_stops_it_on_shutdown(self):
        entry = ENTRYPOINT.read_text()
        self.assertIn("AGENTBOX_LIFEOS=${AGENTBOX_LIFEOS:-on}", entry)
        self.assertIn("  start_lifeos\n", entry.split("main() {", 1)[1])
        self.assertIn('exec "$AGENTBOX_LIB/lifeos-services.sh"', entry)
        stop = entry.split("shutdown() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn('kill -TERM "$lifeos_pid"', stop)
        self.assertIn("$lifeos_pid", stop.split("for p in ", 1)[1].split(";", 1)[0])

    def test_every_lifeos_log_line_is_prefixed(self):
        entry = ENTRYPOINT.read_text()
        body = entry.split("# --- 2c. lifeos", 1)[1].split("# --- 4. resume", 1)[0]
        msgs = re.findall(r'\blog "([^"]*)"', body)
        self.assertTrue(msgs)
        for m in msgs:
            self.assertTrue(m.startswith("lifeos"), m)
        self.assertIn("printf 'agentbox: lifeos %s\\n'", LIFEOS_SERVICES.read_text())

    def test_pulse_stays_on_loopback(self):
        # Pulse binds 0.0.0.0 only under LIFEOS_PULSE_BIND_ALL; nothing here may set it.
        for f in (ENTRYPOINT, LIFEOS_SERVICES, DOCKERFILE):
            self.assertNotIn("LIFEOS_PULSE_BIND_ALL", f.read_text(), f.name)


class LifeosServices(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.root = self.tmp / "LIFEOS"
        (self.root / "USER/CONDUIT").mkdir(parents=True)

    def sh(self, script, **env):
        e = {**os.environ, "HOME": str(self.tmp), "LIFEOS_ROOT": str(self.root),
             "LIFEOS_STATE_DIR": str(self.state), "LIFEOS_BUN": "/bin/true", **env}
        return subprocess.run(["bash", "-c", f'source "$1"; {script}', "bash", str(LIFEOS_SERVICES)],
                              env=e, capture_output=True, text=True, timeout=30)

    def stamp(self, job, epoch):
        (self.state / f"{job}.last").write_text(f"{epoch}\n")

    def test_not_installed_exits_cleanly_and_says_so(self):
        p = self.sh("main")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("agentbox: lifeos not installed", p.stdout)

    def test_conduit_interval_comes_from_its_config(self):
        self.assertEqual(self.sh("conduit_interval").stdout, "120")
        (self.root / "USER/CONDUIT/config.json").write_text('{"pollIntervalSec": 300}')
        self.assertEqual(self.sh("conduit_interval").stdout, "300")
        for bad in ('{"pollIntervalSec": 0}', '{"pollIntervalSec": "120"}', "not json"):
            (self.root / "USER/CONDUIT/config.json").write_text(bad)
            self.assertEqual(self.sh("conduit_interval").stdout, "120", bad)

    def test_due_every(self):
        self.assertEqual(self.sh("due_every conduit 120 1000").returncode, 0)  # never run
        self.stamp("conduit", 1000)
        self.assertNotEqual(self.sh("due_every conduit 120 1119").returncode, 0)
        self.assertEqual(self.sh("due_every conduit 120 1120").returncode, 0)

    def test_due_daily_runs_once_after_the_slot(self):
        script = 'slot=$(date -d "today 03:00" +%s); due_daily deriver 03:00 "$((slot + {}))"'
        self.assertNotEqual(self.sh(script.format(-60)).returncode, 0)  # before the slot
        self.assertEqual(self.sh(script.format(60)).returncode, 0)  # after it, never run
        p = self.sh('slot=$(date -d "today 03:00" +%s); echo "$((slot + 30))" >"$LIFEOS_STATE_DIR/deriver.last"; '
                    'due_daily deriver 03:00 "$((slot + 60))"')
        self.assertNotEqual(p.returncode, 0)  # already ran after today's slot
        p = self.sh('slot=$(date -d "today 03:00" +%s); echo "$((slot - 86400))" >"$LIFEOS_STATE_DIR/deriver.last"; '
                    'due_daily deriver 03:00 "$((slot + 60))"')
        self.assertEqual(p.returncode, 0)  # last ran yesterday

    def test_run_job_stamps_logs_and_does_not_overlap(self):
        out = self.tmp / "logs/job.log"
        p = self.sh(f'run_job demo "$HOME" "{out}" sh -c "echo ran; sleep 1"; '
                    f'run_job demo "$HOME" "{out}" sh -c "echo second"; wait')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue((self.state / "demo.last").read_text().strip().isdigit())
        log = out.read_text()
        self.assertIn("ran", log)
        self.assertIn("demo still running, skipped", log)
        self.assertNotIn("second", log)

    def test_a_failing_job_is_reported(self):
        p = self.sh(f'run_job demo "$HOME" "{self.tmp}/j.log" sh -c "exit 3"; wait')
        self.assertIn("agentbox: lifeos demo exited 3", p.stdout)


def stage(name):
    """The instructions of the build stage `FROM ... AS <name>`, up to the next FROM."""
    ins = instructions()
    start = next(n for n, (i, a) in enumerate(ins) if i == "FROM" and a.split()[-1] == name)
    end = next((n for n, (i, _) in enumerate(ins) if n > start and i == "FROM"), len(ins))
    return ins[start:end]


def final_stage():
    ins = instructions()
    return ins[max(n for n, (i, _) in enumerate(ins) if i == "FROM"):]


class OnePasswordCli(unittest.TestCase):
    """README §1Password CLI: `op` is pinned and checksummed, and ships without a credential."""

    def setUp(self):
        self.text = DOCKERFILE.read_text()

    def test_op_is_a_pinned_2x_release_checked_by_sha256(self):
        self.assertRegex(self.text, r"ARG OP_VERSION=2\.\d+\.\d+\n")
        self.assertRegex(self.text, r"ARG OP_SHA256=[0-9a-f]{64}\n")
        self.assertIn(
            "https://cache.agilebits.com/dist/1P/op2/pkg/v${OP_VERSION}/op_linux_amd64_v${OP_VERSION}.zip",
            self.text)
        self.assertIn('echo "${OP_SHA256}  op.zip" | sha256sum -c -', self.text)

    def test_op_is_unzipped_after_the_check_and_before_the_chmod(self):
        run = next(a for i, a in instructions() if i == "RUN" and "op.zip" in a)
        self.assertLess(run.index("sha256sum -c -", run.index("OP_SHA256")),
                        run.index("unzip -q -j op.zip op -d /out/bin"))
        self.assertLess(run.index("unzip -q -j op.zip op"), run.index("chmod 0755 /out/bin/*"))

    def test_no_credential_is_baked_in(self):
        # Auth is a separate decision (a service-account token scoped to one vault). The
        # entrypoint hands tetherd only the token file's path (TETHER_OP_SERVICE_ACCOUNT_TOKEN_FILE),
        # never the token in an agent-visible OP_SERVICE_ACCOUNT_TOKEN variable. Comments may name it.
        bare = re.compile(r"(?<![A-Z_])OP_SERVICE_ACCOUNT_TOKEN(?!_)")
        for text in (self.text, ENTRYPOINT.read_text()):
            code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
            self.assertIsNone(bare.search(code))


class JarvisVoiceTools(unittest.TestCase):
    """README §jarvis-voice tests: what `make test` / `make test-all` need, baked in."""

    def setUp(self):
        self.text = DOCKERFILE.read_text()
        self.final = final_stage()
        self.final_runs = " ".join(a for i, a in self.final if i == "RUN")
        self.final_env = " ".join(a for i, a in self.final if i == "ENV")

    def test_downloads_are_pinned_and_checked_by_sha256(self):
        for name, archive, url in (
            ("UV", "uv.tgz", "releases/download/${UV_VERSION}/uv-x86_64-unknown-linux-gnu.tar.gz"),
            ("ACTIONLINT", "actionlint.tgz",
             "releases/download/v${ACTIONLINT_VERSION}/actionlint_${ACTIONLINT_VERSION}_linux_amd64.tar.gz"),
            ("JDK", "jdk.tgz", "adoptium/temurin17-binaries/releases/download/${jdk_tag}/${jdk_file}"),
        ):
            self.assertRegex(self.text, rf"ARG {name}_VERSION=\d+\.\d+\.\d+(\+\d+)?\n", name)
            self.assertRegex(self.text, rf"ARG {name}_SHA256=[0-9a-f]{{64}}\n", name)
            self.assertIn(f'echo "${{{name}_SHA256}}  {archive}" | sha256sum -c -', self.text)
            self.assertIn(url, self.text)

    def test_tools_land_on_path_and_are_run_at_build(self):
        self.assertIn("uv-x86_64-unknown-linux-gnu/uv uv-x86_64-unknown-linux-gnu/uvx", self.text)
        self.assertIn("tar -xzf actionlint.tgz -C /out/bin actionlint", self.text)
        for check in ("uv --version", "uvx --version", "actionlint -version", "java -version",
                      "uv --no-cache python find 3.12", "python3 -m pytest --version"):
            self.assertIn(check, self.final_runs)

    def test_the_jdk_is_java_home_and_on_path(self):
        copies = [a for i, a in self.final if i == "COPY"]
        self.assertIn("--from=toolchains /opt/jdk-17 /opt/jdk-17", copies)
        self.assertIn("JAVA_HOME=/opt/jdk-17", self.final_env)
        self.assertRegex(self.final_env, r"PATH=[^ ]*:/opt/jdk-17/bin:")

    def test_uv_runs_offline_from_the_baked_cache(self):
        for setting in ("UV_CACHE_DIR=/opt/uv/cache", "UV_PYTHON_INSTALL_DIR=/opt/uv/python",
                        "UV_OFFLINE=1", "UV_LINK_MODE=copy"):
            self.assertIn(setting, self.final_env)
        copies = [a for i, a in self.final if i == "COPY"]
        # uv refuses a cache it can't write (it locks it), so the cache is agent's; the Python is not.
        self.assertIn("--from=jarvis-testenv --chown=1000:1000 /opt/uv/cache /opt/uv/cache", copies)
        self.assertIn("--from=jarvis-testenv /opt/uv/python /opt/uv/python", copies)

    def test_the_bake_is_from_a_pinned_public_checkout_and_proven_offline(self):
        self.assertRegex(self.text, r"ARG JARVIS_VOICE_REF=[0-9a-f]{40}\n")
        self.assertIn("ARG JARVIS_VOICE_REPO=https://github.com/lordmuffin/jarvis-voice.git\n", self.text)
        ins = stage("jarvis-testenv")
        runs = " ".join(a for i, a in ins if i == "RUN")
        # Public repo: no token reaches this stage.
        self.assertNotIn("--mount=type=secret", runs)
        self.assertIn('checkout --quiet "${JARVIS_VOICE_REF}"', runs)
        self.assertIn('uv python install --no-bin "$(cat server/.python-version)"', runs)
        # linux syncs every extra so the piper-tts cache is baked (1aae097).
        for project, flags in (("server", ""), ("linux", " --all-extras")):
            self.assertIn(f"(cd {project} && uv sync --frozen{flags}", runs)
            self.assertIn(f"(cd /tmp/jv-offline/{project} && UV_OFFLINE=1 uv sync --frozen", runs)
        # linux also runs `uv run --all-extras` online, to warm the index pages the offline run needs.
        self.assertIn("uv sync --frozen --all-extras && uv run --all-extras pytest --version)", runs)
        # Baked pinned; then run unpinned and offline, as the pod's Makefile runs it.
        self.assertRegex(self.text, r"ARG ACTIONLINT_PY_VERSION=\d+(\.\d+){3}\n")
        online = runs.index('uvx --from "actionlint-py==${ACTIONLINT_PY_VERSION}" actionlint -version')
        self.assertLess(online, runs.index("UV_OFFLINE=1 uvx --from actionlint-py actionlint -version"))

    def test_agentbox_pg_ships_on_path(self):
        self.assertIn("COPY --chmod=0755 agentbox-pg.sh /opt/agentbox/", self.text)
        self.assertIn("ln -s /opt/agentbox/agentbox-pg.sh /usr/local/bin/agentbox-pg", self.final_runs)


class HomelabGitopsTools(unittest.TestCase):
    """README §homelab-gitops tests: kustomize, conftest, kubeconform and yamllint on PATH, at the
    versions homelab-gitops pins (its tools.versions and requirements-dev.txt), so its
    `make test` and `make lint` run in the pod without `make tools` / `make deps` first."""

    # homelab-gitops tools.versions. The sha256s are of the linux amd64 release tarballs,
    # which is what its scripts/tdd/install-tools.sh checks. Bump with that file.
    PINS = {
        "KUSTOMIZE": ("5.4.3", "3669470b454d865c8184d6bce78df05e977c9aea31c30df3c669317d43bcc7a7",
                      "kustomize.tgz",
                      "kubernetes-sigs/kustomize/releases/download/kustomize%2Fv${KUSTOMIZE_VERSION}/"
                      "kustomize_v${KUSTOMIZE_VERSION}_linux_amd64.tar.gz"),
        "CONFTEST": ("0.56.0", "620f41640d63bbde1646a108ce2816ba54c980466ceebb7e754dda2d508e8cd5",
                     "conftest.tgz",
                     "open-policy-agent/conftest/releases/download/v${CONFTEST_VERSION}/"
                     "conftest_${CONFTEST_VERSION}_Linux_x86_64.tar.gz"),
        "KUBECONFORM": ("0.6.7", "95f14e87aa28c09d5941f11bd024c1d02fdc0303ccaa23f61cef67bc92619d73",
                        "kubeconform.tgz",
                        "yannh/kubeconform/releases/download/v${KUBECONFORM_VERSION}/"
                        "kubeconform-linux-amd64.tar.gz"),
    }
    # homelab-gitops requirements-dev.txt.
    YAMLLINT_VERSION = "1.35.1"

    def setUp(self):
        self.text = DOCKERFILE.read_text()
        self.final = final_stage()
        self.final_runs = " ".join(a for i, a in self.final if i == "RUN")

    def test_kustomize_and_conftest_match_homelab_gitops_pins(self):
        for name, (version, sha, archive, url) in self.PINS.items():
            self.assertIn(f"ARG {name}_VERSION={version}\n", self.text, name)
            self.assertIn(f"ARG {name}_SHA256={sha}\n", self.text, name)
            self.assertIn(url, self.text, name)

    def test_kustomize_and_conftest_are_checked_by_sha256_before_unpacking(self):
        runs = " ".join(a for i, a in stage("toolchains") if i == "RUN")
        for name, (_, _, archive, _) in self.PINS.items():
            check = f'echo "${{{name}_SHA256}}  {archive}" | sha256sum -c -'
            self.assertIn(check, runs, name)
            tool = name.lower()
            unpack = f"tar -xzf {archive} -C /out/bin {tool}"
            self.assertIn(unpack, runs, name)
            self.assertLess(runs.index(check), runs.index(unpack), name)

    def test_they_land_on_path_and_are_run_at_build(self):
        self.assertIn("kustomize version", self.final_runs)
        self.assertIn("conftest --version", self.final_runs)
        self.assertIn("kubeconform -v", self.final_runs)
        self.assertIn("yamllint --version", self.final_runs)

    def test_yamllint_is_pinned_and_installed_offline_from_the_baked_wheelhouse(self):
        self.assertIn(f"ARG YAMLLINT_VERSION={self.YAMLLINT_VERSION}\n", self.text)
        self.assertIn("python3 -m venv /opt/yamllint", self.final_runs)
        self.assertRegex(self.final_runs, r"/opt/yamllint/bin/pip install [^&]*--no-index "
                         r"--find-links /opt/homelab-test-env/wheelhouse "
                         r'"yamllint==\$\{YAMLLINT_VERSION\}"')
        self.assertIn("ln -s /opt/yamllint/bin/yamllint /usr/local/bin/yamllint", self.final_runs)
        # The wheelhouse is copied in before the venv is made from it.
        copy = next(n for n, (i, a) in enumerate(self.final)
                    if i == "COPY" and "/opt/homelab-test-env /opt/homelab-test-env" in a)
        venv = next(n for n, (i, a) in enumerate(self.final)
                    if i == "RUN" and "python3 -m venv /opt/yamllint" in a)
        self.assertLess(copy, venv)


class PostgresImage(unittest.TestCase):
    """PostgreSQL 16 from PGDG: pinned key, no cluster and no private key in the image."""

    def setUp(self):
        self.text = DOCKERFILE.read_text()
        self.final = final_stage()
        self.final_runs = " ".join(a for i, a in self.final if i == "RUN")

    def test_the_pgdg_key_is_accepted_only_by_its_fingerprint(self):
        self.assertIn("ARG PGDG_FINGERPRINT=B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8\n", self.text)
        runs = " ".join(a for i, a in stage("pgdg") if i == "RUN")
        self.assertIn("gpg --batch --with-colons --show-keys /tmp/pgdg.asc", runs)
        self.assertIn('test "$fprs" = "$PGDG_FINGERPRINT"', runs)
        self.assertLess(runs.index('test "$fprs"'), runs.index("gpg --batch --dearmor"))
        self.assertIn("'Signed-By: /usr/share/keyrings/apt.postgresql.org.gpg'", runs)
        self.assertIn("'Suites: trixie-pgdg' 'Components: main 16'", runs)

    def test_only_the_keyring_and_the_source_reach_the_image(self):
        copies = [a for i, a in self.final if i == "COPY" and "--from=pgdg" in a]
        self.assertEqual(copies, [
            "--from=pgdg /out/apt.postgresql.org.gpg /usr/share/keyrings/apt.postgresql.org.gpg",
            "--from=pgdg /out/pgdg.sources /etc/apt/sources.list.d/pgdg.sources"])

    def test_server_and_client_16_with_no_cluster_in_the_image(self):
        runs = self.final_runs
        self.assertRegex(runs, r"apt-get install[^&]*\bpostgresql-common postgresql-client-16\b")
        server = runs.index("apt-get install -y --no-install-recommends postgresql-16 ")
        # The server's postinst would make a cluster unless create_main_cluster is off by then.
        self.assertLess(runs.index("postgresql-common postgresql-client-16"), runs.index("(create_main_cluster)"))
        self.assertLess(runs.index("grep -qx 'create_main_cluster = false' /etc/postgresql-common/createcluster.conf"),
                        server)
        self.assertLess(server, runs.index("test ! -e /etc/postgresql/16/main"))

    def test_no_snakeoil_key_ships(self):
        self.assertIn("rm -f /etc/ssl/private/ssl-cert-snakeoil.key /etc/ssl/certs/ssl-cert-snakeoil.pem",
                      self.final_runs)

    def test_pg_dump_and_pg_restore_are_major_16(self):
        # jarvis-voice's test_backup.py uses the host's only when they match the server's major.
        self.assertIn("pg_dump --version | grep -q '(PostgreSQL) 16\\.'", self.final_runs)
        self.assertIn("pg_restore --version | grep -q '(PostgreSQL) 16\\.'", self.final_runs)
        self.assertIn("/usr/lib/postgresql/16/bin/postgres --version", self.final_runs)
        self.assertIn("python3-pytest", self.final_runs)


class BuildCache(unittest.TestCase):
    """Layer order and stage split: a tetherd or herd bump must not redo the npm install, and
    tetherd must not run tether's own web tests (they run in tether's CI)."""

    # Every version check that used to sit in the npm RUN, with the COPY (or None, for apt) that
    # brings its binary into the final stage.
    CHECKS = (
        ("claude --version", None), ("gemini --version", None), ("copilot --version", None),
        ("railway --version", None), ("playwright-mcp --version", None), ("node --version", None),
        ("chromium --version", None),
        ("herdr --version", "--from=toolchains /out/bin/"),
        ("agy --version", "--from=toolchains /out/bin/"),
        ("herd -h", "--from=herd "),
        ("tetherd version", "--from=tetherd "),
        ("fj version", "--from=toolchains /out/bin/"),
        ("kubectl version --client", "--from=toolchains /out/bin/"),
        ("op --version", "--from=toolchains /out/bin/"),
        ("netbird version", "--from=toolchains /out/bin/"),
        ("bun --version", "--from=toolchains /out/bin/"),
        ("ffmpeg -version", None), ("magick -version", None), ("gh --version", None),
        ("yt-dlp --version", None),
        ("uv --version", "--from=toolchains /out/bin/"),
        ("uvx --version", "--from=toolchains /out/bin/"),
        ("actionlint -version", "--from=toolchains /out/bin/"),
        ("uv --no-cache python find 3.12", "--from=jarvis-testenv /opt/uv/python"),
        ("java -version", "--from=toolchains /opt/jdk-17"),
        ("pg_dump --version", None), ("pg_restore --version", None),
        ("psql --version", None), ("/usr/lib/postgresql/16/bin/postgres --version", None),
        ("python3 -m pytest --version", None),
        ("go version", "--from=toolchains /usr/local/go"),
    )

    def setUp(self):
        self.final = final_stage()

    def index(self, word, needle):
        """Position in the final stage of the first `word` instruction containing `needle`."""
        return next(n for n, (i, a) in enumerate(self.final) if i == word and needle in a)

    def npm(self):
        return self.index("RUN", "npm install -g")

    def test_npm_install_follows_node_and_precedes_every_often_changing_copy(self):
        npm = self.npm()
        self.assertGreater(npm, self.index("COPY", "--from=node /opt/node /opt/node"))
        for needle in ("--from=tetherd", "--from=herd", "--from=testenv", "--from=jarvis-testenv",
                       "--from=toolchains /opt/jdk-17"):
            for n, (i, a) in enumerate(self.final):
                if i == "COPY" and needle in a:
                    self.assertLess(npm, n, a)
        # The pin is still there; and node comes from the node stage, not from toolchains.
        copies = [a for i, a in self.final if i == "COPY"]
        self.assertNotIn("--from=toolchains /opt/node /opt/node", copies)

    def test_often_changing_copies_come_last_before_the_checks(self):
        herd, tetherd = self.index("COPY", "--from=herd"), self.index("COPY", "--from=tetherd")
        self.assertLess(herd, tetherd)
        for n, (i, a) in enumerate(self.final):
            if i == "COPY" and "--from=" in a and "--from=herd" not in a and "--from=tetherd" not in a:
                self.assertLess(n, herd, a)

    def test_no_file_copied_after_npm_is_a_name_the_npm_install_creates(self):
        # npm's global bins are claude, gemini, copilot, railway, playwright-mcp and playwright-core; the
        # COPYs that follow it must not overwrite them. herd installs bin/herd and share/herd.
        npm_bins = {"claude", "gemini", "copilot", "railway", "playwright-mcp", "playwright-core"}
        text = DOCKERFILE.read_text()
        fetched = set(re.findall(r"/out/bin/(\w[\w-]*)", text))
        self.assertTrue(fetched)
        self.assertFalse(fetched & npm_bins, fetched & npm_bins)
        for i, a in self.final:
            if i == "COPY":
                self.assertNotIn(a.split()[-1].rsplit("/", 1)[-1], npm_bins, a)

    def test_every_check_is_in_a_final_stage_run_after_the_copy_that_brings_its_binary(self):
        runs = [(n, a) for n, (i, a) in enumerate(self.final) if i == "RUN"]
        for check, source in self.CHECKS:
            where = [n for n, a in runs if check in a]
            self.assertTrue(where, f"no final-stage RUN checks {check!r}")
            if source is not None:
                copies = [n for n, (i, a) in enumerate(self.final) if i == "COPY" and source in a]
                self.assertTrue(copies, source)
                self.assertGreater(min(where), max(copies), check)

    def test_the_npm_run_checks_only_what_it_installed(self):
        run = self.final[self.npm()][1]
        for check in ("claude --version", "gemini --version", "copilot --version",
                      "railway --version", "playwright-mcp --version", "node --version", "npm cache clean --force"):
            self.assertIn(check, run)
        for check in ("herdr", "tetherd", "fj version", "kubectl", "bun ", "uv ", "java", "go version"):
            self.assertNotIn(check, run)

    def test_tetherd_builds_the_bundle_and_skips_tethers_own_tests(self):
        ins = stage("tetherd")
        self.assertEqual(ins[0][1].split()[0], "tether-src")
        runs = " ".join(a for i, a in ins if i == "RUN")
        self.assertIn("make web-embed", runs)
        self.assertIn("make -o web build", runs)
        self.assertLess(runs.index("make web-embed"), runs.index("make -o web build"))
        for target, path in (("/root/.npm", "npm"), ("/root/.cache/go-build", "go"),
                             ("/root/go/pkg/mod", "go")):
            self.assertIn(f"--mount=type=cache,target={target}", runs, path)

    def test_no_stage_runs_tests_or_a_bare_make_build(self):
        for word, args in instructions():
            if word == "RUN":
                self.assertNotRegex(args, r"npm test|npm run typecheck", args)
                for m in re.finditer(r"make\b([^&;|]*)", args):
                    if re.search(r"\bbuild\b", m.group(1)):
                        self.assertIn("-o web", m.group(1), args)

    def test_tether_and_herd_are_cloned_in_different_stages_with_the_secret_mount(self):
        tether, herd = stage("tether-src"), stage("herd-src")
        for ins, repo, other in ((tether, "tether.git", "herd.git"), (herd, "herd.git", "tether.git")):
            runs = [a for i, a in ins if i == "RUN"]
            self.assertEqual(len(runs), 1)
            self.assertIn(f"--mount=type=secret,id={SECRET_ID}", runs[0])
            self.assertIn(repo, runs[0])
            self.assertNotIn(other, runs[0])
            self.assertTrue(any(i == "ARG" and a.startswith("SOURCE_BASE=") for i, a in ins))
        self.assertIn("TETHER_REF", " ".join(a for i, a in tether))
        self.assertNotIn("HERD_REF", " ".join(a for i, a in tether))
        self.assertIn("HERD_REF", " ".join(a for i, a in herd))
        self.assertNotIn("TETHER_REF", " ".join(a for i, a in herd))
        self.assertEqual(stage("herd")[0][1].split()[0], "herd-src")

    def test_herd_ref_is_a_full_sha_with_plan_status(self):
        # tetherd's herd reader (list_herd_plans) runs `herd plan status`, which landed in
        # herd #27. The Nov 10 pin below predates it, so tetherd answered "too_old".
        refs = re.findall(r"^ARG HERD_REF=(\S+)$", DOCKERFILE.read_text(), re.M)
        self.assertEqual(len(refs), 1)
        self.assertRegex(refs[0], r"^[0-9a-f]{40}$")
        self.assertNotEqual(refs[0], "153051cb802de27a1fe0f18597e98fbe1c5a6b8e")

    def test_node_is_pinned_once_in_the_node_stage(self):
        text = DOCKERFILE.read_text()
        for name in ("NODE_VERSION", "NODE_SHA256"):
            self.assertEqual(len(re.findall(rf"^ARG {name}=", text, re.M)), 1, name)
        node = stage("node")
        args = " ".join(a for i, a in node if i == "ARG")
        self.assertIn("NODE_VERSION=", args)
        self.assertIn("NODE_SHA256=", args)
        self.assertIn('echo "${NODE_SHA256}  node.txz" | sha256sum -c -',
                      " ".join(a for i, a in node if i == "RUN"))
        for name in ("toolchains", "sources", "tetherd", "herd"):
            self.assertNotIn("NODE_", " ".join(a for i, a in stage(name)).replace("/opt/node", ""))
        copies = [a for i, a in stage("toolchains") if i == "COPY"]
        self.assertIn("--from=node /opt/node /opt/node", copies)


if __name__ == "__main__":
    unittest.main()
