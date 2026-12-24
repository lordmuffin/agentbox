"""agentbox as a Flux tenant: the manifests in deploy/ (homelab-gitops docs/agentbox.md).

Ported from homelab-gitops tests/tdd/test_agentbox.py (and the one StatefulSet check in
test_agentbox_prod_kubeconfig.py) when the manifests moved here. Every assertion about the
workload is kept; what changed is where each object lives:

- deploy/k8s/base/ holds every namespaced object of apps/services/agentbox/, with no
  namespace and no Namespace; the overlays set namespace agentbox. The k3s2 overlays add
  the kubectl-readonly and alerts components; prod adds neither.
- The Namespace, the PriorityClass, the ClusterRole and ClusterRoleBinding agentbox-reader
  and the Secret agentbox-ssh-pc-token stay with the platform. Their exact manifests are
  in deploy/PLATFORM-HANDOFF.md, and the checks on them read those blocks.
- Checks that also read a platform file (the tether ingress, Traefik, the reflector
  certificate, docs/agentbox.md §Decisions, today's render) need a homelab-gitops checkout:
  HOMELAB_GITOPS=<dir>, or one next to this repo. CI (.forgejo/workflows/tenant.yml) sets
  it to the pinned commit; without one those checks skip.
- Checks that render need kustomize on PATH, and skip without it.

The workload, as before:

- One pod, pinned to the node docs/agentbox.md §Decisions chose, inside the
  critical-stateful allowlist. Its home is a local-path volume, never NFS: tetherd's
  SQLite and git's locks misbehave on NFS.
- Non-root, no privilege, no hostPath, and no Kubernetes API token by default. The
  read-only kubectl component is in both k3s2 overlays and mounts its token at a path of
  its own.
- Secrets arrive as files from one OnePasswordItem each, never as env.
- tetherd's client CA is the PUBLIC ca.crt of tether-proxy-ca, carried by the
  tetherd-server-tls Secret that cert-manager issues in traefik and reflector copies
  here (the only reflection into agentbox). The tether-proxy-ca Secret holds the CA
  key, and whoever has that key can sign in to tether as anyone, so nothing here may
  name, copy or reflect it.
- The namespace is default-deny both ways. Egress is the short list in
  docs/agentbox.md §Decisions egress-cidrs, named post-DNAT (backend pods and
  target ports, never a VIP), and ingress is 7443 from Traefik only. The API
  servers are reachable only with the kubectl component.
- A PDB with maxUnavailable 0, so a drain never evicts a turn mid-flight, and a
  non-preempting PriorityClass above default workloads.
- Alerts reach a person through ntfy, by the real Alertmanager route tree.
"""
import copy
import functools
import importlib.util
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
DEPLOY = ROOT / "deploy"
BASE = DEPLOY / "k8s/base"
LIVE = DEPLOY / "k8s/agentbox"  # k3s2, live channel: what services-agentbox applied
LAB = DEPLOY / "k8s/agentbox-lab"
PROD = DEPLOY / "k8s/agentbox-prod"
READER = DEPLOY / "k8s/components/kubectl-readonly"
ALERTS = DEPLOY / "k8s/components/alerts"
FLUX = DEPLOY / "flux"
HANDOFF = DEPLOY / "PLATFORM-HANDOFF.md"
ENTRIES = {  # entry directory -> the overlay its Kustomization applies
    "k3s2/live": "./deploy/k8s/agentbox",
    "k3s2/lab": "./deploy/k8s/agentbox-lab",
    "prod/live": "./deploy/k8s/agentbox-prod",
}
NAMESPACE = "agentbox"
SERVER_SECRET = "tetherd-server-tls"
# Where entrypoint.sh reads them (its header), and the 1Password item behind each.
SECRET_FILES = {
    "/run/secrets/agentbox/tether-hmac/key": "agentbox-tether-hmac",
    "/run/secrets/agentbox/tether-vapid/key": "agentbox-tether-vapid",
    "/run/secrets/agentbox/tether-app-session/key": "agentbox-tether-app-session",
    "/run/secrets/agentbox/tether-seal/key": "agentbox-tether-seal",
    "/run/secrets/agentbox/tether-satellites/andrew-gamingpc/secret": "agentbox-tether-satellite-andrew-gamingpc",
    "/run/secrets/agentbox/forgejo-token/token": "agentbox-forgejo-token",
    "/run/secrets/agentbox/git-ssh/key": "agentbox-git-ssh",
    "/run/secrets/agentbox/anthropic-api-key/credential": "agentbox-anthropic-api-key",
    "/run/secrets/agentbox/litellm-proxy-key/password": "litellm-proxy-key",
    "/run/secrets/agentbox/netbird/setup-key": "agentbox-netbird-setup-key",
    "/run/secrets/agentbox/tether-ingress/secret": "agentbox-tether-ingress",
    # Mounted in the lifeos-user-push sidecar only (homelab-gitops docs/lifeos-user-backup.md).
    "/run/secrets/agentbox/lifeos-user-push/key": "agentbox-lifeos-user-push",
}
# litellm-proxy's per-caller key keeps that convention's Secret name (litellm-proxy-key,
# docs/litellm-proxy-auth.md) instead of an agentbox- prefix.
LITELLM_ITEM = ("litellm-proxy-key", "LiteLLM Proxy Key - agentbox")
# agentbox-git-ssh is the Secret name; its 1Password item is titled `agentbox SSH`.
ITEM_TITLES = {LITELLM_ITEM[0]: LITELLM_ITEM[1], "agentbox-git-ssh": "agentbox SSH",
               "agentbox-netbird-setup-key": "NetBird Setup Key - agentbox"}
SUGGEST_KEY = "/run/secrets/agentbox/litellm-proxy-key/password"
# Optional volumes. tetherd-server-tls is not a 1Password item: without it tetherd's
# proxy listener stays off (no CA file) and the harness still runs.
OPTIONAL_ITEMS = {"agentbox-anthropic-api-key", LITELLM_ITEM[0], SERVER_SECRET, "agentbox-tether-vapid",
                  "agentbox-tether-app-session", "agentbox-tether-seal", "agentbox-tether-satellite-andrew-gamingpc",
                  "agentbox-git-ssh", "agentbox-netbird-setup-key", "agentbox-tether-ingress",
                  "agentbox-lifeos-user-push"}
IMAGE = "git.apj.dev/lordmuffin/agentbox"
PULL_ITEM = "agentbox-registry-pull"
IMAGE_REPO = "lordmuffin/agentbox"
DIGEST = r"sha256:[0-9a-f]{64}"


def _platform():
    env = os.environ.get("HOMELAB_GITOPS")
    if env:
        p = Path(env)
        if not (p / "docs/flux-tenants.md").is_file():
            raise RuntimeError(f"HOMELAB_GITOPS={env} is not a homelab-gitops checkout")
        return p
    sibling = ROOT.parent / "homelab-gitops"
    return sibling if (sibling / "docs/flux-tenants.md").is_file() else None


PLATFORM = _platform()
needs_platform = unittest.skipUnless(PLATFORM, "no homelab-gitops checkout (set HOMELAB_GITOPS)")
needs_kustomize = unittest.skipUnless(shutil.which("kustomize"), "kustomize not on PATH")


def platform(rel):
    """A file in the homelab-gitops checkout; skips the test when there is none."""
    if PLATFORM is None:
        raise unittest.SkipTest("no homelab-gitops checkout (set HOMELAB_GITOPS)")
    return PLATFORM / rel


@functools.lru_cache(maxsize=None)
def _parsed(path):
    return [d for d in yaml.safe_load_all(Path(path).read_text()) if d]


def docs(path):
    """The YAML documents in a file, parsed once per run; each call gets its own copy."""
    return copy.deepcopy(_parsed(str(path)))


def objects():
    """Every object deploy/k8s/base lists, with the overlays' namespace filled in."""
    base = yaml.safe_load((BASE / "kustomization.yaml").read_text())
    kus = yaml.safe_load((LIVE / "kustomization.yaml").read_text())
    out = []
    for f in base["resources"]:
        for d in docs(BASE / f):
            d.setdefault("metadata", {}).setdefault("namespace", kus["namespace"])
            out.append(d)
    return kus, out


def handoff_objects():
    """The manifests deploy/PLATFORM-HANDOFF.md hands to the platform, from its yaml blocks."""
    blocks = re.findall(r"^```yaml\n(.*?)^```$", HANDOFF.read_text(), re.S | re.M)
    return [d for b in blocks for d in yaml.safe_load_all(b) if d]


def decision(key):
    """A `- key: value` line from homelab-gitops docs/agentbox.md §Decisions."""
    text = platform("docs/agentbox.md").read_text().split("\n## Decisions\n", 1)[1]
    m = re.search(rf"^- {re.escape(key)}: (.+)$", text, re.M)
    if not m:
        raise AssertionError(f"no {key} in docs/agentbox.md §Decisions")
    return m.group(1).strip()


def by_kind(objs, kind):
    return [o for o in objs if o["kind"] == kind]


@functools.lru_cache(maxsize=None)
def _render(path):
    return subprocess.run(["kustomize", "build", path], capture_output=True, text=True, check=True).stdout


def build(path):
    """`kustomize build` output: overlays include `../base` and components. Each path is
    rendered once per run; every call gets its own copy of the objects."""
    return [d for d in yaml.safe_load_all(_render(str(path))) if d]


def statefulset(objs):
    (sts,) = by_kind(objs, "StatefulSet")
    return sts


class Workload(unittest.TestCase):
    def setUp(self):
        self.kus, self.objs = objects()
        self.sts = statefulset(self.objs)
        self.pod = self.sts["spec"]["template"]["spec"]
        (self.c,) = self.pod["containers"]

    def env(self):
        return {e["name"]: e for e in self.c.get("env", [])}

    def mounts(self):
        return {m["mountPath"]: m for m in self.c["volumeMounts"]}

    def volumes(self):
        return {v["name"]: v for v in self.pod["volumes"]}

    def test_image_has_a_tetherd_with_web_push(self):
        # v0.2.0's tetherd has no --notify and still needs Home Assistant. The first
        # image built from a tether with webpush and no HA is v0.3.0 (lordmuffin/agentbox);
        # the cut-over PR stays a draft until that tag exists on GHCR. Never merge it against v0.2.0.
        # v0.3.6 was the first whose entrypoint makes 0600 copies of TETHER_SATELLITES' files
        # and drops an unusable one instead of letting tetherd refuse to start (Federation).
        self.assertEqual(self.c["image"], "git.apj.dev/lordmuffin/agentbox:v0.3.81@sha256:09452fadf129f11a2fb28247145d65609db502aaba49c12cb9900902783c3c74")

    def test_android_app_sign_in_is_all_three_settings(self):
        # tetherd refuses to start on a partial --app-* set (#895 took tether down).
        env = self.env()
        self.assertEqual(env["TETHER_APP_OIDC_ISSUER"]["value"], "https://pocket-id.apj.dev")
        self.assertRegex(env["TETHER_APP_OIDC_CLIENT_ID"]["value"], r"^[0-9a-f-]{36}$")
        self.assertEqual(env["TETHER_APP_SESSION_KEY_FILE"]["value"],
                         "/run/secrets/agentbox/tether-app-session/key")

    def test_tenancy_matches_the_ingress(self):
        # A single-mode tetherd behind a host with no forward-auth answers every browser
        # 403 (#975 merged before the hub was switched). Change both together.
        env = self.env()
        multi = env.get("TETHER_TENANCY", {}).get("value", "single") == "multi"
        for f in ("ingress.yaml", "ingress-promoted.yaml"):
            for ing in docs(platform("apps/services/tether") / f):
                if ing["kind"] != "Ingress":
                    continue
                mws = ing["metadata"]["annotations"]["traefik.ingress.kubernetes.io/router.middlewares"]
                self.assertIs("forward-auth" not in mws, multi, f)

    def test_notifies_by_web_push_with_no_home_assistant(self):
        env = self.env()
        self.assertEqual(env["TETHER_NOTIFY"]["value"], "webpush")
        # A URL, so no email address is in git.
        self.assertRegex(env["TETHER_WEBPUSH_SUBJECT"]["value"], r"^https://")
        self.assertEqual(env["TETHER_WEBPUSH_KEY"]["value"], "/run/secrets/agentbox/tether-vapid/key")
        self.assertEqual([n for n in env if n.startswith("TETHER_HA_")], [])
        self.assertNotIn("ha-token", self.volumes())
        self.assertNotIn("home-assistant", yaml.safe_dump(self.pod["volumes"]))

    def test_vapid_key_is_its_own_optional_item(self):
        items = {o["metadata"]["name"]: o for o in by_kind(self.objs, "OnePasswordItem")}
        self.assertEqual(items["agentbox-tether-vapid"]["spec"]["itemPath"], "vaults/HomeLab/items/agentbox-tether-vapid")
        (vol,) = [v for v in self.pod["volumes"] if v.get("secret", {}).get("secretName") == "agentbox-tether-vapid"]
        # Optional, or a missing 1Password item is #879's ContainerCreating again.
        self.assertIs(vol["secret"]["optional"], True)
        self.assertEqual([(i["key"], i["path"]) for i in vol["secret"]["items"]], [("key", "key")])

    def test_web_terminal_needs_no_allowed_peers(self):
        # --allowed-peers gates tetherd's loopback gateway (127.0.0.1, unused in the pod).
        # The proxy listener serves the web terminal and ignores it, admitting by
        # --allowed-users (tether docs/proxy.md).
        self.assertNotIn("TETHER_ALLOWED_PEERS", self.env())

    def test_everything_is_in_the_agentbox_namespace(self):
        # Every overlay sets it; the Namespace itself is the platform's (the tenant stub).
        for overlay in (LIVE, LAB, PROD):
            self.assertEqual(yaml.safe_load((overlay / "kustomization.yaml").read_text())["namespace"],
                             NAMESPACE, overlay)
        self.assertFalse(by_kind(self.objs, "Namespace"))
        self.assertNotIn("namespace", yaml.safe_load((BASE / "kustomization.yaml").read_text()))
        (ns,) = by_kind(handoff_objects(), "Namespace")
        self.assertEqual(ns["metadata"]["name"], NAMESPACE)

    def test_one_replica_named_agentbox(self):
        self.assertEqual(self.sts["metadata"]["name"], "agentbox")
        self.assertEqual(self.sts["spec"]["replicas"], 1)
        self.assertEqual(self.sts["spec"]["serviceName"], "agentbox")

    def test_image_is_one_semver_tag_pinned_by_digest(self):
        # Tag and digest, so a re-pushed tag can't change what runs. What a cluster runs is
        # the channel component's pin (ImagePins); this is the release main starts from.
        m = re.fullmatch(rf"{re.escape(IMAGE)}:v(\d+\.\d+\.\d+)@{DIGEST}", self.c["image"])
        self.assertTrue(m, self.c["image"])

    def test_the_doc_names_the_image(self):
        # homelab-gitops docs/agentbox.md §Image names this repo and, while it still names
        # a tag rather than the channels (deploy/PLATFORM-HANDOFF.md §Platform changes 6),
        # the same one.
        image = platform("docs/agentbox.md").read_text().split("\n## Image\n", 1)[1].split("\n## ", 1)[0]
        self.assertIn(IMAGE_REPO, image)
        if re.search(rf"`{re.escape(IMAGE)}:v\d", image):
            self.assertIn(f"`{self.c['image']}`", image)

    def test_pinned_to_the_chosen_node_inside_the_allowlist(self):
        node = decision("node")
        self.assertEqual(self.pod["nodeSelector"], {"kubernetes.io/hostname": node})
        terms = self.pod["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
        for term in terms:  # terms are ORed: every one must demand the allowlist label
            self.assertIn(
                {"key": "homelab.apj.dev/critical-stateful", "operator": "In", "values": ["true"]},
                term["matchExpressions"],
            )

    def test_resources_match_the_decision(self):
        m = re.fullmatch(r"requests (\S+)/(\S+), limits (\S+)/(\S+), pvc (\S+)", decision("resources"))
        self.assertTrue(m, decision("resources"))
        cpu_req, mem_req, cpu_lim, mem_lim, pvc = m.groups()
        self.assertEqual(self.c["resources"], {
            "requests": {"cpu": cpu_req, "memory": mem_req},
            "limits": {"cpu": cpu_lim, "memory": mem_lim},
        })
        (vct,) = self.sts["spec"]["volumeClaimTemplates"]
        self.assertEqual(vct["spec"]["resources"]["requests"]["storage"], pvc)

    def test_home_is_the_static_xfs_volume(self):
        # Never NFS (tetherd's SQLite) and never the ZFS-backed local-path: Tether's
        # `--workspace auto` clones files only on a filesystem that can. The class and its PV
        # are the platform's (deploy/PLATFORM-HANDOFF.md §xfs home volume).
        (vct,) = self.sts["spec"]["volumeClaimTemplates"]
        self.assertEqual(vct["metadata"]["name"], "home")
        self.assertEqual(vct["spec"]["storageClassName"], "agentbox-xfs")
        self.assertEqual(vct["spec"]["accessModes"], ["ReadWriteOnce"])
        self.assertEqual(self.mounts()["/home/agent"]["name"], "home")

    def test_home_stays_under_velero_skip_size(self):
        # volume-policy-local skips PVCs of 100Gi or more (docs/agentbox.md §9).
        (vct,) = self.sts["spec"]["volumeClaimTemplates"]
        size = vct["spec"]["resources"]["requests"]["storage"]
        self.assertRegex(size, r"^\d+Gi$")
        self.assertLess(int(size[:-2]), 100)

    def test_runs_unprivileged_as_uid_1000(self):
        psc = self.pod["securityContext"]
        self.assertIs(psc["runAsNonRoot"], True)
        self.assertEqual((psc["runAsUser"], psc["runAsGroup"], psc["fsGroup"]), (1000, 1000, 1000))
        self.assertEqual(psc["seccompProfile"], {"type": "RuntimeDefault"})
        csc = self.c["securityContext"]
        self.assertIs(csc["runAsNonRoot"], True)
        self.assertIs(csc["allowPrivilegeEscalation"], False)
        self.assertEqual(csc["capabilities"], {"drop": ["ALL"]})
        self.assertFalse(csc.get("privileged", False))
        self.assertEqual(csc["seccompProfile"], {"type": "RuntimeDefault"})
        for key in ("hostNetwork", "hostPID", "hostIPC"):
            self.assertFalse(self.pod.get(key, False), key)

    def test_root_filesystem_stays_writable_for_the_uv_cache(self):
        # The image's uv cache (/opt/uv/cache, README §jarvis-voice tests) is written on every
        # sync, in the container's own layer; a read-only root filesystem breaks every `uv sync`.
        self.assertIs(self.c["securityContext"]["readOnlyRootFilesystem"], False)

    def test_no_hostpath(self):
        for v in self.pod["volumes"]:
            self.assertNotIn("hostPath", v, v["name"])

    def test_no_api_token_by_default(self):
        self.assertIs(self.pod["automountServiceAccountToken"], False)
        self.assertNotIn("serviceAccountName", self.pod)
        for v in self.pod["volumes"]:
            for src in v.get("projected", {}).get("sources", []):
                self.assertNotIn("serviceAccountToken", src, v["name"])
        self.assertNotIn("KUBECONFIG", self.env())
        self.assertFalse(by_kind(self.objs, "ClusterRole"))
        self.assertFalse(by_kind(self.objs, "ClusterRoleBinding"))

    def test_grace_period_covers_the_entrypoint_stop(self):
        self.assertEqual(self.pod["terminationGracePeriodSeconds"], 120)
        stop = int(self.env().get("AGENTBOX_STOP_TIMEOUT", {"value": "100"})["value"])
        self.assertLess(stop, self.pod["terminationGracePeriodSeconds"])

    def test_pod_ip_from_the_downward_api(self):
        self.assertEqual(self.env()["POD_IP"]["valueFrom"], {"fieldRef": {"fieldPath": "status.podIP"}})

    def test_no_secret_reaches_the_environment(self):
        for e in self.c.get("env", []):
            self.assertNotIn("secretKeyRef", e.get("valueFrom", {}), e["name"])
        self.assertFalse(self.c.get("envFrom"))

    def test_each_env_name_once(self):
        # Server-side apply refuses a list-map with a duplicate key. homelab-gitops' base
        # had GOFLAGS twice, hidden there by the kubectl-readonly patch's merge.
        for c in [self.c] + self.pod.get("initContainers", []):
            names = [e["name"] for e in c.get("env", [])]
            self.assertEqual(len(names), len(set(names)), c["name"])
        self.assertEqual(self.env()["GOFLAGS"]["value"], "-mod=mod")

    def test_caches_are_off_the_pvc_and_out_of_backups(self):
        env = {k: v.get("value", "") for k, v in self.env().items()}
        cache = self.mounts()
        for var in ("GOCACHE", "GOMODCACHE", "npm_config_cache"):
            self.assertIn(var, env)
            self.assertFalse(env[var].startswith("/home/agent"), var)
            (mount,) = [m for p, m in cache.items() if env[var].startswith(p + "/")]
            self.assertIn("emptyDir", self.volumes()[mount["name"]])
        excludes = self.sts["spec"]["template"]["metadata"]["annotations"]["backup.velero.io/backup-volumes-excludes"]
        for name, vol in self.volumes().items():
            if "emptyDir" in vol:
                self.assertIn(name, excludes.split(","), name)

    def test_secret_copies_stay_in_memory(self):
        runtime = self.env()["AGENTBOX_RUNTIME_DIR"]["value"]
        (mount,) = [m for p, m in self.mounts().items() if runtime == p or runtime.startswith(p + "/")]
        self.assertEqual(self.volumes()[mount["name"]]["emptyDir"].get("medium"), "Memory")

    def test_only_port_7443(self):
        (svc,) = by_kind(self.objs, "Service")
        self.assertEqual(svc["metadata"]["name"], "agentbox")
        self.assertEqual(
            [(p["name"], p["port"], p.get("targetPort")) for p in svc["spec"]["ports"]],
            [("https", 7443, "https")],
        )
        self.assertEqual(svc["spec"]["selector"], self.sts["spec"]["selector"]["matchLabels"])
        self.assertEqual([(p["name"], p["containerPort"]) for p in self.c["ports"]], [("https", 7443)])

    def test_nothing_published(self):
        for kind in ("Ingress", "IngressRoute"):
            self.assertFalse(by_kind(self.objs, kind), kind)

    def test_nothing_published_on_the_platform(self):
        for path in ("apps/services/service-control/catalog.yaml", "apps/security/user-onboarding/spec/apps.yaml"):
            self.assertNotIn("agentbox", platform(path).read_text(), path)


class Secrets(unittest.TestCase):
    def setUp(self):
        _, self.objs = objects()
        self.sts = statefulset(self.objs)
        self.pod = self.sts["spec"]["template"]["spec"]
        (self.c,) = self.pod["containers"]
        self.items = {o["metadata"]["name"]: o for o in by_kind(self.objs, "OnePasswordItem")}

    def files(self):
        """mountPath/item path -> (volume, secret name) for every secret volume, in the
        main container or a sidecar (initContainers with restartPolicy Always)."""
        vols = {v["name"]: v for v in self.pod["volumes"]}
        out = {}
        mounts = [m for c in [self.c] + self.pod.get("initContainers", []) for m in c["volumeMounts"]]
        for m in mounts:
            v = vols.get(m["name"], {})  # "home" is the volumeClaimTemplate
            if "secret" not in v:
                continue
            for item in v["secret"]["items"]:
                out[f"{m['mountPath']}/{item['path']}"] = (v, v["secret"]["secretName"])
        return out

    def test_image_is_pulled_with_a_dockerconfigjson_item(self):
        self.assertIn({"name": PULL_ITEM}, self.pod["imagePullSecrets"])
        item = self.items[PULL_ITEM]
        self.assertEqual(item["type"], "kubernetes.io/dockerconfigjson")
        self.assertEqual(item["spec"]["itemPath"], f"vaults/HomeLab/items/{PULL_ITEM}")

    def test_one_onepassworditem_per_secret_in_homelab(self):
        self.assertEqual(set(self.items) - {PULL_ITEM}, set(SECRET_FILES.values()))
        for name, item in self.items.items():
            self.assertEqual(item["apiVersion"], "onepassword.com/v1")
            if name in ITEM_TITLES:
                self.assertEqual(item["spec"]["itemPath"], f"vaults/HomeLab/items/{ITEM_TITLES[name]}")
                continue
            self.assertTrue(name.startswith("agentbox"))
            self.assertRegex(item["spec"]["itemPath"], rf"^vaults/HomeLab/items/{re.escape(name)}$")

    def test_every_secret_is_a_file_where_the_entrypoint_looks(self):
        files = self.files()
        for path, item in SECRET_FILES.items():
            with self.subTest(path=path):
                self.assertIn(path, files)
                self.assertEqual(files[path][1], item)

    def test_modes_and_optionality(self):
        for path, (vol, name) in self.files().items():
            with self.subTest(path=path):
                self.assertIn(vol["secret"]["defaultMode"], (0o400, 0o600))
                self.assertIs(vol["secret"].get("optional", False), name in OPTIONAL_ITEMS)
        for m in self.c["volumeMounts"]:
            if m["mountPath"].startswith("/run/secrets/"):
                self.assertIs(m.get("readOnly"), True, m["mountPath"])

    def test_every_mounted_object_has_a_source(self):
        # A volume naming a ConfigMap or Secret that nothing creates leaves the pod in
        # ContainerCreating (FailedMount) for good. The sources are this kustomization's
        # ConfigMaps, Secrets and OnePasswordItems, plus the one reflected Secret.
        made = {o["metadata"]["name"] for o in self.objs
                if o["kind"] in ("ConfigMap", "Secret", "OnePasswordItem")} | {SERVER_SECRET}
        for v in self.pod["volumes"]:
            refs = [v["configMap"]["name"]] if "configMap" in v else []
            refs += [v["secret"]["secretName"]] if "secret" in v else []
            for src in v.get("projected", {}).get("sources", []):
                refs += [s["name"] for k, s in src.items() if k in ("configMap", "secret")]
            for ref in refs:
                with self.subTest(volume=v["name"], ref=ref):
                    self.assertIn(ref, made)

    def test_git_ssh_key_is_the_agentbox_ssh_item_and_optional(self):
        item = self.items["agentbox-git-ssh"]
        self.assertEqual(item["spec"]["itemPath"], "vaults/HomeLab/items/agentbox SSH")
        vol = {v["name"]: v for v in self.pod["volumes"]}["git-ssh"]["secret"]
        # 1Password's `private key` field is the Secret key `private-key`.
        self.assertEqual(vol["items"], [{"key": "private-key", "path": "key"}])
        self.assertIs(vol["optional"], True)
        # The entrypoint (>= 0.3.10) installs it into ~/.ssh; no env points git at it.
        env = {e["name"] for e in self.c["env"]}
        self.assertNotIn("GIT_SSH_COMMAND", env)

    def test_git_ssh_known_hosts_is_a_pinned_optional_configmap(self):
        cm = {o["metadata"]["name"]: o for o in by_kind(self.objs, "ConfigMap")}["agentbox-git-ssh-known-hosts"]
        lines = [l for l in cm["data"]["known_hosts"].splitlines() if l.strip() and not l.startswith("#")]
        self.assertTrue(lines)
        for l in lines:
            host, kind, blob = l.split()[:3]
            self.assertEqual(host, "git-ssh.apj.dev")
            self.assertTrue(kind.startswith(("ssh-", "ecdsa-")))
            self.assertNotIn("PRIVATE", l)
        vol = {v["name"]: v for v in self.pod["volumes"]}["git-ssh-known-hosts"]["configMap"]
        self.assertEqual(vol["name"], "agentbox-git-ssh-known-hosts")
        self.assertIs(vol["optional"], True)
        self.assertEqual(vol["items"], [{"key": "known_hosts", "path": "known_hosts"}])
        mounts = {m["mountPath"]: m for m in self.c["volumeMounts"]}
        m = mounts["/run/secrets/agentbox/git-ssh-known-hosts"]
        self.assertEqual(m["name"], "git-ssh-known-hosts")
        self.assertIs(m["readOnly"], True)

    def test_git_ssh_mounts_do_not_nest(self):
        # A mount inside another read-only volume's directory can't be created.
        paths = [m["mountPath"] for m in self.c["volumeMounts"]]
        for a in paths:
            for b in paths:
                if a != b:
                    self.assertFalse(b.startswith(a + "/"), (a, b))

    def test_suggestions_use_the_lab_proxy_and_agentboxs_own_key_file(self):
        env = {e["name"]: e for e in self.c["env"]}
        self.assertEqual(env["TETHER_SUGGEST_URL"]["value"], "https://litellm-proxy.lab.apj.dev")
        self.assertEqual(env["TETHER_LITELLM_URL"]["value"], "https://litellm-proxy.lab.apj.dev")
        self.assertEqual(env["TETHER_SUGGEST_MODEL"]["value"], "qwen3.8-flash-next")
        self.assertEqual(env["TETHER_SUGGEST_KEY_FILE"]["value"], SUGGEST_KEY)
        self.assertIn(SUGGEST_KEY, self.files())

    def test_jev_uses_the_lab_proxy_and_agentboxs_own_key_file(self):
        env = {e["name"]: e.get("value") for e in self.c["env"]}
        self.assertEqual(env["TETHER_JEV_URL"], "https://litellm-proxy.lab.apj.dev")
        self.assertEqual(env["TETHER_JEV_KEY_FILE"], SUGGEST_KEY)
        self.assertIn(SUGGEST_KEY, self.files())

    def test_tsf_is_on_with_merge_off(self):
        # tether docs/tsf.md, docs/agentbox.md §TSF. The code default of --tsf stays off;
        # only this deployment turns it on, and never --tsf-allow-merge.
        env = {e["name"]: e.get("value") for e in self.c["env"]}
        self.assertEqual(env["TETHER_TSF"], "1")
        self.assertNotIn("TETHER_TSF_ALLOW_MERGE", env)
        self.assertNotIn("TETHER_TSF_DEPLOY_CMD", env)
        self.assertEqual(env["TETHER_INGRESS_SECRET_FILE"], "/run/secrets/agentbox/tether-ingress/secret")
        self.assertIn(env["TETHER_INGRESS_SECRET_FILE"], self.files())
        self.assertEqual(env["TETHER_TSF_CLASSIFIER_URL"], "https://litellm-proxy.lab.apj.dev")
        self.assertEqual(env["TETHER_TSF_CLASSIFIER_MODEL"], "qwen3.8-flash-next")
        self.assertEqual(env["TETHER_TSF_CLASSIFIER_KEY_FILE"], SUGGEST_KEY)
        # The model needs ~25 s; tetherd's 15 s default rejected every event.
        self.assertEqual(env["TETHER_TSF_CLASSIFIER_TIMEOUT"], "60s")
        repos = dict(r.split("=", 1) for r in env["TETHER_TSF_REPOS"].split(","))
        for repo, path in repos.items():
            self.assertRegex(repo, r"^lordmuffin/[A-Za-z0-9._-]+$")
            self.assertEqual(path, "/home/agent/git/" + repo.split("/", 1)[1])
        self.assertIn("lordmuffin/tether", repos)
        argv = json.loads(env["TETHER_TSF_BUILD_CMD"])
        self.assertTrue(all(isinstance(a, str) for a in argv))
        self.assertEqual(argv[:2], ["sh", "-c"])
        self.assertEqual(argv[-1], "{prompt_file}")
        self.assertNotIn("{prompt_file}", argv[2])  # the file reaches sh as $1, never in its script
        self.assertNotIn("dangerously", argv[2])

    def test_tsf_replay_bench_is_on_in_a_throwaway_clone(self):
        # tether docs/tsf.md "The replay bench", homelab-gitops docs/agentbox.md §TSF. tetherd
        # refuses to start when the bench repo is also a --tsf-repos path, and when it has no
        # .git directory (CheckBenchRepo), so the path must be its own and the tsf-bench-init
        # init container (homelab-gitops tests/tdd/test_tsf_bench_init.py) must create it.
        # The tasks folder keeps its default (<state>/tsf-bench, on the home PVC).
        env = {e["name"]: e.get("value") for e in self.c["env"]}
        bench = env["TETHER_TSF_BENCH_REPO"]
        self.assertTrue(bench.startswith("/home/agent/git/"), bench)  # on the home volume
        repos = dict(r.split("=", 1) for r in env["TETHER_TSF_REPOS"].split(","))
        self.assertNotIn(bench, repos.values())
        self.assertNotIn("TETHER_TSF_BENCH_DIR", env)
        self.assertNotIn("TETHER_TSF_ALLOW_MERGE", env)
        # The init container clones into the same path, before the agentbox container starts.
        inits = {c["name"]: c for c in self.pod.get("initContainers", [])}
        init = inits["tsf-bench-init"]
        self.assertNotIn("restartPolicy", init)  # a regular init container, not a sidecar
        self.assertEqual({e["name"]: e.get("value") for e in init["env"]}["BENCH_DIR"], bench)

    def test_tsf_replay_bench_doc_names_the_init_container(self):
        section = platform("docs/agentbox.md").read_text().split("\n## TSF\n", 1)[1].split("\n## ", 1)[0]
        self.assertIn("TETHER_TSF_BENCH_REPO", section)
        self.assertIn("tsf-bench-init", section.split("replay bench", 1)[1])

    def test_arena_is_on_with_entrypoint_defaults(self):
        # tether docs/arena.md. agentbox >= 0.3.70's entrypoint creates the scratch repo
        # and registers `tetherd mcp`; the repo and the judge keep their defaults.
        env = {e["name"]: e.get("value") for e in self.c["env"]}
        self.assertEqual(env["TETHER_ARENA"], "true")
        self.assertNotIn("TETHER_ARENA_REPO", env)
        self.assertFalse([n for n in env if n.startswith("TETHER_ARENA_JUDGE")])

    def test_docs_list_every_item(self):
        text = platform("docs/agentbox.md").read_text()
        self.assertIn("## Secrets to create", text)
        section = text.split("## Secrets to create", 1)[1].split("\n## ", 1)[0]
        for name in self.items:
            self.assertIn(f"`{name}`", section)


# --- Tether federation: this tetherd is the hub, the PC's a satellite --------------------
# tether docs/federation.md. The satellite (andrew-gamingpc) hands its approvals to this
# tetherd through tether-app.apj.dev's /v1/federation/* (HMAC-signed, no forward-auth),
# holding a WebSocket to /v1/federation/stream open, and the phone answers them here.
SATELLITES = {"andrew-gamingpc": "agentbox-tether-satellite-andrew-gamingpc"}
SATELLITE_DIR = "/run/secrets/agentbox/tether-satellites"
DNS_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


class Federation(unittest.TestCase):
    def setUp(self):
        _, self.objs = objects()
        self.pod = statefulset(self.objs)["spec"]["template"]["spec"]
        (self.c,) = self.pod["containers"]
        self.env = {e["name"]: e for e in self.c["env"]}

    def satellites(self):
        out = {}
        for entry in self.env["TETHER_SATELLITES"]["value"].split(","):
            name, path = entry.split("=", 1)
            out[name] = path
        return out

    def test_one_satellite_per_item_at_its_own_path(self):
        sats = self.satellites()
        self.assertEqual(set(sats), set(SATELLITES))
        for name, path in sats.items():
            with self.subTest(name=name):
                self.assertRegex(name, DNS_LABEL)  # tetherd's --satellites name rule
                self.assertEqual(path, f"{SATELLITE_DIR}/{name}/secret")
                self.assertEqual(SECRET_FILES[path], SATELLITES[name])

    def test_hub_only_never_a_satellite_too(self):
        # tetherd's config.Validate refuses any hub setting with any satellite setting.
        for n in ("TETHER_HUB_URL", "TETHER_HUB_SECRET_FILE", "TETHER_SATELLITE_NAME",
                  "TETHER_HUB_HANDOFF_TIMEOUT"):
            self.assertNotIn(n, self.env)

    def test_secret_is_never_the_hmac_key(self):
        # tetherd refuses a satellite file that is the --hmac-secret-file.
        for path in self.satellites().values():
            self.assertNotEqual(SECRET_FILES[path], "agentbox-tether-hmac")

    def test_satellite_secret_is_optional(self):
        # A missing 1Password item must not take the hub down (#879's ContainerCreating,
        # #895's tetherd that refused to start): the entrypoint drops the satellite instead.
        vols = [v for v in self.pod["volumes"]
                if v.get("secret", {}).get("secretName") in SATELLITES.values()]
        self.assertEqual(len(vols), len(SATELLITES))
        for v in vols:
            self.assertIs(v["secret"]["optional"], True)
            self.assertEqual(v["secret"]["defaultMode"], 0o400)
            self.assertEqual([(i["key"], i["path"]) for i in v["secret"]["items"]], [("secret", "secret")])

    def test_satellite_reaches_the_hub_on_the_app_host(self):
        # /v1/federation/* is outside the access check and HMAC-signed, so it rides the
        # no-forward-auth host. forward-auth would 302 the satellite to Pocket ID.
        (ing,) = [d for d in docs(platform("apps/services/tether/ingress-app.yaml")) if d["kind"] == "Ingress"]
        (rule,) = ing["spec"]["rules"]
        self.assertEqual(rule["host"], "tether-app.apj.dev")
        (path,) = rule["http"]["paths"]
        self.assertEqual((path["path"], path["pathType"]), ("/", "Prefix"))
        self.assertEqual(path["backend"]["service"]["name"], "tetherd")
        mws = ing["metadata"]["annotations"]["traefik.ingress.kubernetes.io/router.middlewares"]
        self.assertEqual(mws, "tether-strip-forwarded-user@kubernetescrd,tether-tetherd-retry@kubernetescrd")

    def test_traefik_passes_the_long_lived_stream(self):
        # The stream is a WebSocket: HTTP/1.1 to the backend, or the upgrade fails.
        transports = {d["metadata"]["name"]: d
                      for d in docs(platform("apps/networking/traefik-tether-mtls/servers-transport.yaml"))}
        self.assertIs(transports["tether-proxy"]["spec"]["disableHTTP2"], True)
        # websecure closes an upgraded connection at readTimeout (tether docs/proxy.md
        # §Known limits) and the satellite reconnects at once; anything far shorter
        # would churn the stream. No writeTimeout/idleTimeout override: Traefik's
        # defaults don't cut an active WebSocket, and both ends ping every 25 s.
        (rel,) = [d for d in docs(platform("apps/networking/traefik/release.yaml")) if d["kind"] == "HelmRelease"]
        args = rel["spec"]["values"]["additionalArguments"]
        self.assertIn("--entryPoints.websecure.transport.respondingTimeouts.readTimeout=1h", args)
        for a in args:
            self.assertNotRegex(a, r"websecure\.transport\.respondingTimeouts\.(writeTimeout|idleTimeout)")
            self.assertNotRegex(a, r"websecure\.http\.middlewares")  # e.g. a buffering one

    def test_docs_describe_the_hub(self):
        text = platform("docs/agentbox.md").read_text()
        self.assertIn("\n## Federation\n", text)
        s = text.split("\n## Federation\n", 1)[1].split("\n## ", 1)[0]
        for needle in ("TETHER_SATELLITES", "andrew-gamingpc", "tether-app.apj.dev",
                       "/v1/federation/", "readTimeout", "dropped", "v0.3.6",
                       "agentbox-tether-satellite-andrew-gamingpc", "tether-proxy.md"):
            self.assertIn(needle, s)


class TetherProxyCa(unittest.TestCase):
    def setUp(self):
        _, self.objs = objects()
        self.sts = statefulset(self.objs)
        self.pod = self.sts["spec"]["template"]["spec"]
        (self.c,) = self.pod["containers"]

    def test_client_ca_is_the_reflected_server_secrets_ca_crt(self):
        # No pasted CA ConfigMap: only sshd's authorized key, the pinned host key, the
        # lifeos-user-push script and the tsf-bench-init script.
        cms = by_kind(self.objs, "ConfigMap")
        self.assertEqual([c["metadata"]["name"] for c in cms], ["agentbox-ssh-authorized-keys", "agentbox-git-ssh-known-hosts", "agentbox-lifeos-user-push", "agentbox-tsf-bench-init"], "no pasted CA ConfigMap")
        for cm in cms:
            self.assertNotIn("BEGIN CERTIFICATE", str(cm.get("data", {})))
        vols = {v["name"]: v for v in self.pod["volumes"]}
        (vol,) = [v for v in vols.values() if v.get("secret", {}).get("secretName") == SERVER_SECRET]
        (m,) = [m for m in self.c["volumeMounts"] if m["name"] == vol["name"]]
        ca = [i for i in vol["secret"]["items"] if i["key"] == "ca.crt"]
        self.assertEqual(len(ca), 1)
        env = {e["name"]: e.get("value") for e in self.c["env"]}
        self.assertEqual(env["TETHER_PROXY_CLIENT_CA"], f"{m['mountPath']}/{ca[0]['path']}")

    def test_the_ca_secret_is_never_referenced(self):
        for obj in self.objs + handoff_objects():
            if obj["kind"] == "Secret":
                self.assertNotEqual(obj["metadata"]["name"], "tether-proxy-ca")
        for v in self.pod["volumes"]:
            self.assertNotEqual(v.get("secret", {}).get("secretName"), "tether-proxy-ca", v["name"])
            self.assertNotEqual(v.get("secret", {}).get("secretName"), "tether-proxy-client-tls", v["name"])
            for src in v.get("projected", {}).get("sources", []):
                self.assertNotEqual(src.get("secret", {}).get("name"), "tether-proxy-ca")
        self.assertNotRegex(yaml.safe_dump_all(self.objs), r"secretKeyRef:\s*\n\s*key: \S+\s*\n\s*name: tether-proxy-ca")

    def test_nothing_here_reflects_into_agentbox(self):
        for path in (DEPLOY / "k8s").rglob("*.yaml"):
            self.assertNotIn("reflector.v1.k8s.emberstack.com", path.read_text(), path)

    def test_only_tetherd_server_tls_is_reflected_into_agentbox(self):
        pki = platform("apps/networking/traefik-tether-mtls/certificates.yaml")
        hits = []
        for path in (PLATFORM / "apps").rglob("*.yaml"):
            for line in path.read_text().splitlines():
                if "reflector.v1.k8s.emberstack.com" in line and "agentbox" in line:
                    hits.append((path, line.strip()))
        self.assertEqual({p for p, _ in hits}, {pki})
        self.assertEqual(len(hits), 2, hits)  # the allowed and auto namespace lists
        (cert,) = [d for d in yaml.safe_load_all(pki.read_text())
                   if d and d["kind"] == "Certificate" and "secretTemplate" in d["spec"]]
        self.assertEqual(cert["spec"]["secretName"], SERVER_SECRET)


class KubectlReadonly(unittest.TestCase):
    def test_the_base_leaves_it_out_and_the_k3s2_entries_deploy_it(self):
        kus = yaml.safe_load((BASE / "kustomization.yaml").read_text())
        self.assertNotIn("kubectl-readonly", " ".join(kus["resources"] + kus.get("components", [])))
        for entry in ("k3s2/live", "k3s2/lab"):
            (flux,) = docs(FLUX / entry / "agentbox.yaml")
            overlay = ROOT / flux["spec"]["path"]
            comps = yaml.safe_load((overlay / "kustomization.yaml").read_text())["components"]
            self.assertIn("../components/kubectl-readonly", comps, entry)
        # prod's API is not k3s2's: no reader there.
        comps = yaml.safe_load((PROD / "kustomization.yaml").read_text()).get("components", [])
        self.assertNotIn("../components/kubectl-readonly", comps)

    def test_read_only_and_never_secrets(self):
        # The ClusterRole is the platform's now; deploy/PLATFORM-HANDOFF.md carries it.
        objs = handoff_objects()
        (role,) = by_kind(objs, "ClusterRole")
        self.assertEqual(role["metadata"]["name"], "agentbox-reader")
        for rule in role["rules"]:
            self.assertTrue(set(rule["verbs"]) <= {"get", "list", "watch"}, rule)
            self.assertNotIn("*", rule["resources"], rule)
            self.assertNotIn("*", rule["apiGroups"], rule)
            self.assertNotIn("secrets", rule["resources"], rule)
            self.assertFalse({"pods/exec", "pods/attach", "pods/portforward"} & set(rule["resources"]), rule)
        (binding,) = by_kind(objs, "ClusterRoleBinding")
        self.assertEqual(binding["roleRef"]["name"], "agentbox-reader")
        self.assertEqual(binding["subjects"], [{"kind": "ServiceAccount", "name": "agentbox-reader", "namespace": "agentbox"}])
        (sa,) = docs(READER / "rbac.yaml")
        self.assertEqual((sa["kind"], sa["metadata"]["name"]), ("ServiceAccount", "agentbox-reader"))
        self.assertIs(sa["automountServiceAccountToken"], False)

    @needs_kustomize
    def test_token_only_at_its_own_path(self):
        for overlay in (LIVE, LAB):
            pod = statefulset(build(overlay))["spec"]["template"]["spec"]
            (c,) = pod["containers"]
            self.assertEqual(pod["serviceAccountName"], "agentbox-reader")
            self.assertIs(pod["automountServiceAccountToken"], False)
            vols = {v["name"]: v for v in pod["volumes"]}
            token_vols = [n for n, v in vols.items()
                          if any("serviceAccountToken" in s for s in v.get("projected", {}).get("sources", []))]
            self.assertEqual(len(token_vols), 1)
            (m,) = [m for m in c["volumeMounts"] if m["name"] == token_vols[0]]
            self.assertEqual(m["mountPath"], "/var/run/secrets/agentbox-reader")
            self.assertIs(m.get("readOnly"), True)
            env = {e["name"]: e.get("value") for e in c["env"]}
            self.assertEqual(env["KUBECONFIG"], "/var/run/secrets/agentbox-reader/kubeconfig")


class FluxWiring(unittest.TestCase):
    """The entry directories (homelab-gitops docs/flux-tenants.md §App repo layout)."""

    def test_leaf_kustomization(self):
        for entry, path in ENTRIES.items():
            with self.subTest(entry=entry):
                (flux,) = docs(FLUX / entry / "agentbox.yaml")
                self.assertEqual(flux["apiVersion"], "kustomize.toolkit.fluxcd.io/v1")
                self.assertEqual(flux["kind"], "Kustomization")
                # No namespace: the entry's targetNamespace sets it.
                self.assertEqual(flux["metadata"], {"name": "agentbox"})
                spec = flux["spec"]
                self.assertEqual(spec["serviceAccountName"], "flux-tenant")
                self.assertEqual(spec["path"], path)
                self.assertIs(spec["prune"], True)
                self.assertIs(spec["wait"], False)
                self.assertEqual(spec["timeout"], "5m0s")
                self.assertEqual(spec["sourceRef"], {"kind": "GitRepository", "name": "flux-tenant"})
                self.assertNotIn("dependsOn", spec)
                self.assertTrue((ROOT / path / "kustomization.yaml").is_file())

    def test_listed(self):
        for entry in ENTRIES:
            kus = yaml.safe_load((FLUX / entry / "kustomization.yaml").read_text())
            self.assertEqual(kus["resources"], ["agentbox.yaml"], entry)
        self.assertEqual(sorted(str(p.relative_to(FLUX).parent) for p in FLUX.rglob("kustomization.yaml")),
                         sorted([*ENTRIES, HUB_ENTRY, PC_ENTRY]))  # HubInstance and PcInstance below

    def test_one_name_in_both_k3s2_channels(self):
        # The stub moving k3s2 from live to lab then updates one Kustomization's path;
        # a different name would make the entry prune the old one and everything it applied.
        names = {docs(FLUX / e / "agentbox.yaml")[0]["metadata"]["name"] for e in ("k3s2/live", "k3s2/lab")}
        self.assertEqual(names, {"agentbox"})


def peer_ns(peer):
    return peer.get("namespaceSelector", {}).get("matchLabels", {}).get("kubernetes.io/metadata.name")


def ports(rule):
    return {(p["protocol"], p["port"]) for p in rule.get("ports", [])}


def egress_cidrs():
    """{cidr: port} for every `name(hosts)=cidr+cidr:port` entry in §Decisions egress-cidrs."""
    out = {}
    for entry in decision("egress-cidrs").split(", "):
        m = re.fullmatch(r"[\w.+-]+(?:\([^)]*\))?=([\d./+]+):(\d+)", entry)
        if m and "(optional)" not in entry:
            for cidr in m.group(1).split("+"):
                out[cidr] = int(m.group(2))
    return out


class Containment(unittest.TestCase):
    def setUp(self):
        _, objs = objects()
        self.pols = {p["metadata"]["name"]: p for p in by_kind(objs, "NetworkPolicy")}

    def agentbox_rules(self, direction):
        out = []
        for p in self.pols.values():
            sel = p["spec"]["podSelector"]
            if sel in ({}, {"matchLabels": {"app": "agentbox"}}):
                out += p["spec"].get(direction, [])
        return out

    def test_all_in_the_agentbox_namespace(self):
        self.assertTrue(self.pols)
        for p in self.pols.values():
            self.assertEqual(p["metadata"]["namespace"], "agentbox")
            self.assertEqual(p["apiVersion"], "networking.k8s.io/v1")

    def test_default_deny_both_ways(self):
        deny = self.pols["default-deny"]["spec"]
        self.assertEqual(deny, {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]})

    def test_dns_to_coredns_only(self):
        dns = self.pols["allow-dns"]["spec"]
        (rule,) = dns["egress"]
        (peer,) = rule["to"]
        self.assertEqual(peer_ns(peer), "kube-system")
        self.assertEqual(peer["podSelector"], {"matchLabels": {"k8s-app": "kube-dns"}})
        self.assertEqual(ports(rule), {("UDP", 53), ("TCP", 53)})

    def test_every_decided_cidr_and_nothing_else(self):
        want = egress_cidrs()
        self.assertIn("160.79.104.0/23", want)
        got = {}
        for rule in self.agentbox_rules("egress"):
            for peer in rule["to"]:
                if "ipBlock" in peer:
                    self.assertNotIn("except", peer["ipBlock"])
                    for proto, port in ports(rule):
                        self.assertEqual(proto, "TCP")
                        got[peer["ipBlock"]["cidr"]] = port
        self.assertEqual(got, want)

    def test_google_apis_for_gemini_cli(self):
        # 142.250.0.0/15 (Go modules) does not hold these hosts: they sit in 172.217/16,
        # 173.194/16 and 192.178/15. IPv4 only: the policy names no IPv6 block.
        want = {"172.217.0.0/16": 443, "173.194.0.0/16": 443, "192.178.0.0/15": 443}
        got = egress_cidrs()
        for cidr, port in want.items():
            self.assertEqual(got.get(cidr), port)
        self.assertIn("accounts.google.com", decision("egress-cidrs"))

    def test_in_cluster_backends_by_selector_and_target_port(self):
        # kube-router matches after DNAT: backend pod and target port, not the Service.
        want = {
            ("traefik", None, 8443),
            ("traefik", None, 8444),
            ("forgejo", None, 2222),
            ("observability", (("app.kubernetes.io/component", "gateway"), ("app.kubernetes.io/name", "loki")), 8080),
        }
        got = set()
        for rule in self.agentbox_rules("egress"):
            for peer in rule["to"]:
                ns = peer_ns(peer)
                if ns is None or ns == "kube-system":
                    continue
                labels = peer.get("podSelector", {}).get("matchLabels")
                key = tuple(sorted(labels.items())) if labels else None
                for _, port in ports(rule):
                    got.add((ns, key, port))
        self.assertEqual(got, want)

    def test_no_lan_and_no_apiserver_in_the_base(self):
        for rule in self.agentbox_rules("egress"):
            for peer in rule["to"]:
                cidr = peer.get("ipBlock", {}).get("cidr", "")
                self.assertFalse(cidr.startswith(("10.", "192.168.", "172.16.", "0.0.0.0")), cidr)
            self.assertNotIn(("TCP", 6443), ports(rule))
            self.assertTrue(rule.get("ports"), "every egress rule names its ports")

    def test_ingress_7443_from_traefik_only(self):
        rules = self.agentbox_rules("ingress")
        self.assertEqual(len(rules), 1)
        (rule,) = rules
        self.assertEqual([peer_ns(p) for p in rule["from"]], ["traefik"])
        self.assertEqual(ports(rule), {("TCP", 7443)})

    def test_header_names_each_cidr_its_host_date_and_drift(self):
        text = (BASE / "networkpolicy.yaml").read_text()
        header = text.split("apiVersion:", 1)[0]
        for host in ("api.anthropic.com", "proxy.golang.org", "sum.golang.org", "registry.npmjs.org",
                     "git.apj.dev", "git-ssh.apj.dev", "oauth2.googleapis.com", "accounts.google.com",
                     "www.googleapis.com", "cloudcode-pa.googleapis.com", "generativelanguage.googleapis.com"):
            self.assertIn(host, header)
        self.assertIn("2026-11-08", header)
        self.assertIn("2026-11-16", header)
        self.assertIn("drift", header.lower())
        self.assertIn("dig", header)
        for cidr in egress_cidrs():
            self.assertIn(cidr, header)

    def test_listed_in_the_kustomization(self):
        kus = yaml.safe_load((BASE / "kustomization.yaml").read_text())
        for f in ("networkpolicy.yaml", "pdb.yaml"):
            self.assertIn(f, kus["resources"])
        # The PriorityClass is cluster-scoped: the platform's (Resilience).
        self.assertNotIn("priorityclass.yaml", kus["resources"])


@needs_kustomize
class ContainmentKubectlOverlay(unittest.TestCase):
    def test_apiserver_egress_only_with_the_overlay(self):
        servers = [c.split("/")[0] for c in decision("egress-cidrs").split("kube-apiserver(optional)=")[1]
                   .split(":")[0].split(",")]
        want = {"192.168.10." + s.rsplit(".", 1)[-1] + "/32" for s in servers}
        for overlay in (LIVE, LAB):
            pols = by_kind(build(overlay), "NetworkPolicy")
            api = [p for p in pols if p["metadata"]["name"] == "agentbox-apiserver"]
            self.assertEqual(len(api), 1)
            spec = api[0]["spec"]
            self.assertEqual(spec["podSelector"], {"matchLabels": {"app": "agentbox"}})
            (rule,) = spec["egress"]
            self.assertEqual({p["ipBlock"]["cidr"] for p in rule["to"]}, want)
            self.assertEqual(ports(rule), {("TCP", 6443)})
        for path in (BASE, PROD):
            self.assertFalse([p for p in by_kind(build(path), "NetworkPolicy") if p["metadata"]["name"] == "agentbox-apiserver"])


class Resilience(unittest.TestCase):
    def setUp(self):
        _, self.objs = objects()

    def test_pdb_blocks_every_eviction(self):
        (pdb,) = by_kind(self.objs, "PodDisruptionBudget")
        self.assertEqual(pdb["metadata"]["name"], "agentbox")
        self.assertEqual(pdb["spec"], {"maxUnavailable": 0, "selector": {"matchLabels": {"app": "agentbox"}}})

    def test_pdb_header_explains_the_drain_and_the_reboot_script(self):
        header = (BASE / "pdb.yaml").read_text().split("apiVersion:", 1)[0]
        for words in ("kubectl drain", "rolling-reboot.sh", "120", "SKIP_DRAIN", "scale"):
            self.assertIn(words, header)

    def test_priorityclass_above_default_below_system_and_never_preempts(self):
        (pc,) = by_kind(handoff_objects(), "PriorityClass")
        self.assertEqual(pc["metadata"]["name"], "agentbox")
        self.assertGreater(pc["value"], 0)
        self.assertLess(pc["value"], 1_000_000_000)
        self.assertEqual(pc["preemptionPolicy"], "Never")
        self.assertIs(pc["globalDefault"], False)
        self.assertEqual(statefulset(self.objs)["spec"]["template"]["spec"]["priorityClassName"], "agentbox")

    def test_priorityclass_stays_cluster_scoped(self):
        (pc,) = by_kind(handoff_objects(), "PriorityClass")
        self.assertNotIn("namespace", pc["metadata"])
        self.assertFalse(by_kind(self.objs, "PriorityClass"))


def alert_routing():
    """homelab-gitops tests/tdd/test_velero_alert_routing.py, loaded by path (both repos
    call their test package `tests`)."""
    path = platform("tests/tdd/test_velero_alert_routing.py")
    spec = importlib.util.spec_from_file_location("homelab_velero_alert_routing", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Alerts(unittest.TestCase):
    def setUp(self):
        (self.rule_obj,) = docs(ALERTS / "rules.yaml")
        self.rules = {r["alert"]: r for g in self.rule_obj["spec"]["groups"] for r in g["rules"]}

    def test_picked_up_by_prometheus(self):
        self.assertEqual(self.rule_obj["kind"], "PrometheusRule")
        # The overlay's namespace (agentbox), no longer observability.
        self.assertNotIn("namespace", self.rule_obj["metadata"])
        self.assertEqual(self.rule_obj["metadata"]["labels"], {"release": "kube-prometheus-stack"})
        self.assertEqual(yaml.safe_load((ALERTS / "kustomization.yaml").read_text())["resources"], ["rules.yaml"])

    def test_prometheus_reads_rules_from_every_namespace(self):
        # The chart's default: any namespace, by the release label. Narrowing either
        # selector would silently drop this rule now that it lives in agentbox.
        text = platform("apps/observability/kube-prometheus-stack/release.yaml").read_text()
        self.assertNotIn("ruleNamespaceSelector", text)
        self.assertNotIn("ruleSelectorNilUsesHelmValues: false", text)

    def test_restarting(self):
        expr = " ".join(self.rules["AgentboxRestarting"]["expr"].split())
        self.assertIn('increase(kube_pod_container_status_restarts_total{namespace="agentbox"}[1h]) > 2', expr)

    def test_volume_filling_is_the_node_disk(self):
        rule = self.rules["AgentboxVolumeFilling"]
        expr = " ".join(rule["expr"].split())
        self.assertIn("kubelet_volume_stats_", expr)
        self.assertIn('namespace="agentbox"', expr)
        self.assertIn('persistentvolumeclaim="home-agentbox-0"', expr)
        self.assertIn("0.8", expr)
        # local-path reports the node's rootfs, not the claim (docs/agentbox.md §10).
        self.assertIn("node disk", rule["annotations"]["summary"])

    def test_reach_a_person(self):
        mod = alert_routing()
        route = mod.alertmanager_route()
        for name, rule in self.rules.items():
            self.assertIn(rule["labels"]["severity"], {"warning", "critical"}, name)
            self.assertIn("ntfy", mod.receivers_for(rule["labels"], route), name)
            self.assertIn("description", rule["annotations"], name)

    def test_on_k3s2_only(self):
        # Was a leaf Flux Kustomization dependsOn observability-kube-prometheus-stack. A
        # tenant can't depend on a platform object; the CRD is there on k3s2, and prod
        # has none, so only the k3s2 overlays take the component.
        for overlay, want in ((LIVE, True), (LAB, True), (PROD, False)):
            comps = yaml.safe_load((overlay / "kustomization.yaml").read_text()).get("components", [])
            self.assertIs("../components/alerts" in comps, want, overlay)


# --- herdr machine: sshd for the PC's herdr (docs/agentbox.md §herdr machine) -------------
# tests/test_sshd_config.py pins sshd_config itself (and runs `sshd -T`); these pin how
# the workload and the RBAC use it. The values the workload depends on, as that file sets them:
SSHD = {"port": "2222", "listenaddress": "127.0.0.1",
        "authorizedkeysfile": "/etc/agentbox/ssh/authorized_keys"}
SSH_PC = "agentbox-ssh-pc"
SSH_PC_TOKEN = "agentbox-ssh-pc-token"
SSH_KEYS_CM = "agentbox-ssh-authorized-keys"
KEY_TYPES = ("ssh-ed25519 ", "ssh-rsa ", "ecdsa-sha2-nistp256 ", "ecdsa-sha2-nistp384 ",
             "ecdsa-sha2-nistp521 ", "sk-ssh-ed25519@openssh.com ")


def sshd_directive(name):
    return SSHD[name.lower()]


class SshdWorkload(unittest.TestCase):
    def setUp(self):
        _, self.objs = objects()
        self.sts = statefulset(self.objs)
        self.pod = self.sts["spec"]["template"]["spec"]
        (self.c,) = self.pod["containers"]

    def test_sshd_values_match_sshd_config(self):
        conf = {}
        for line in (ROOT / "sshd_config").read_text().splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2 and not line.lstrip().startswith("#"):
                conf.setdefault(parts[0].lower(), parts[1].strip())
        for k, v in SSHD.items():
            self.assertEqual(conf.get(k), v, k)

    def test_listens_on_loopback_and_nothing_publishes_it(self):
        self.assertEqual(sshd_directive("ListenAddress"), "127.0.0.1")
        port = int(sshd_directive("Port"))
        self.assertNotIn(port, [p["containerPort"] for p in self.c.get("ports", [])])
        for svc in by_kind(self.objs, "Service"):
            self.assertEqual(svc["spec"].get("type", "ClusterIP"), "ClusterIP", svc["metadata"]["name"])
            for p in svc["spec"]["ports"]:
                self.assertNotIn(port, (p["port"], p.get("targetPort")), svc["metadata"]["name"])
        for kind in ("Ingress", "IngressRoute", "IngressRouteTCP", "Gateway", "TCPRoute"):
            self.assertFalse(by_kind(self.objs, kind), kind)

    def test_no_network_policy_admits_it(self):
        port = int(sshd_directive("Port"))
        for pol in by_kind(self.objs, "NetworkPolicy"):
            for rule in pol["spec"].get("ingress", []):
                self.assertNotIn(("TCP", port), ports(rule), pol["metadata"]["name"])

    def test_authorized_keys_come_from_the_configmap_read_only(self):
        mount_dir, name = sshd_directive("AuthorizedKeysFile").rsplit("/", 1)
        (m,) = [m for m in self.c["volumeMounts"] if m["mountPath"] == mount_dir]
        self.assertIs(m.get("readOnly"), True)
        # A directory mount: a subPath mount never sees a ConfigMap update.
        self.assertNotIn("subPath", m)
        vol = {v["name"]: v for v in self.pod["volumes"]}[m["name"]]
        self.assertEqual(vol["configMap"]["name"], SSH_KEYS_CM)
        self.assertEqual(vol["configMap"]["items"], [{"key": "authorized_keys", "path": name}])

    def test_configmap_holds_one_public_key_at_most(self):
        (cm,) = [o for o in by_kind(self.objs, "ConfigMap") if o["metadata"]["name"] == SSH_KEYS_CM]
        self.assertEqual(set(cm["data"]), {"authorized_keys"})
        text = cm["data"]["authorized_keys"]
        self.assertNotIn("PRIVATE KEY", text)
        keys = [l for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#")]
        self.assertLessEqual(len(keys), 1, "sshd accepts only andrew-gamingpc's key")
        for line in keys:
            # Key type first: no options (from=, command=, permitopen=, ...).
            self.assertTrue(line.startswith(KEY_TYPES), line)


class SshPcRbac(unittest.TestCase):
    """The PC's token may port-forward to agentbox-0 and do nothing else."""

    def setUp(self):
        _, self.objs = objects()

    def named(self, kind, name, objs=None):
        (o,) = [o for o in by_kind(self.objs if objs is None else objs, kind) if o["metadata"]["name"] == name]
        return o

    def test_role_is_get_the_pod_and_portforward_it_by_name_only(self):
        role = self.named("Role", SSH_PC)
        self.assertEqual(role["metadata"]["namespace"], "agentbox")
        rules = sorted((tuple(r["apiGroups"]), tuple(r["resources"]), tuple(r["resourceNames"]), tuple(r["verbs"]))
                       for r in role["rules"])
        self.assertEqual(rules, [
            (("",), ("pods",), ("agentbox-0",), ("get",)),
            (("",), ("pods/portforward",), ("agentbox-0",), ("create",)),
        ])

    def test_no_role_here_grants_exec_attach_secrets_or_wildcards(self):
        for role in by_kind(self.objs, "Role"):
            for rule in role["rules"]:
                self.assertFalse({"pods/exec", "pods/attach", "secrets", "*"} & set(rule["resources"]), rule)
                self.assertNotIn("*", rule["verbs"], rule)
                self.assertNotIn("*", rule["apiGroups"], rule)
        self.assertFalse(by_kind(self.objs, "ClusterRole") or by_kind(self.objs, "ClusterRoleBinding"))

    def test_binding_is_the_role_to_the_service_account(self):
        rb = self.named("RoleBinding", SSH_PC)
        self.assertEqual(rb["roleRef"], {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": SSH_PC})
        self.assertEqual(rb["subjects"], [{"kind": "ServiceAccount", "name": SSH_PC, "namespace": "agentbox"}])

    def test_service_account_mounts_no_token_and_no_pod_uses_it(self):
        self.assertIs(self.named("ServiceAccount", SSH_PC).get("automountServiceAccountToken"), False)
        pod = statefulset(self.objs)["spec"]["template"]["spec"]
        self.assertNotEqual(pod.get("serviceAccountName"), SSH_PC)

    def test_token_secret_is_an_empty_request(self):
        # The platform's now (a tenant carries no Secret): deploy/PLATFORM-HANDOFF.md.
        self.assertFalse(by_kind(self.objs, "Secret"))
        tok = self.named("Secret", SSH_PC_TOKEN, handoff_objects())
        self.assertEqual(tok["type"], "kubernetes.io/service-account-token")
        self.assertEqual(tok["metadata"]["annotations"]["kubernetes.io/service-account.name"], SSH_PC)
        self.assertNotIn("data", tok)
        self.assertNotIn("stringData", tok)

    def test_the_pods_own_reader_overlay_cannot_read_the_token(self):
        (role,) = by_kind(handoff_objects(), "ClusterRole")
        for rule in role["rules"]:
            self.assertNotIn("secrets", rule["resources"])

    def test_proxy_port_forwards_to_sshds_port_and_never_execs(self):
        text = platform("scripts/agentbox_ssh_proxy/proxy.py").read_text()
        self.assertIn('"port-forward", "--address", "127.0.0.1"', text)
        self.assertIn(f'default={sshd_directive("Port")}', text)
        self.assertNotIn('"exec"', text)


class ProdKubeconfigHome(unittest.TestCase):
    """From homelab-gitops test_agentbox_prod_kubeconfig.py: the export writes onto
    agentbox-0's home volume, wherever this repo mounts it."""

    def test_targets_agentbox_0s_home_volume(self):
        export = platform("scripts/prod-bootstrap/export-agentbox-kubeconfig.sh").read_text()
        dest = re.search(r'^DEST="\$\{DEST:-(.+)\}"', export, re.M).group(1)
        _, objs = objects()
        c = statefulset(objs)["spec"]["template"]["spec"]["containers"][0]
        home = next(m["mountPath"] for m in c["volumeMounts"] if m["name"] == "home")
        self.assertEqual(dest, f"{home}/.kube/prod-k3s")
        self.assertIn("-n agentbox exec -i agentbox-0 -c agentbox -- ", export)


# --- New with the move ---------------------------------------------------------------------

def keyed(objs):
    return {(o["kind"], o["metadata"]["name"]): o for o in objs}


PLATFORM_KEPT = {("Namespace", "agentbox"), ("PriorityClass", "agentbox"),
                 ("ClusterRole", "agentbox-reader"), ("ClusterRoleBinding", "agentbox-reader"),
                 ("Secret", "agentbox-ssh-pc-token")}


@needs_kustomize
class RenderParity(unittest.TestCase):
    """deploy/k8s/agentbox renders what homelab-gitops services-agentbox applies today,
    object for object, so the swap adopts the running objects instead of replacing them."""

    def test_live_overlay_equals_todays_render(self):
        old_dir = platform("apps/services/agentbox-kubectl-readonly")
        if not old_dir.is_dir():
            self.skipTest("homelab-gitops no longer holds apps/services/agentbox (swapped)")
        old = keyed(build(old_dir))
        for key, rule in keyed(build(platform("apps/observability/agentbox-alerts"))).items():
            rule["metadata"]["namespace"] = NAMESPACE  # the one move
            old[key] = rule
        self.assertEqual({k for k in old if k[0] in {"Namespace", "PriorityClass", "ClusterRole",
                                                     "ClusterRoleBinding", "Secret"}}, PLATFORM_KEPT)
        handed = keyed(handoff_objects())
        for key in PLATFORM_KEPT:
            want = old.pop(key)
            if key[0] != "Namespace":  # the stub makes the Namespace, with labels of its own
                want = {k: v for k, v in want.items()}
                got = dict(handed[key])
                if "metadata" in got and "namespace" not in got["metadata"] and "namespace" in want["metadata"]:
                    got["metadata"] = dict(got["metadata"], namespace=want["metadata"]["namespace"])
                self.assertEqual(got, want, key)
        new = keyed(build(LIVE))
        # Tenant-ahead: env this repo wires that homelab-gitops' copy does not carry yet, so
        # it only reaches the cluster at the swap. Each entry is a deliberate delta, not drift;
        # drop it from here once the pinned homelab-gitops holds it (or after the swap).
        ahead = {"TETHER_JEV_URL", "TETHER_JEV_KEY_FILE"}  # 377dd64, Jev on the lab litellm-proxy
        c = statefulset(list(new.values()))["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual({e["name"] for e in c["env"]} & ahead, ahead)  # still wired here
        c["env"] = [e for e in c["env"] if e["name"] not in ahead]
        # Tenant-ahead, storage: the home claim's class. homelab-gitops moves it from
        # local-path to agentbox-xfs at the xfs cutover (its docs/agentbox-xfs-home-runbook.md,
        # PR 1134) and adds the cluster-scoped StorageClass and PV beside it. While the pinned
        # homelab-gitops still says local-path, compare against that. A SHA bump past the
        # cutover turns this off by itself, and then also needs the two objects in
        # PLATFORM_KEPT and the handoff (PLATFORM-HANDOFF.md §xfs home volume).
        (old_vct,) = statefulset(list(old.values()))["spec"]["volumeClaimTemplates"]
        (new_vct,) = statefulset(list(new.values()))["spec"]["volumeClaimTemplates"]
        self.assertEqual(new_vct["spec"]["storageClassName"], "agentbox-xfs")  # still wired here
        if old_vct["spec"]["storageClassName"] == "local-path":
            new_vct["spec"]["storageClassName"] = "local-path"
        self.assertEqual(set(new), set(old))
        for key in old:
            self.assertEqual(new[key], old[key], key)


@needs_kustomize
class Overlays(unittest.TestCase):
    def setUp(self):
        self.live, self.lab, self.prod = (build(p) for p in (LIVE, LAB, PROD))

    def sts(self, objs):
        return statefulset(objs)

    def test_lab_is_live_with_the_lab_image(self):
        # Same instance and objects; only the image component differs.
        live, lab = keyed(self.live), keyed(self.lab)
        self.assertEqual(set(live), set(lab))
        for key in live:
            if key != ("StatefulSet", "agentbox"):
                self.assertEqual(live[key], lab[key], key)
        a, b = (yaml.safe_dump(self.sts(x)) for x in (self.live, self.lab))
        strip = lambda s: re.sub(rf"image: {re.escape(IMAGE)}:\S+", "image: X", s)
        self.assertEqual(strip(a), strip(b))

    def test_the_statefulset_identity_is_the_same_everywhere(self):
        # Names, selectors, serviceName and the claim's name are what the swap (and a
        # restore between clusters) depends on.
        ref = self.sts(self.live)
        for objs in (self.lab, self.prod):
            s = self.sts(objs)
            self.assertEqual(s["metadata"]["name"], "agentbox")
            self.assertEqual(s["metadata"]["namespace"], NAMESPACE)
            self.assertEqual(s["spec"]["selector"], ref["spec"]["selector"])
            self.assertEqual(s["spec"]["serviceName"], ref["spec"]["serviceName"])
            self.assertEqual(s["spec"]["replicas"], 1)
            self.assertEqual([v["metadata"]["name"] for v in s["spec"]["volumeClaimTemplates"]], ["home"])
            self.assertEqual(s["spec"]["template"]["metadata"]["labels"], ref["spec"]["template"]["metadata"]["labels"])

    def test_every_namespaced_object_in_agentbox_and_nothing_cluster_scoped(self):
        for objs in (self.live, self.lab, self.prod):
            for o in objs:
                self.assertEqual(o["metadata"].get("namespace"), NAMESPACE, (o["kind"], o["metadata"]["name"]))
                self.assertNotIn(o["kind"], {"Namespace", "PriorityClass", "ClusterRole",
                                             "ClusterRoleBinding", "Secret"})

    def test_each_env_name_once_in_every_render(self):
        for objs in (self.live, self.lab, self.prod):
            pod = self.sts(objs)["spec"]["template"]["spec"]
            for c in pod["containers"] + pod.get("initContainers", []):
                names = [e["name"] for e in c.get("env", [])]
                self.assertEqual(len(names), len(set(names)), c["name"])


@needs_kustomize
class Prod(unittest.TestCase):
    def setUp(self):
        self.objs = build(PROD)
        self.sts = statefulset(self.objs)
        self.pod = self.sts["spec"]["template"]["spec"]

    def test_waits_for_a_node_s1_labels(self):
        # cpx21 nodes can't hold 8Gi/14Gi; no prod node carries this label until S1.
        self.assertEqual(self.pod["nodeSelector"], {"homelab.apj.dev/agentbox": "true"})
        self.assertNotIn("affinity", self.pod)

    def test_resources_are_k3s2s(self):
        (c,) = self.pod["containers"]
        self.assertEqual(c["resources"], {"requests": {"cpu": "500m", "memory": "8Gi"},
                                          "limits": {"cpu": "4", "memory": "14Gi"}})

    def test_home_on_hcloud_volumes(self):
        (vct,) = self.sts["spec"]["volumeClaimTemplates"]
        self.assertEqual(vct["metadata"]["name"], "home")
        self.assertEqual(vct["spec"]["storageClassName"], "hcloud-volumes")
        self.assertEqual(vct["spec"]["accessModes"], ["ReadWriteOnce"])
        self.assertEqual(vct["spec"]["resources"]["requests"]["storage"], "80Gi")

    def test_egress_anywhere_but_the_metadata_ip(self):
        pols = keyed(by_kind(self.objs, "NetworkPolicy"))
        egress = pols[("NetworkPolicy", "agentbox-egress")]["spec"]
        self.assertEqual(egress["podSelector"], {"matchLabels": {"app": "agentbox"}})
        self.assertEqual(egress["egress"], [{"to": [{"ipBlock": {"cidr": "0.0.0.0/0",
                                                                  "except": ["169.254.169.254/32"]}}]}])
        # default-deny, DNS and the 7443 ingress stay as on k3s2.
        live = keyed(by_kind(build(LIVE), "NetworkPolicy"))
        for name in ("default-deny", "allow-dns", "agentbox-ingress"):
            self.assertEqual(pols[("NetworkPolicy", name)], live[("NetworkPolicy", name)], name)
        self.assertNotIn(("NetworkPolicy", "agentbox-apiserver"), pols)

    def test_no_alerts_and_no_reader(self):
        kinds = {o["kind"] for o in self.objs}
        self.assertNotIn("PrometheusRule", kinds)
        names = {o["metadata"]["name"] for o in self.objs}
        self.assertFalse({"agentbox-reader", "agentbox-reader-kubeconfig"} & names)

    def test_the_handoff_says_it_cannot_schedule_yet(self):
        text = HANDOFF.read_text()
        self.assertIn("cannot schedule until stream S1", text)
        self.assertIn("homelab.apj.dev/agentbox", text)
        self.assertIn("cannot schedule yet", (PROD / "values.yaml").read_text().lower())


HUB = DEPLOY / "k8s/agentbox-hub"
HUB_NAMESPACE = "agentbox-hub"
HUB_ENTRY = "k3s2/hub"
# Every 1Password item the hub instance reads, field and whether its volume is optional.
HUB_ITEMS = {
    "agentbox-tether-hmac": ("agentbox-hub-tether-hmac", False),
    "agentbox-tether-hub-secret": ("agentbox-hub-tether-hub-secret", True),
    "agentbox-registry-pull": ("agentbox-hub-registry-pull", None),  # imagePullSecret, not a volume
    "agentbox-forgejo-token": ("agentbox-hub-forgejo-token", False),
    "agentbox-git-ssh": ("agentbox-hub-git-ssh", True),
    "agentbox-anthropic-api-key": ("agentbox-hub-anthropic-api-key", True),
    "agentbox-lifeos-user-readonly": ("lifeos-user-readonly-deploy-key", True),
    "agentbox-lifeos-user-push": ("agentbox-lifeos-user-push", True),
}
# The one item without the agentbox-hub- prefix: homelab-gitops docs/lifeos-user-backup.md
# names it. Read-only, and the live render does not use it.
HUB_UNPREFIXED_ITEMS = {"lifeos-user-readonly-deploy-key"}
# The one item shared with agentbox-0, on purpose: the hourly backup of Andrew's LifeOS files moves
# here with its write key. agentbox-0 must have stopped pushing before the release that carries this.
HUB_MOVED_ITEMS = {"agentbox-lifeos-user-push"}
# Everything the live pod has and the hub instance does not, with the reason. An agent session
# must find the same setup on both machines, so what is NOT here may not be missing or off
# there: either give agentbox-hub the setting too, or add it here and to deploy/README.md
# §Hub instance ("Left out on purpose").
HUB_WITHOUT = {
    "env": {
        **dict.fromkeys(("TETHER_PROXY_CERT", "TETHER_PROXY_KEY", "TETHER_PROXY_CLIENT_CA", "POD_IP"), "no listener"),
        **dict.fromkeys(("TETHER_TENANCY", "TETHER_SATELLITES", "TETHER_ALLOWED_USERS", "TETHER_WEBPUSH_KEY",
                         "TETHER_APP_OIDC_ISSUER", "TETHER_APP_OIDC_CLIENT_ID", "TETHER_APP_SESSION_KEY_FILE"),
                        "only a hub has these"),
        **dict.fromkeys(("TETHER_SUGGEST_URL", "TETHER_SUGGEST_MODEL", "TETHER_SUGGEST_KEY_FILE",
                         "TETHER_JEV_URL", "TETHER_JEV_KEY_FILE"), "features of the tetherd that serves the PWA"),
        **dict.fromkeys(("TETHER_INGRESS_SECRET_FILE", "TETHER_TSF_CLASSIFIER_KEY_FILE", "TETHER_TSF_BENCH_REPO"),
                        "only the box that takes the tickets has these (components/factory-on)"),
        "TETHER_ARENA": "the arena",
        "KUBECONFIG": "read-only kubectl",
    },
    "off": {
        "AGENTBOX_SSHD": "sshd",
        "AGENTBOX_NETBIRD": "NetBird",
        "AGENTBOX_LIFEOS": "LifeOS's background jobs stay off (Andrew, 2026-12-23); LifeOS itself is installed",
        "TETHER_TSF": "the factory is built in, and on in one box only (FactoryInOneBox)",
    },
    # Set on both, to another value.
    "changed": {
        "TETHER_WEBPUSH_SUBJECT": "the hub's own address",
        **dict.fromkeys(("TETHER_TSF_CLASSIFIER_MODEL", "TETHER_TSF_CLASSIFIER_TIMEOUT", "TETHER_TSF_REPOS",
                         "TETHER_TSF_BUILD_CMD"), "as agentbox-0 has them today; this repo's base is older"),
    },
    "mounts": {
        "/run/secrets/agentbox/tetherd-server": "no listener",
        **dict.fromkeys(("/run/secrets/agentbox/tether-vapid", "/run/secrets/agentbox/tether-app-session",
                         "/run/secrets/agentbox/tether-seal",
                         "/run/secrets/agentbox/tether-satellites/andrew-gamingpc"), "only a hub has these"),
        "/run/secrets/agentbox/tether-ingress": "only the box that takes the tickets has it",
        "/run/secrets/agentbox/litellm-proxy-key": "suggestions, Jev and the classifier, see env",
        "/run/secrets/agentbox/netbird": "NetBird",
        "/etc/agentbox/ssh": "sshd",
        "/var/run/secrets/agentbox-reader": "read-only kubectl",
    },
    "init": {"tsf-bench-init": "only the box that takes the tickets has it"},
}

# The ticket-to-merge factory, as every satellite carries it (components/satellite): the settings of
# agentbox-0 in homelab-gitops apps/services/agentbox/statefulset.yaml, switched off. TETHER_TSF_MAX_RUNS
# is the one agentbox-0 does not set: 1 is tetherd's default, written out here.
FACTORY_BUILT_IN = {
    "TETHER_TSF": "false",
    "TETHER_TSF_CLASSIFIER_URL": "https://litellm-proxy.lab.apj.dev",
    "TETHER_TSF_CLASSIFIER_MODEL": "heavy",
    "TETHER_TSF_CLASSIFIER_TIMEOUT": "180s",
    "TETHER_TSF_REPOS": "lordmuffin/tether=/home/agent/git/tether",
    "TETHER_TSF_ALLOW_PR": "1",
    "TETHER_TSF_FORGE_URL": "https://git.apj.dev",
    "TETHER_TSF_FORGE_TOKEN_FILE": "/run/secrets/agentbox/tsf-forge-token/token",
    "TETHER_TSF_MAX_RUNS": "1",
    "TETHER_TSF_BUILD_CMD": json.dumps(["sh", "-c", "exec claude -p --permission-mode acceptEdits --allowedTools "
        + " ".join(f"'Bash({c})'" for c in ("git:*", "make:*", "go:*", "npm:*", "ls:*", "cat:*", "head:*", "tail:*",
                                            "grep:*", "rg:*", "wc:*", "pwd", "diff:*", "tree:*"))
        + ' < "$1"', "tsf-build", "{prompt_file}"], separators=(",", ":")),
}
# What components/factory-on adds to the one box that takes the tickets. Its three 1Password items are
# agentbox-0's own, on purpose: the factory moves, so the Forgejo webhook and the keys stay as they are.
FACTORY_ON = DEPLOY / "k8s/components/factory-on"
FACTORY_ITEMS = {"agentbox-tether-ingress": "agentbox-tether-ingress",
                 "litellm-proxy-key": "LiteLLM Proxy Key - agentbox",
                 "agentbox-tsf-forge-token": "agentbox-tsf-forge-token"}
FACTORY_OBJECTS = {("Service", "agentbox"), ("NetworkPolicy", "agentbox-ingress"),
                   ("ConfigMap", "agentbox-tsf-bench-init"), *(("OnePasswordItem", n) for n in FACTORY_ITEMS)}
FACTORY_ENV = {"POD_IP", "TETHER_PROXY_CERT", "TETHER_PROXY_KEY", "TETHER_PROXY_CLIENT_CA",
               "TETHER_INGRESS_SECRET_FILE", "TETHER_TSF_CLASSIFIER_KEY_FILE", "TETHER_TSF_BENCH_REPO"}
FACTORY_VOLUMES = {"tetherd-server", "tether-ingress", "litellm-proxy-key", "tsf-forge-token", "tsf-bench-init-script"}


def without_factory_on(objs):
    """The render with exactly what components/factory-on adds taken out again."""
    objs = [o for o in copy.deepcopy(objs) if (o["kind"], o["metadata"]["name"]) not in FACTORY_OBJECTS]
    sts = statefulset(objs)
    sts["metadata"].pop("annotations", None)
    pod = sts["spec"]["template"]["spec"]
    pod["initContainers"] = [c for c in pod.get("initContainers", []) if c["name"] != "tsf-bench-init"]
    pod["volumes"] = [v for v in pod["volumes"] if v["name"] not in FACTORY_VOLUMES]
    (c,) = pod["containers"]
    c.pop("ports", None)
    c["volumeMounts"] = [m for m in c["volumeMounts"] if m["name"] not in FACTORY_VOLUMES]
    c["env"] = [dict(e, value="false") if e["name"] == "TETHER_TSF" else e
                for e in c["env"] if e["name"] not in FACTORY_ENV]
    return objs


def hub_differences(live, hub):
    """What the live pod spec has and the hub's lacks, turns off or changes, as HUB_WITHOUT's keys."""
    off = {"off", "false", "0", "no", ""}
    (lc,), (hc,) = live["containers"], hub["containers"]
    le, he = ({e["name"]: e.get("value") for e in c["env"]} for c in (lc, hc))
    turned_off = {n for n, v in he.items()
                  if str(v).lower() in off and (n not in le or str(le[n]).lower() not in off)}
    paths = [{m["mountPath"] for m in c["volumeMounts"]} for c in (lc, hc)]
    inits = [{c["name"] for c in p.get("initContainers", [])} for p in (live, hub)]
    return {"env": set(le) - set(he), "off": turned_off,
            "changed": {n for n in set(le) & set(he) if le[n] != he[n]} - turned_off,
            "mounts": paths[0] - paths[1], "init": inits[0] - inits[1]}


def assert_saved_builds(case, objs, namespace, size):
    """The pod's `cache` volume is the claim agentbox-cache, still out of backups."""
    (pvc,) = by_kind(objs, "PersistentVolumeClaim")
    case.assertEqual((pvc["metadata"]["name"], pvc["metadata"]["namespace"]), ("agentbox-cache", namespace))
    case.assertEqual(pvc["spec"], {"accessModes": ["ReadWriteOnce"], "storageClassName": "local-path",
                                   "resources": {"requests": {"storage": size}}})
    # Not even a rollback to a release without the claim deletes it.
    case.assertEqual(pvc["metadata"]["annotations"], {"kustomize.toolkit.fluxcd.io/prune": "disabled"})
    sts = statefulset(objs)
    (vol,) = [v for v in sts["spec"]["template"]["spec"]["volumes"] if v["name"] == "cache"]
    case.assertEqual(vol, {"name": "cache", "persistentVolumeClaim": {"claimName": "agentbox-cache"}})
    # A second volumeClaimTemplate can't be added to a running StatefulSet.
    case.assertEqual([v["metadata"]["name"] for v in sts["spec"]["volumeClaimTemplates"]], ["home"])
    excludes = sts["spec"]["template"]["metadata"]["annotations"]["backup.velero.io/backup-volumes-excludes"]
    case.assertIn("cache", excludes.split(","))
    (c,) = sts["spec"]["template"]["spec"]["containers"]
    case.assertEqual([m["mountPath"] for m in c["volumeMounts"] if m["name"] == "cache"], ["/var/cache/agentbox"])


# --- agentbox-pc (deploy/README.md §PC instance) ---
PC = DEPLOY / "k8s/agentbox-pc"
PC_NAMESPACE = "agentbox-pc"
PC_ENTRY = "k3s2/pc"
SATELLITE = DEPLOY / "k8s/components/satellite"
PC_ITEMS = {name: (item.replace("agentbox-hub-", "agentbox-pc-"), optional)
            for name, (item, optional) in HUB_ITEMS.items() if item not in HUB_UNPREFIXED_ITEMS | HUB_MOVED_ITEMS}
# What hub_differences may find between agentbox-hub's pod and agentbox-pc's: the name, the init
# containers with Andrew's personal LifeOS files, and that the factory is on here (components/factory-on,
# the one named exception; FactoryOn below holds what it adds). Everything else is the same machine.
PC_WITHOUT = {"env": set(), "off": set(), "changed": {"TETHER_SATELLITE_NAME", "TETHER_TSF"}, "mounts": set(),
              "init": {"lifeos-user-copy", "lifeos-user-push"}}
PERSONAL_LIFEOS = ("LIFEOS_USER_COPY", "lifeos-user-copy", "lifeos-user-readonly")


def by_name(obj):
    """The object with its lists of named things sorted: their order means nothing to Kubernetes."""
    if isinstance(obj, dict):
        return {k: by_name(v) for k, v in obj.items()}
    if isinstance(obj, list):
        out = [by_name(v) for v in obj]
        for key in ("mountPath", "name"):
            if out and all(isinstance(v, dict) and key in v for v in out):
                return sorted(out, key=lambda v: v[key])
        return out
    return obj


# tether/entrypoint.sh: a DNS label, or the <label>.<tenant id> a multi-tenant hub's
# Computers sheet shows (tether internal/events.OriginPattern).
SATELLITE_NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]{1,12})?$")
CLUSTER_SCOPED = {"Namespace", "PriorityClass", "ClusterRole", "ClusterRoleBinding", "Secret",
                  "StorageClass", "PersistentVolume", "CustomResourceDefinition"}


@needs_kustomize
class HubInstance(unittest.TestCase):
    """deploy/k8s/agentbox-hub: a second agentbox on k3s2, a satellite of the Tether hub
    (deploy/README.md §Hub instance). It must add nothing cluster-scoped, share no secret
    with the live instance, and leave the live instance's renders as they were."""

    def setUp(self):
        self.objs = build(HUB)
        self.sts = statefulset(self.objs)
        self.pod = self.sts["spec"]["template"]["spec"]
        (self.c,) = self.pod["containers"]
        self.env = {e["name"]: e for e in self.c["env"]}

    # -- the entry ---------------------------------------------------------------------
    def test_entry_is_its_own_kustomization_not_agentbox(self):
        (flux,) = docs(FLUX / HUB_ENTRY / "agentbox.yaml")
        self.assertEqual(flux["metadata"], {"name": "agentbox-hub"})
        spec = flux["spec"]
        self.assertEqual(spec["serviceAccountName"], "flux-tenant")
        self.assertEqual(spec["path"], "./deploy/k8s/agentbox-hub")
        self.assertIs(spec["prune"], True)
        self.assertIs(spec["wait"], False)
        self.assertEqual(spec["sourceRef"], {"kind": "GitRepository", "name": "flux-tenant"})
        self.assertNotIn("dependsOn", spec)
        kus = yaml.safe_load((FLUX / HUB_ENTRY / "kustomization.yaml").read_text())
        self.assertEqual(kus["resources"], ["agentbox.yaml"])
        others = {docs(FLUX / e / "agentbox.yaml")[0]["metadata"]["name"] for e in ENTRIES}
        self.assertEqual(others, {"agentbox"})
        self.assertNotIn("agentbox-hub", others)

    def test_takes_the_live_channel_image_like_k3s2s_live_overlay(self):
        comps = yaml.safe_load((HUB / "kustomization.yaml").read_text())["components"]
        self.assertEqual(comps, ["../components/satellite", "../components/image-live", "lifeos-user-push"])
        self.assertEqual(self.c["image"], statefulset(build(LIVE))["spec"]["template"]["spec"]["containers"][0]["image"])

    # -- no collision --------------------------------------------------------------------
    def test_everything_is_namespaced_in_agentbox_hub_and_nothing_cluster_scoped(self):
        self.assertTrue(self.objs)
        for o in self.objs:
            key = (o["kind"], o["metadata"]["name"])
            self.assertEqual(o["metadata"].get("namespace"), HUB_NAMESPACE, key)
            self.assertNotIn(o["kind"], CLUSTER_SCOPED, key)

    def test_reuses_the_live_priority_class_and_adds_no_reader_or_xfs_volume(self):
        self.assertEqual(self.pod["priorityClassName"], "agentbox")  # the platform's, section 2 of the handoff
        names = {o["metadata"]["name"] for o in self.objs}
        self.assertFalse({"agentbox-reader", "agentbox-reader-kubeconfig", "agentbox-ssh-pc"} & names)
        self.assertEqual(self.pod["automountServiceAccountToken"], False)
        self.assertNotIn("serviceAccountName", self.pod)
        self.assertNotIn("PrometheusRule", {o["kind"] for o in self.objs})
        (vct,) = self.sts["spec"]["volumeClaimTemplates"]
        self.assertEqual(vct["spec"]["storageClassName"], "local-path")  # agentbox-xfs has one PV, the live pod's
        self.assertNotIn("hostPath", yaml.safe_dump(self.pod))

    def test_the_live_overlays_do_not_know_about_it(self):
        # The hub is an overlay of its own over an untouched base; nothing the live, lab
        # or prod overlays render may name it (RenderParity holds the live one to today's).
        for overlay in (LIVE, LAB, PROD):
            self.assertNotIn("agentbox-hub", yaml.safe_dump(build(overlay)), overlay)
            self.assertNotIn("agentbox-hub", (overlay / "kustomization.yaml").read_text())
        for f in (BASE / "kustomization.yaml", *(p for p in BASE.glob("*.yaml"))):
            self.assertNotIn("agentbox-hub", f.read_text(), f.name)

    def test_the_render_is_the_saved_one(self):
        # The shared half moved to components/satellite for agentbox-pc; this pod must not notice.
        # tests/fixtures/agentbox-hub-render.yaml says how to change it on purpose.
        got = copy.deepcopy(self.objs)
        (c,) = statefulset(got)["spec"]["template"]["spec"]["containers"]
        c["image"] = f"{IMAGE}:PIN"
        got, want = keyed(got), keyed(docs(ROOT / "tests/fixtures/agentbox-hub-render.yaml"))
        self.assertEqual(set(got), set(want))
        for key in want:
            self.assertEqual(by_name(got[key]), by_name(want[key]), key)

    # -- the satellite -----------------------------------------------------------------------
    def test_satellite_env(self):
        env = {k: v.get("value") for k, v in self.env.items()}
        self.assertEqual(env["TETHER_HUB_URL"], "https://tetherd-hub.apj.dev")
        self.assertEqual(env["TETHER_HUB_SECRET_FILE"], "/run/secrets/agentbox/tether-hub/secret")
        self.assertEqual(env["TETHER_HUB_SESSIONS"], "true")
        self.assertRegex(env["TETHER_SATELLITE_NAME"], SATELLITE_NAME)
        self.assertEqual(env["TETHER_SATELLITE_NAME"].split(".")[0], "agentbox-hub")

    def test_self_merging_is_set_up_with_the_mounted_token_and_not_switched_on(self):
        # README §Merging its own pull requests. PcInstance holds agentbox-pc to the same settings.
        env = {k: v.get("value") for k, v in self.env.items()}
        self.assertEqual({k: v for k, v in env.items() if k.startswith("TETHER_AUTO_MERGE")},
                         {"TETHER_AUTO_MERGE_FORGE_URL": "https://git.apj.dev",
                          "TETHER_AUTO_MERGE_FORGE_TOKEN_FILE": "/run/secrets/agentbox/forgejo-token/token"})
        self.assertEqual(env["TETHER_APPROVAL_CONTEXT"], "true")
        (mount,) = [m for m in self.c["volumeMounts"] if m["mountPath"] == "/run/secrets/agentbox/forgejo-token"]
        (vol,) = [v for v in self.pod["volumes"] if v["name"] == mount["name"]]
        self.assertEqual(vol["secret"]["secretName"], "agentbox-forgejo-token")
        self.assertNotIn("auto-merge.json", yaml.safe_dump(self.objs))  # no policy comes with a release
        for overlay in (LIVE, LAB, PROD):
            text = yaml.safe_dump(build(overlay))
            for word in ("TETHER_AUTO_MERGE", "TETHER_APPROVAL_CONTEXT"):
                self.assertNotIn(word, text, overlay)

    def test_readme_says_how_to_turn_self_merging_on_and_off(self):
        text = (DEPLOY / "README.md").read_text().split("\n## Merging its own pull requests\n", 1)[1].split("\n## ", 1)[0]
        policy = {"enabled": True, "repos": [{"repo": "lordmuffin/tether", "tiers": ["docs", "logic"]}]}
        self.assertIn(json.dumps(policy), text)
        for word in ("agentbox-hub", "agentbox-pc", "/home/agent/.tether/auto-merge.json", '{"enabled": false}',
                     "TETHER_AUTO_MERGE_OFF", "/v1/auto-merge/kill", "list_auto_merges", "protected"):
            self.assertIn(word, text)

    def test_never_both_hub_and_satellite(self):
        # entrypoint.sh lets TETHER_SATELLITES win, and tetherd refuses both; multi-tenancy
        # makes a hub and the entrypoint drops it beside a satellite. None may be set.
        for name in ("TETHER_SATELLITES", "TETHER_TENANCY", "TETHER_COMPUTERS_DIR", "TETHER_SEAL_KEY_FILE",
                     "TETHER_SATELLITE_OWNERS"):
            self.assertNotIn(name, self.env)

    def test_no_hub_only_settings_reach_the_satellite(self):
        gone = ("TETHER_PROXY_", "TETHER_APP_", "TETHER_SUGGEST_", "TETHER_JEV_",
                "TETHER_LITELLM_", "TETHER_INGRESS_", "TETHER_ARENA", "TETHER_ALLOWED_USERS", "TETHER_WEBPUSH_KEY", "POD_IP")
        for name in self.env:
            if name != "TETHER_LITELLM_URL":  # an agent choice, not a hub feature; it has no key
                self.assertFalse(name.startswith(gone), name)
        self.assertEqual(self.env["AGENTBOX_SSHD"]["value"], "off")
        self.assertEqual(self.env["AGENTBOX_NETBIRD"]["value"], "off")
        self.assertEqual(self.env["AGENTBOX_LIFEOS"]["value"], "off")
        self.assertEqual(self.env["AGENTBOX_TETHER_MCP"]["value"], "1")
        # Web Push is tetherd's default notifier and it needs a subject to start.
        self.assertEqual(self.env["TETHER_NOTIFY"]["value"], "webpush")
        self.assertRegex(self.env["TETHER_WEBPUSH_SUBJECT"]["value"], r"^https://")

    def test_the_factory_is_built_in_and_off(self):
        # deploy/README.md §The factory. Nothing it needs to take a ticket itself is here: no webhook
        # secret, no keys, no listener (test_no_listener), no bench.
        env = {k: v.get("value") for k, v in self.env.items()}
        self.assertEqual({k: v for k, v in env.items() if k.startswith("TETHER_TSF")}, FACTORY_BUILT_IN)
        self.assertFalse(FACTORY_ENV & set(env))
        self.assertFalse(FACTORY_OBJECTS & set(keyed(self.objs)))
        self.assertFalse(FACTORY_VOLUMES & {v["name"] for v in self.pod["volumes"]})
        items = {o["spec"]["itemPath"].rsplit("/", 1)[1] for o in by_kind(self.objs, "OnePasswordItem")}
        self.assertFalse(items & set(FACTORY_ITEMS.values()))

    def test_hub_secret_is_an_optional_file_that_is_not_the_hmac_key(self):
        vols = {v["name"]: v for v in self.pod["volumes"]}
        mounts = {m["mountPath"]: m for m in self.c["volumeMounts"]}
        mount = mounts["/run/secrets/agentbox/tether-hub"]
        self.assertIs(mount["readOnly"], True)
        vol = vols[mount["name"]]["secret"]
        self.assertEqual(vol["secretName"], "agentbox-tether-hub-secret")
        self.assertIs(vol["optional"], True)  # absent: a plain tetherd, never a partial set
        self.assertEqual(vol["defaultMode"], 0o400)
        self.assertEqual(vol["items"], [{"key": "secret", "path": "secret"}])
        hmac_mount = "/run/secrets/agentbox/tether-hmac"
        self.assertNotEqual(vols[mounts[hmac_mount]["name"]]["secret"]["secretName"], vol["secretName"])
        self.assertNotEqual(hmac_mount, "/run/secrets/agentbox/tether-hub")

    def test_no_listener(self):
        self.assertNotIn("ports", self.c)
        self.assertNotIn("readinessProbe", self.c)
        self.assertNotIn("Service", {o["kind"] for o in self.objs})
        names = {p["metadata"]["name"] for p in by_kind(self.objs, "NetworkPolicy")}
        self.assertEqual(names, {"default-deny", "allow-dns", "agentbox-egress"})
        self.assertNotIn("secret.reloader.stakater.com/reload", self.sts["metadata"].get("annotations", {}))
        self.assertNotIn("tetherd-server-tls", yaml.safe_dump(self.pod))

    def test_one_container_and_nothing_a_satellite_has_no_use_for(self):
        self.assertEqual(self.c["name"], "agentbox")
        # Andrew's LifeOS files and nothing else: no tsf bench, no tether-mcp.
        self.assertEqual([c["name"] for c in self.pod["initContainers"]], ["lifeos-user-copy", "lifeos-user-push"])
        # LiteLLM's address is the one thing of it here (New session's "LiteLLM (local models)", and
        # the factory's classifier, off); no key.
        objs = copy.deepcopy(self.objs)
        env = statefulset(objs)["spec"]["template"]["spec"]["containers"][0]["env"]
        for name in ("TETHER_LITELLM_URL", "TETHER_TSF_CLASSIFIER_URL"):
            env.remove({"name": name, "value": "https://litellm-proxy.lab.apj.dev"})
        text = yaml.safe_dump(objs)
        for word in ("tether-mcp", "tsf-bench", "ssh-authorized-keys", "netbird", "litellm"):
            self.assertNotIn(word, text, word)

    # -- Andrew's LifeOS files (test_lifeos_user_copy.py runs the script) ------------------------
    def test_the_copy_is_the_push_containers_twin_with_a_read_only_key(self):
        copy_c = self.pod["initContainers"][0]
        push = next(c for c in statefulset(build(LIVE))["spec"]["template"]["spec"]["initContainers"]
                    if c["name"] == "lifeos-user-push")
        for field in ("image", "securityContext", "resources"):
            self.assertEqual(copy_c[field], push[field], field)
        self.assertNotIn("restartPolicy", copy_c)  # it ends, and the agent container waits for it
        self.assertEqual(copy_c["env"], [{"name": "LIFEOS_USER_COPY", "value": "on"}])
        vols = {v["name"]: v for v in self.pod["volumes"]}
        mounts = {m["mountPath"]: m for m in copy_c["volumeMounts"]}
        self.assertEqual(set(mounts), {"/home/agent", "/run/agentbox", "/opt/lifeos-user-copy", "/etc/passwd",
                                       "/run/secrets/agentbox/lifeos-user-readonly",
                                       "/run/secrets/agentbox/git-ssh-known-hosts"})
        key = vols[mounts["/run/secrets/agentbox/lifeos-user-readonly"]["name"]]["secret"]
        self.assertEqual(key, {"secretName": "agentbox-lifeos-user-readonly", "defaultMode": 0o400, "optional": True,
                               "items": [{"key": "private-key", "path": "key"}]})
        self.assertEqual(vols["runtime"]["emptyDir"]["medium"], "Memory")  # where the 0600 copy goes
        # The agent container never sees the key.
        self.assertNotIn("lifeos-user-readonly-key", {m["name"] for m in self.c["volumeMounts"]})

    def test_the_hourly_push_is_agentbox_0s_and_runs_after_the_copy(self):
        live = build(LIVE)
        live_pod = statefulset(live)["spec"]["template"]["spec"]
        copy_c, push = self.pod["initContainers"]  # in this order: the first start is the hand-over
        self.assertEqual((copy_c["name"], push["name"]), ("lifeos-user-copy", "lifeos-user-push"))
        self.assertEqual(by_name(push), by_name(next(c for c in live_pod["initContainers"] if c["name"] == push["name"])))
        self.assertEqual(push["restartPolicy"], "Always")
        vols, live_vols = ({v["name"]: v for v in p["volumes"]} for p in (self.pod, live_pod))
        for name in ("lifeos-user-push-key", "lifeos-user-push-script"):
            self.assertEqual(vols[name], live_vols[name], name)
        self.assertIs(vols["lifeos-user-push-key"]["secret"]["optional"], True)
        for key in (("ConfigMap", "agentbox-lifeos-user-push"), ("OnePasswordItem", "agentbox-lifeos-user-push")):
            mine, theirs = keyed(self.objs)[key], keyed(live)[key]
            for o in (mine, theirs):
                o["metadata"].pop("namespace")
            self.assertEqual(mine, theirs, key)
        # Only the sidecar mounts the write key, and both containers use the same directory.
        for c in (copy_c, self.c):
            self.assertNotIn("lifeos-user-push-key", {m["name"] for m in c["volumeMounts"]})
        scripts = [keyed(self.objs)["ConfigMap", f"agentbox-{n}"]["data"][f"{n.rsplit('-', 1)[1]}.sh"]
                   for n in ("lifeos-user-copy", "lifeos-user-push")]
        for script in scripts:
            self.assertIn("{LIFEOS_USER_DIR:-/home/agent/.config/LIFEOS/USER}", script)

    def test_the_background_jobs_stay_off(self):
        self.assertEqual(self.env["AGENTBOX_LIFEOS"]["value"], "off")

    def test_readme_says_how_the_files_are_kept_and_taken_out(self):
        text = (DEPLOY / "README.md").read_text().split("**Andrew's personal LifeOS files are on this machine.**", 1)[1]
        text = text.split("\n**The satellite's name.**", 1)[0]
        for word in ("lifeos-user-push", "hub-remote-", "hub-local-", "lifeos-user-owner", "agentbox-lifeos-user-push",
                     "LIFEOS_USER_COPY", "Every agent running here can read these files", "write key"):
            self.assertIn(word, text)

    def test_only_this_overlay_copies_the_files(self):
        for overlay in (LIVE, LAB, PROD):
            text = yaml.safe_dump(build(overlay))
            for word in ("LIFEOS_USER_COPY", "lifeos-user-copy", "lifeos-user-readonly"):
                self.assertNotIn(word, text, overlay)
        repo = DEPLOY.parent
        for f in (repo / "Dockerfile", repo / "entrypoint.sh", repo / "lifeos-services.sh", *BASE.glob("*.yaml")):
            for word in ("LIFEOS_USER_COPY", "lifeos-user-copy", "lifeos-user-readonly"):
                self.assertNotIn(word, f.read_text(), f.name)

    # -- the same setup for agents on both machines ---------------------------------------------
    def test_nothing_is_missing_or_off_that_is_not_left_out_on_purpose(self):
        live = statefulset(build(LIVE))["spec"]["template"]["spec"]
        diff = hub_differences(live, self.pod)
        self.assertEqual(diff, {k: set(v) for k, v in HUB_WITHOUT.items()},
                         "the hub differs from agentbox-0 in something HUB_WITHOUT does not list (or no longer does)")
        for name in ("command", "args", "image", "workingDir", "envFrom"):
            self.assertEqual(self.c.get(name), live["containers"][0].get(name), name)

    def test_that_check_sees_a_setting_that_goes_away(self):
        live = statefulset(build(LIVE))["spec"]["template"]["spec"]
        hub = copy.deepcopy(self.pod)
        env = hub["containers"][0]["env"]
        env[:] = [e for e in env if e["name"] != "TETHER_LITELLM_URL"]
        env.append({"name": "AGENTBOX_LIFEOS_INSTALL", "value": "off"})
        diff = hub_differences(live, hub)
        self.assertEqual(diff["env"] - set(HUB_WITHOUT["env"]), {"TETHER_LITELLM_URL"})
        self.assertEqual(diff["off"] - set(HUB_WITHOUT["off"]), {"AGENTBOX_LIFEOS_INSTALL"})

    def test_readme_lists_what_is_left_out_on_purpose(self):
        text = (DEPLOY / "README.md").read_text().split("**Left out on purpose.**", 1)[1].split("\n\n**", 1)[0]
        for word in ("ticket-to-merge", "background jobs", "NetBird", "sshd", "read-only kubectl",
                     "1Password token", "exe.dev key"):
            self.assertIn(word, text)

    # -- placement ------------------------------------------------------------------------------
    def test_node_is_not_the_live_pod_nor_the_hubs_but_inside_the_allowlist(self):
        self.assertEqual(self.pod["nodeSelector"], {"kubernetes.io/hostname": "lxc-k3s2-agent-a"})
        self.assertNotIn(self.pod["nodeSelector"]["kubernetes.io/hostname"],
                         {"lxc-k3s2-agent-b", "lxc-k3s2-agent-c"})  # the hub's, and agentbox-0's
        terms = self.pod["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
        self.assertEqual(terms, [{"matchExpressions": [{"key": "homelab.apj.dev/critical-stateful",
                                                        "operator": "In", "values": ["true"]}]}])

    def test_fits_agent_a_beside_what_it_already_runs(self):
        # kubectl describe node lxc-k3s2-agent-a, 2026-12-20: 13824Mi allocatable, 8462Mi
        # requested, 8 CPU allocatable, 2465m requested. The live 8Gi request would not fit.
        req = self.c["resources"]["requests"]
        self.assertEqual(req, {"cpu": "250m", "memory": "3Gi"})
        self.assertLessEqual(8462 + 3 * 1024, 13824)
        self.assertEqual(self.c["resources"]["limits"], {"cpu": "4", "memory": "10Gi"})

    # -- saved builds -----------------------------------------------------------------------------
    def test_the_build_cache_is_a_claim_that_outlives_the_pod(self):
        assert_saved_builds(self, self.objs, HUB_NAMESPACE, "20Gi")
        self.assertNotIn("AGENTBOX_CACHE_MAX_GB", self.env)  # the entrypoint's default, 20

    def test_live_lab_and_prod_keep_the_emptydir(self):
        for overlay in (LIVE, LAB, PROD):
            objs = build(overlay)
            self.assertFalse(by_kind(objs, "PersistentVolumeClaim"), overlay)
            (vol,) = [v for v in statefulset(objs)["spec"]["template"]["spec"]["volumes"] if v["name"] == "cache"]
            self.assertEqual(vol, {"name": "cache", "emptyDir": {"sizeLimit": "20Gi"}}, overlay)

    # -- secrets ----------------------------------------------------------------------------------
    def test_every_item_is_its_own_agentbox_hub_item(self):
        items = {o["metadata"]["name"]: o["spec"]["itemPath"] for o in by_kind(self.objs, "OnePasswordItem")}
        self.assertEqual(items, {n: f"vaults/HomeLab/items/{item}" for n, (item, _) in HUB_ITEMS.items()})
        live = {o["spec"]["itemPath"] for o in by_kind(build(LIVE), "OnePasswordItem")}
        # Not one item shared with the live instance, but the one that moves here from it.
        self.assertEqual(len(HUB_MOVED_ITEMS), 1)
        self.assertEqual({p.removeprefix("vaults/HomeLab/items/") for p in live & set(items.values())}, HUB_MOVED_ITEMS)
        for path in items.values():
            if path.removeprefix("vaults/HomeLab/items/") not in HUB_UNPREFIXED_ITEMS | HUB_MOVED_ITEMS:
                self.assertTrue(path.startswith("vaults/HomeLab/items/agentbox-hub-"), path)

    def test_every_mounted_secret_has_its_item_and_optionality_as_documented(self):
        items = {o["metadata"]["name"] for o in by_kind(self.objs, "OnePasswordItem")}
        for v in self.pod["volumes"]:
            if "secret" in v:
                name = v["secret"]["secretName"]
                self.assertIn(name, items, v["name"])
                self.assertEqual(v["secret"].get("optional", False), HUB_ITEMS[name][1], name)
        self.assertEqual([s["name"] for s in self.pod["imagePullSecrets"]], ["agentbox-registry-pull"])

    def test_no_secret_reaches_the_environment(self):
        for name, e in self.env.items():
            self.assertNotIn("valueFrom", e, name)  # not even the downward API: POD_IP went with the listener

    def test_readme_and_handoff_list_every_item(self):
        readme = (DEPLOY / "README.md").read_text()
        handoff = HANDOFF.read_text()
        for item, _ in HUB_ITEMS.values():
            self.assertIn(f"`{item}`", readme, item)
            self.assertIn(f"`{item}`", handoff, item)
        for text in (readme, handoff):
            self.assertIn("agentbox-hub", text)
            self.assertIn("TETHER_SATELLITE_NAME", text)
        # The handoff says plainly that no cluster-scoped object is new but the Namespace.
        self.assertIn("no new ones, besides the Namespace", handoff)
        for tail in ("flux_path: ./deploy/flux/k3s2/hub", "tenant:    agentbox-hub"):
            self.assertIn(tail, handoff)

    # -- containment -----------------------------------------------------------------------------------
    def test_egress_is_a_subset_of_k3s2s_and_never_the_vip(self):
        base = {p["metadata"]["name"]: p for p in by_kind(build(LIVE), "NetworkPolicy")}
        hub = {p["metadata"]["name"]: p for p in by_kind(self.objs, "NetworkPolicy")}
        for name in ("default-deny", "allow-dns"):
            self.assertEqual(hub[name]["spec"], base[name]["spec"], name)
        rules = hub["agentbox-egress"]["spec"]["egress"]
        want = base["agentbox-egress"]["spec"]["egress"]
        for rule in rules:
            self.assertIn(rule, want)  # no peer or port k3s2's own policy does not already admit
            for peer in rule["to"]:
                if "ipBlock" in peer:
                    self.assertNotIn("except", peer["ipBlock"])
                    self.assertNotEqual(peer["ipBlock"]["cidr"], "0.0.0.0/0")
                    self.assertFalse(peer["ipBlock"]["cidr"].startswith("192.168."), peer)  # a VIP never matches after DNAT
        got = {(peer_ns(p), tuple(sorted(ports(r)))) for r in rules for p in r["to"] if peer_ns(p)}
        # The hub (tetherd-hub.apj.dev, 192.168.10.20:443) and git.apj.dev are Traefik pods on 8443.
        self.assertIn(("traefik", (("TCP", 8443),)), got)
        self.assertIn(("forgejo", (("TCP", 2222),)), got)
        self.assertNotIn(("traefik", (("TCP", 8444),)), got)  # Pocket ID and the NetBird relay: not needed
        # Fewer destinations than the live pod: no Forgejo upstream, no superlogical.
        cidrs = {p["ipBlock"]["cidr"] for r in rules for p in r["to"] if "ipBlock" in p}
        for cidr in ("188.40.16.47/32", "64.239.109.1/32"):
            self.assertNotIn(cidr, cidrs)
        for cidr in ("172.217.0.0/16", "173.194.0.0/16", "192.178.0.0/15",  # Gemini CLI
                     "34.111.134.1/32", "34.143.72.0/21"):  # Antigravity
            self.assertIn(cidr, cidrs)
        self.assertIn("160.79.104.0/23", cidrs)  # Claude Code


@needs_kustomize
class PcInstance(unittest.TestCase):
    """deploy/k8s/agentbox-pc: the second coding satellite, on Andrew's gaming PC. The same
    machine as agentbox-hub except for what is listed here, and none of Andrew's personal
    LifeOS files."""

    def setUp(self):
        self.objs, self.hub = build(PC), build(HUB)
        self.sts = statefulset(self.objs)
        self.pod = self.sts["spec"]["template"]["spec"]
        (self.c,) = self.pod["containers"]
        self.env = {e["name"]: e.get("value") for e in self.c["env"]}

    def test_entry_is_its_own_kustomization(self):
        (flux,) = docs(FLUX / PC_ENTRY / "agentbox.yaml")
        (hub,) = docs(FLUX / HUB_ENTRY / "agentbox.yaml")
        self.assertEqual(flux["metadata"], {"name": "agentbox-pc"})
        self.assertEqual(flux["spec"], dict(hub["spec"], path="./deploy/k8s/agentbox-pc"))
        kus = yaml.safe_load((FLUX / PC_ENTRY / "kustomization.yaml").read_text())
        self.assertEqual(kus["resources"], ["agentbox.yaml"])

    def test_everything_is_in_its_own_namespace_and_nothing_cluster_scoped(self):
        self.assertTrue(self.objs)
        for o in self.objs:
            key = (o["kind"], o["metadata"]["name"])
            self.assertEqual(o["metadata"].get("namespace"), PC_NAMESPACE, key)
            self.assertNotIn(o["kind"], CLUSTER_SCOPED, key)

    # -- the same machine as agentbox-hub --------------------------------------------------------
    def test_the_pod_differs_from_the_hubs_only_as_listed(self):
        hub = statefulset(self.hub)["spec"]["template"]["spec"]
        self.assertEqual(hub_differences(hub, self.pod), PC_WITHOUT)
        self.assertEqual(set(self.env) - {e["name"] for e in hub["containers"][0]["env"]},
                         {"AGENTBOX_CACHE_MAX_GB"} | FACTORY_ENV)

    def test_nothing_else_differs_from_the_hub(self):
        # agentbox-hub's render with the listed differences made by hand is this one, less the factory
        # (components/factory-on, class FactoryOn).
        want = keyed(copy.deepcopy(self.hub))
        for key in (("ConfigMap", "agentbox-lifeos-user-copy"), ("OnePasswordItem", "agentbox-lifeos-user-readonly"),
                    ("ConfigMap", "agentbox-lifeos-user-push"), ("OnePasswordItem", "agentbox-lifeos-user-push")):
            del want[key]
        for (kind, name), o in want.items():
            o["metadata"]["namespace"] = PC_NAMESPACE
            if kind == "OnePasswordItem":
                o["spec"]["itemPath"] = f"vaults/HomeLab/items/{PC_ITEMS[name][0]}"
        want["PersistentVolumeClaim", "agentbox-cache"]["spec"]["resources"]["requests"]["storage"] = "15Gi"
        spec = want["StatefulSet", "agentbox"]["spec"]
        spec["volumeClaimTemplates"][0]["spec"]["resources"]["requests"]["storage"] = "20Gi"
        pod = spec["template"]["spec"]
        pod["nodeSelector"] = {"kubernetes.io/hostname": "andrew-gamingpc"}
        del pod["affinity"]
        pod["initContainers"] = []
        pod["volumes"] = [v for v in pod["volumes"] if not v["name"].startswith("lifeos-user-")]
        (c,) = pod["containers"]
        c["resources"] = {"requests": {"cpu": "2", "memory": "3Gi"}, "limits": {"cpu": "8", "memory": "12Gi"}}
        c["env"] = [e for e in c["env"] if e["name"] != "TETHER_SATELLITE_NAME"] + [
            {"name": "TETHER_SATELLITE_NAME", "value": "agentbox-pc"}, {"name": "AGENTBOX_CACHE_MAX_GB", "value": "15"}]
        self.assertLessEqual(FACTORY_OBJECTS, set(keyed(self.objs)))
        got = keyed(without_factory_on(self.objs))
        self.assertEqual(set(got), set(want))
        for key in want:
            self.assertEqual(by_name(got[key]), by_name(want[key]), key)

    def test_takes_the_live_channel_image(self):
        comps = yaml.safe_load((PC / "kustomization.yaml").read_text())["components"]
        self.assertEqual(comps, ["../components/satellite", "../components/factory-on", "../components/image-live"])

    def test_satellite_settings(self):
        self.assertEqual(self.env["TETHER_HUB_URL"], "https://tetherd-hub.apj.dev")
        self.assertEqual(self.env["TETHER_SATELLITE_NAME"], "agentbox-pc")
        self.assertEqual(self.env["TETHER_HUB_SESSIONS"], "true")
        for name in ("TETHER_SATELLITES", "TETHER_TENANCY"):
            self.assertNotIn(name, self.env)
        # LifeOS as every new agentbox gets it, without the background jobs.
        self.assertNotIn("AGENTBOX_LIFEOS_INSTALL", self.env)
        for name in ("AGENTBOX_LIFEOS", "AGENTBOX_SSHD", "AGENTBOX_NETBIRD"):
            self.assertEqual(self.env[name], "off", name)
        # Kept from the base: GOMAXPROCS and NODE_OPTIONS.
        live = {e["name"]: e.get("value") for e in statefulset(build(LIVE))["spec"]["template"]["spec"]["containers"][0]["env"]}
        for name in ("GOMAXPROCS", "NODE_OPTIONS"):
            self.assertEqual(self.env[name], live[name], name)

    # -- Andrew's personal files -------------------------------------------------------------------
    def test_none_of_andrews_personal_lifeos_files(self):
        text = yaml.safe_dump(self.objs)
        for word in (*PERSONAL_LIFEOS, "lifeos-user-push"):
            self.assertNotIn(word, text)
        self.assertEqual([c["name"] for c in self.pod["initContainers"]], ["tsf-bench-init"])  # the factory's
        # Nor in what the two satellites share: only agentbox-hub adds them, none is taken out.
        for f in SATELLITE.glob("*.yaml"):
            for word in PERSONAL_LIFEOS:
                self.assertNotIn(word, f.read_text(), f.name)

    # -- placement and size --------------------------------------------------------------------------
    def test_waits_for_the_gaming_pc_and_nothing_else(self):
        self.assertEqual(self.pod["nodeSelector"], {"kubernetes.io/hostname": "andrew-gamingpc"})
        self.assertNotIn("affinity", self.pod)  # not on the critical-stateful allowlist, on purpose
        self.assertNotIn("tolerations", self.pod)  # while Andrew plays, a restarted pod waits

    def test_sizes(self):
        self.assertEqual(self.c["resources"], {"requests": {"cpu": "2", "memory": "3Gi"},
                                               "limits": {"cpu": "8", "memory": "12Gi"}})
        (vct,) = self.sts["spec"]["volumeClaimTemplates"]
        self.assertEqual(vct["spec"]["storageClassName"], "local-path")
        self.assertEqual(vct["spec"]["resources"]["requests"]["storage"], "20Gi")
        assert_saved_builds(self, self.objs, PC_NAMESPACE, "15Gi")
        self.assertEqual(self.env["AGENTBOX_CACHE_MAX_GB"], "15")

    # -- secrets and containment ----------------------------------------------------------------------
    def test_every_item_is_its_own_agentbox_pc_item(self):
        # Three written exceptions, and no more: FACTORY_ITEMS, which move here from agentbox-0 with the
        # factory, so that the Forgejo webhook keeps its secret and nobody makes a new item.
        items = {o["metadata"]["name"]: o["spec"]["itemPath"].removeprefix("vaults/HomeLab/items/")
                 for o in by_kind(self.objs, "OnePasswordItem")}
        self.assertEqual(len(FACTORY_ITEMS), 3)
        self.assertEqual(items, {**{n: item for n, (item, _) in PC_ITEMS.items()}, **FACTORY_ITEMS})
        for name, item in items.items():
            if name not in FACTORY_ITEMS:
                self.assertTrue(item.startswith("agentbox-pc-"), item)
        for v in self.pod["volumes"]:
            if "secret" in v and v["name"] not in FACTORY_VOLUMES:
                name = v["secret"]["secretName"]
                self.assertIs(v["secret"].get("optional", False), PC_ITEMS[name][1], name)

    def test_egress_is_the_hubs_and_only_the_webhook_gets_in(self):
        pc, hub = ({p["metadata"]["name"]: p["spec"] for p in by_kind(objs, "NetworkPolicy")}
                   for objs in (self.objs, self.hub))
        ingress = pc.pop("agentbox-ingress")
        self.assertEqual(pc, hub)
        self.assertEqual(ingress["ingress"], [{
            "from": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "traefik"}}}],
            "ports": [{"protocol": "TCP", "port": 7443}]}])
        self.assertIn("104.16.0.0/13", yaml.safe_dump(pc["agentbox-egress"]))  # npm, for the LifeOS install
        kinds = {o["kind"] for o in self.objs}
        self.assertFalse(kinds & {"Ingress", "IngressRoute", "PrometheusRule", "ServiceAccount", "Role", "RoleBinding"})
        (svc,) = by_kind(self.objs, "Service")
        self.assertEqual([p["port"] for p in svc["spec"]["ports"]], [7443])
        self.assertNotEqual(svc["spec"].get("type", "ClusterIP"), "LoadBalancer")
        self.assertEqual([p["containerPort"] for p in self.c["ports"]], [7443])

    # -- the others and the docs ------------------------------------------------------------------------
    def test_no_other_overlay_knows_about_it(self):
        for overlay in (LIVE, LAB, PROD, HUB):
            self.assertNotIn("agentbox-pc", yaml.safe_dump(build(overlay)), overlay)

    def test_readme_and_handoff(self):
        for path in (DEPLOY / "README.md", HANDOFF):
            text = path.read_text()
            self.assertIn("\n## PC instance: agentbox-pc\n", text)
            section = text.split("\n## PC instance: agentbox-pc\n", 1)[1].split("\n## ", 1)[0]
            for item, _ in PC_ITEMS.values():
                self.assertIn(f"`{item}`", section, path.name)
            self.assertIn("push", section, path.name)
            self.assertIn("andrew-gamingpc", section, path.name)
        for line in ("tenant:    agentbox-pc ", "branch:    deploy/live ", "flux_path: ./deploy/flux/k3s2/pc"):
            self.assertIn(line, section)


@needs_kustomize
class FactoryOn(unittest.TestCase):
    """deploy/k8s/components/factory-on: what the one box that takes the tickets itself has on top of the
    factory every satellite carries. Copies of ../../base's objects are held to the originals."""

    def setUp(self):
        self.objs, self.live = build(PC), build(LIVE)
        self.sts = statefulset(self.objs)
        self.pod = self.sts["spec"]["template"]["spec"]
        (self.c,) = self.pod["containers"]
        self.env = {e["name"]: e for e in self.c["env"]}
        self.live_pod = statefulset(self.live)["spec"]["template"]["spec"]

    def test_the_factory_is_on_with_the_settings_every_box_has(self):
        env = {k: e.get("value") for k, e in self.env.items()}
        want = {**FACTORY_BUILT_IN, "TETHER_TSF": "true",
                "TETHER_TSF_CLASSIFIER_KEY_FILE": SUGGEST_KEY, "TETHER_TSF_BENCH_REPO": "/home/agent/git/tsf-bench"}
        self.assertEqual({k: v for k, v in env.items() if k.startswith("TETHER_TSF")}, want)
        self.assertEqual(env["TETHER_INGRESS_SECRET_FILE"], "/run/secrets/agentbox/tether-ingress/secret")
        # Never a merge without a person, no deploy hook, no arena.
        for name in ("TETHER_TSF_ALLOW_MERGE", "TETHER_TSF_DEPLOY_CMD", "TETHER_ARENA"):
            self.assertNotIn(name, env)
        argv = json.loads(env["TETHER_TSF_BUILD_CMD"])
        self.assertEqual((argv[:2], argv[-1]), (["sh", "-c"], "{prompt_file}"))
        self.assertNotIn("{prompt_file}", argv[2])  # the file reaches sh as $1, never in its script
        self.assertNotIn("dangerously", argv[2])

    def test_the_listener_is_the_live_pods(self):
        live = {e["name"]: e for e in self.live_pod["containers"][0]["env"]}
        for name in ("POD_IP", "TETHER_PROXY_CERT", "TETHER_PROXY_KEY", "TETHER_PROXY_CLIENT_CA"):
            self.assertEqual(self.env[name], live[name], name)
        self.assertEqual(self.c["ports"], self.live_pod["containers"][0]["ports"])
        self.assertEqual(self.sts["metadata"]["annotations"], {"secret.reloader.stakater.com/reload": SERVER_SECRET})

    def test_no_readiness_probe(self):
        # Without tetherd-server-tls the entrypoint leaves the listener off, so a probe on 7443 would
        # keep the pod NotReady for as long as the certificate is missing.
        self.assertNotIn("readinessProbe", self.c)
        self.assertIn("readinessProbe", (FACTORY_ON / "factory-on.yaml").read_text())  # it says why

    def test_the_copies_are_the_bases(self):
        got, want = keyed(self.objs), keyed(self.live)
        for key in (("Service", "agentbox"), ("NetworkPolicy", "agentbox-ingress"), ("ConfigMap", "agentbox-tsf-bench-init")):
            for o in (got[key], want[key]):
                o["metadata"].pop("namespace")
            self.assertEqual(got[key], want[key], key)
        init, live = (next(c for c in p["initContainers"] if c["name"] == "tsf-bench-init")
                      for p in (self.pod, self.live_pod))
        self.assertEqual(by_name(init), by_name(live))
        self.assertEqual({e["name"]: e["value"] for e in init["env"]}["BENCH_DIR"],
                         self.env["TETHER_TSF_BENCH_REPO"]["value"])
        vols, live = ({v["name"]: v for v in p["volumes"]} for p in (self.pod, self.live_pod))
        for name in FACTORY_VOLUMES - {"tsf-forge-token"}:  # this repo's base has no forge token
            self.assertEqual(vols[name], live[name], name)

    def test_every_secret_is_an_optional_0400_file_only_the_agent_container_has(self):
        vols = {v["name"]: v for v in self.pod["volumes"]}
        mounts = {m["mountPath"]: m for m in self.c["volumeMounts"]}
        for name, secret, files in (
                ("tetherd-server", SERVER_SECRET, ("TETHER_PROXY_CERT", "TETHER_PROXY_KEY", "TETHER_PROXY_CLIENT_CA")),
                ("tether-ingress", "agentbox-tether-ingress", ("TETHER_INGRESS_SECRET_FILE",)),
                ("litellm-proxy-key", "litellm-proxy-key", ("TETHER_TSF_CLASSIFIER_KEY_FILE",)),
                ("tsf-forge-token", "agentbox-tsf-forge-token", ("TETHER_TSF_FORGE_TOKEN_FILE",))):
            with self.subTest(name):
                vol = vols[name]["secret"]
                self.assertEqual((vol["secretName"], vol["defaultMode"], vol["optional"]), (secret, 0o400, True))
                paths = {i["path"] for i in vol["items"]}
                for env in files:  # each setting names a file the volume really has
                    d, f = self.env[env]["value"].rsplit("/", 1)
                    self.assertEqual((mounts[d]["name"], mounts[d]["readOnly"]), (name, True))
                    self.assertIn(f, paths)
                for c in self.pod["initContainers"]:
                    self.assertNotIn(name, {m["name"] for m in c["volumeMounts"]})
        self.assertFalse(any("secretKeyRef" in yaml.safe_dump(e) for e in self.env.values()))

    def test_the_readme_says_what_the_pc_means_for_the_factory(self):
        text = (DEPLOY / "README.md").read_text()
        self.assertIn("\n## The factory: tickets to pull requests\n", text)
        section = text.split("\n## The factory: tickets to pull requests\n", 1)[1].split("\n## ", 1)[0]
        for word in ("factory-on", "agentbox-pc", "sleeps", "Redeliver", "reopen", "git/tether",
                     *(f"`{i}`" for i in FACTORY_ITEMS.values())):
            self.assertIn(word, section)
        handoff = HANDOFF.read_text()
        for word in ("`agentbox-tsf-forge-token`", "`tetherd-server-tls`", "factory-on"):
            self.assertIn(word, handoff)


# entrypoint.sh tsf_secrets and tetherd read these as "on".
ON = re.compile(r"^(1|t|T|true|TRUE|True)$")
# agentbox-0's overlays from before its move here. They have the factory on from this repo's old base and
# must render as they always did; no Flux tenant applies them (agentbox-0 runs homelab-gitops' own manifests,
# and is being retired). They are not a box that factory-on could be moved to.
NOT_APPLIED = {"agentbox", "agentbox-lab", "agentbox-prod"}


def boxes_with_the_factory_on(k8s):
    """The overlays under k8s/ that take tickets themselves: by the component they use, or by the setting."""
    found = set()
    for kus in sorted(Path(k8s).glob("*/kustomization.yaml")):
        box = kus.parent
        if box.name in {"base", "components"} | NOT_APPLIED:
            continue
        named = any(str(c).rstrip("/").endswith("components/factory-on")
                    for c in yaml.safe_load(kus.read_text()).get("components", []))
        env = statefulset(build(box))["spec"]["template"]["spec"]["containers"][0]["env"]
        if named or any(e["name"] == "TETHER_TSF" and ON.match(str(e.get("value"))) for e in env):
            found.add(box.name)
    return found


@needs_kustomize
class FactoryInOneBox(unittest.TestCase):
    """The guard. Stage 2 (the hub takes the tickets in and hands each run to a box) removes it."""

    WHY = ("The factory may be switched on in ONE box. Each tetherd keeps its own list of the tickets it has seen, so "
           "two boxes that both take tickets can start the same run twice: two sessions, two pull requests. To move it, "
           "take components/factory-on out of the one overlay and put it in the other (deploy/README.md, The factory).")

    def test_the_factory_is_on_in_one_box_only(self):
        self.assertLessEqual(len(on := boxes_with_the_factory_on(DEPLOY / "k8s")), 1, f"{sorted(on)}: {self.WHY}")

    def test_that_box_is_agentbox_pc(self):
        self.assertEqual(boxes_with_the_factory_on(DEPLOY / "k8s"), {"agentbox-pc"})

    def test_the_guard_sees_a_second_box(self):
        for how in ("component", "setting"):
            with self.subTest(how), tempfile.TemporaryDirectory() as tmp:
                k8s = Path(tmp) / "k8s"
                shutil.copytree(DEPLOY / "k8s", k8s)
                f = k8s / ("agentbox-hub/kustomization.yaml" if how == "component" else "agentbox-hub/satellite.yaml")
                a, b = (("  - ../components/satellite\n", "  - ../components/satellite\n  - ../components/factory-on\n")
                        if how == "component" else
                        ("            - name: TETHER_SATELLITE_NAME\n",
                         '            - name: TETHER_TSF\n              value: "1"\n            - name: TETHER_SATELLITE_NAME\n'))
                text = f.read_text()
                self.assertEqual(text.count(a), 1)
                f.write_text(text.replace(a, b))
                self.assertEqual(boxes_with_the_factory_on(k8s), {"agentbox-hub", "agentbox-pc"})

    def test_moving_it_is_one_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            k8s = Path(tmp) / "k8s"
            shutil.copytree(DEPLOY / "k8s", k8s)
            line = "  - ../components/factory-on\n"
            pc, hub = (k8s / f"{n}/kustomization.yaml" for n in ("agentbox-pc", "agentbox-hub"))
            self.assertEqual(pc.read_text().count(line), 1)
            pc.write_text(pc.read_text().replace(line, ""))
            hub.write_text(hub.read_text().replace("  - ../components/satellite\n", "  - ../components/satellite\n" + line))
            self.assertEqual(boxes_with_the_factory_on(k8s), {"agentbox-hub"})
            self.assertFalse(FACTORY_OBJECTS & set(keyed(build(k8s / "agentbox-pc"))))

    def test_the_overlays_it_does_not_look_at_are_agentbox_0s(self):
        # A new box is looked at from its first day: only these three names are left out.
        self.assertEqual(NOT_APPLIED, {p.name for p in (LIVE, LAB, PROD)})
        for overlay in (LIVE, LAB, PROD):
            self.assertNotIn("factory-on", (overlay / "kustomization.yaml").read_text())


class ImagePins(unittest.TestCase):
    """The channel components CI moves (deploy/channel.py pin)."""

    def pin(self, channel):
        kus = yaml.safe_load((DEPLOY / f"k8s/components/image-{channel}/kustomization.yaml").read_text())
        self.assertEqual(kus["kind"], "Component")
        (img,) = kus["images"]
        self.assertEqual(img["name"], IMAGE)
        self.assertEqual(set(img), {"name", "newTag", "digest"})
        self.assertRegex(img["digest"], rf"^{DIGEST}$")
        return img

    def test_live_is_a_release(self):
        self.assertRegex(self.pin("live")["newTag"], r"^v\d+\.\d+\.\d+$")

    def test_lab_is_a_release_or_a_commit(self):
        self.assertRegex(self.pin("lab")["newTag"], r"^(v\d+\.\d+\.\d+|sha-[0-9a-f]{7})$")

    def test_each_overlay_takes_one_channel(self):
        for overlay, channel in ((LIVE, "live"), (LAB, "lab"), (PROD, "live")):
            comps = yaml.safe_load((overlay / "kustomization.yaml").read_text())["components"]
            self.assertEqual([c for c in comps if "/image-" in c], [f"../components/image-{channel}"], overlay)


if __name__ == "__main__":
    unittest.main()
