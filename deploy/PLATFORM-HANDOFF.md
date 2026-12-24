# Platform handoff: agentbox

What homelab-gitops must keep, adopt or change when agentbox becomes a Flux tenant
(stream S3 of the flux-app-ownership plan, cut over in Stage 8 / S5). The contract is
homelab-gitops `docs/flux-tenants.md`. Taken from homelab-gitops `origin/main` at
`8157a8e6536689c53d86f471629001be2db0ec82`.

This file lives here only while the move is in flight. Delete it once S5 has landed.

## What this repo now holds

| Path | What |
|---|---|
| `deploy/k8s/base/` | every namespaced object of `apps/services/agentbox/`, no namespace, no Namespace |
| `deploy/k8s/components/kubectl-readonly/` | the namespaced half of `apps/services/agentbox-kubectl-readonly/` (ServiceAccount, kubeconfig ConfigMap, API-server NetworkPolicy, StatefulSet patch) |
| `deploy/k8s/components/alerts/` | `apps/observability/agentbox-alerts/rules.yaml`, now in namespace `agentbox` |
| `deploy/k8s/components/image-{live,lab}/` | each channel's image pin, moved by CI on the deploy branches |
| `deploy/k8s/agentbox/` | k3s2, live channel: today's `services-agentbox` render |
| `deploy/k8s/agentbox-lab/` | k3s2, lab channel: the same instance with the lab image |
| `deploy/k8s/agentbox-prod/` | prod-k3s, live channel |
| `deploy/flux/k3s2/{live,lab}/`, `deploy/flux/prod/live/` | the entry directories (`flux_path`) |

`kustomize build deploy/k8s/agentbox` equals today's `kustomize build
apps/services/agentbox-kubectl-readonly` plus the alerts, object for object, except the
five objects below and the PrometheusRule's namespace (`observability` to `agentbox`).
`tests/deploy/test_agentbox.py` (`RenderParity`) checks that whenever it can see a
homelab-gitops checkout.

## Cluster-scoped and other objects the platform keeps

A tenant cannot create these (homelab-gitops `scripts/flux_tenant_lint`, rules
`cluster-scoped` and `secret`). Each must exist before or with the swap, on **every
cluster that runs agentbox**: k3s2 now, prod with the prod stub. Move them in the orphan
PR (step 2 of docs/flux-tenants.md §Moving an app), for example into
`apps/platform/agentbox/` with its own Flux Kustomization; server-side apply adopts the
live objects and nothing is deleted while the old Kustomization has `prune: false`.

The exact manifest text follows, as it is in homelab-gitops today. `tests/deploy/`
parses these blocks, so keep the fences.

### 1. Namespace `agentbox`

Made by the tenant stub (`apps/platform/flux-tenant/namespace.yaml`), not copied. The
stub adds the label `homelab.apj.dev/tenant: agentbox` and
`kustomize.toolkit.fluxcd.io/prune: disabled`. Today's manifest, `apps/services/agentbox/namespace.yaml`:

```yaml
apiVersion: v1
kind: Namespace
metadata:
  name: agentbox
```

### 2. PriorityClass `agentbox`

`apps/services/agentbox/priorityclass.yaml`. The StatefulSet names it
(`priorityClassName: agentbox`); without it the API server rejects agentbox-0. **prod
needs it too.**

```yaml
# agentbox outranks ordinary workloads (no class = 0) when agent-b runs short of
# memory: the kubelet evicts lower-priority pods over their requests first, and
# agentbox's 6Gi request with a 10Gi limit is the likeliest to be over. Far below
# system-cluster-critical (2000000000). Compare forgejo-runner-ci (-100).
#
# preemptionPolicy Never: a Pending agentbox (after a restore, say) waits rather
# than evicting a running service to make room.
apiVersion: scheduling.k8s.io/v1
kind: PriorityClass
metadata:
  name: agentbox
value: 1000
preemptionPolicy: Never
globalDefault: false
description: agentbox coding-agent pod; above default workloads, never preempts.
```

### 3. ClusterRole and ClusterRoleBinding `agentbox-reader`

From `apps/services/agentbox-kubectl-readonly/rbac.yaml` (its ServiceAccount stays here,
in `deploy/k8s/components/kubectl-readonly/rbac.yaml`). k3s2 only: prod's read-only
account is a different one, `kube-system/agentbox-reader` from
`scripts/prod-bootstrap/agentbox-reader.yaml`, and the prod overlay carries no
kubectl-readonly component.

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: agentbox-reader
rules:
  - apiGroups: [""]
    resources:
      - configmaps
      - endpoints
      - events
      - limitranges
      - namespaces
      - nodes
      - persistentvolumeclaims
      - persistentvolumes
      - pods
      - pods/log
      - replicationcontrollers
      - resourcequotas
      - serviceaccounts
      - services
    verbs: [get, list, watch]
  - apiGroups: [apps]
    resources: [daemonsets, deployments, replicasets, statefulsets, controllerrevisions]
    verbs: [get, list, watch]
  - apiGroups: [batch]
    resources: [cronjobs, jobs]
    verbs: [get, list, watch]
  - apiGroups: [autoscaling]
    resources: [horizontalpodautoscalers]
    verbs: [get, list, watch]
  - apiGroups: [networking.k8s.io]
    resources: [ingresses, ingressclasses, networkpolicies]
    verbs: [get, list, watch]
  - apiGroups: [discovery.k8s.io]
    resources: [endpointslices]
    verbs: [get, list, watch]
  - apiGroups: [policy]
    resources: [poddisruptionbudgets]
    verbs: [get, list, watch]
  - apiGroups: [storage.k8s.io]
    resources: [storageclasses, csidrivers, csinodes, volumeattachments]
    verbs: [get, list, watch]
  - apiGroups: [scheduling.k8s.io]
    resources: [priorityclasses]
    verbs: [get, list, watch]
  - apiGroups: [coordination.k8s.io]
    resources: [leases]
    verbs: [get, list, watch]
  - apiGroups: [metrics.k8s.io]
    resources: [nodes, pods]
    verbs: [get, list]
  - apiGroups: [apiextensions.k8s.io]
    resources: [customresourcedefinitions]
    verbs: [get, list, watch]
  - apiGroups: [rbac.authorization.k8s.io]
    resources: [clusterroles, clusterrolebindings, roles, rolebindings]
    verbs: [get, list, watch]
  # Flux (flux get / flux tree), and the CRDs this repo's apps are made of.
  - apiGroups: [source.toolkit.fluxcd.io]
    resources: [gitrepositories, helmrepositories, helmcharts, ocirepositories, buckets]
    verbs: [get, list, watch]
  - apiGroups: [kustomize.toolkit.fluxcd.io]
    resources: [kustomizations]
    verbs: [get, list, watch]
  - apiGroups: [helm.toolkit.fluxcd.io]
    resources: [helmreleases]
    verbs: [get, list, watch]
  - apiGroups: [notification.toolkit.fluxcd.io]
    resources: [alerts, providers, receivers]
    verbs: [get, list, watch]
  - apiGroups: [cert-manager.io]
    resources: [certificates, certificaterequests, issuers, clusterissuers]
    verbs: [get, list, watch]
  - apiGroups: [traefik.io]
    resources: [ingressroutes, ingressroutetcps, middlewares, serverstransports, tlsoptions]
    verbs: [get, list, watch]
  - apiGroups: [monitoring.coreos.com]
    resources: [prometheusrules, servicemonitors, podmonitors]
    verbs: [get, list, watch]
  - apiGroups: [postgresql.cnpg.io]
    resources: [clusters, backups, scheduledbackups, poolers]
    verbs: [get, list, watch]
  - apiGroups: [velero.io]
    resources: [backups, restores, schedules, podvolumebackups, backupstoragelocations]
    verbs: [get, list, watch]
  - apiGroups: [onepassword.com]
    resources: [onepassworditems]
    verbs: [get, list, watch]
  - apiGroups: [external-secrets.io]
    resources: [externalsecrets, secretstores, clustersecretstores]
    verbs: [get, list, watch]
  - apiGroups: [toolhive.stacklok.dev]
    resources: [mcpservers]
    verbs: [get, list, watch]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: agentbox-reader
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: agentbox-reader
subjects:
  - kind: ServiceAccount
    name: agentbox-reader
    namespace: agentbox
```

### 4. Secret `agentbox-ssh-pc-token` (namespaced, but no tenant may carry a Secret)

From `apps/services/agentbox/ssh-pc-rbac.yaml`. The ServiceAccount, Role and RoleBinding
`agentbox-ssh-pc` stay here. The platform must apply this Secret in namespace `agentbox`
(k3s2; prod only if the PC's ssh path is wanted there), and keep the `policy/baseline.rego`
exemption for this shape. Keep it named as it is: the PC's copy of the token is tied to it,
and deleting it revokes that token.

```yaml
# A long-lived token for the account, the same shape as tetherd-pc-token
# (apps/services/tetherd-pc/rbac.yaml). Empty in git: the token controller fills in
# token, ca.crt and namespace in-cluster, and Flux's server-side apply leaves those
# fields alone (policy/baseline.rego exempts exactly this shape). Copied by hand
# into ~/.config/agentbox-ssh/ on the PC once. To rotate it:
# `kubectl -n agentbox delete secret agentbox-ssh-pc-token`, let Flux re-create
# it, and copy the new token again. Deleting it revokes the old one.
apiVersion: v1
kind: Secret
metadata:
  name: agentbox-ssh-pc-token
  annotations:
    kubernetes.io/service-account.name: agentbox-ssh-pc
type: kubernetes.io/service-account-token
```

### 5. xfs home volume: StorageClass `agentbox-xfs` and PV `agentbox-home-xfs`

Not copied here, on purpose: both are cluster-scoped (`flux_tenant_lint` rules
`cluster-scoped`), and the platform's copy is the truth,
homelab-gitops `apps/services/agentbox/storage.yaml`, built by hand following
`docs/agentbox-xfs-home-runbook.md` there (a sparse zvol on pve, xfs with `reflink=1`, mounted
at `/mnt/agentbox-home` on the node). This repo's StatefulSet names the class
(`volumeClaimTemplates`, `storageClassName: agentbox-xfs`) so that tetherd's
`--workspace auto` can clone files; on the ZFS-backed local-path home it could not.

What the platform keeps, in words (no `yaml` fence: the tests parse those as manifests):

- StorageClass `agentbox-xfs`: provisioner `kubernetes.io/no-provisioner`,
  `volumeBindingMode: WaitForFirstConsumer`, `reclaimPolicy: Retain`.
- PV `agentbox-home-xfs`: `local.path: /mnt/agentbox-home`, 80Gi (nominal, under Velero's 100Gi
  skip), `ReadWriteOnce`, `Retain`, class `agentbox-xfs`, no `claimRef`, node affinity
  `kubernetes.io/hostname In [<the node in the StatefulSet's nodeSelector>]`.

**At the swap**, bump `HOMELAB_GITOPS_SHA` (`.forgejo/workflows/tenant.yml`) past the xfs
cutover only together with: both objects in `PLATFORM_KEPT` and the handoff in
`tests/deploy/test_agentbox.py`, and the node pin below (base still names agent-b, today's
home is agent-c: that drift predates this section). `RenderParity` carries a tenant-ahead
exception for the class until then.

**prod** does not change: `agentbox-prod/values.yaml` patches the class to `hcloud-volumes`
(ext4 by default, so Tether falls back to plain worktrees there). An xfs class for
hcloud volumes is a prod platform change (`apps/prod/hcloud-csi`), not a tenant one.

## Platform changes the swap needs (S5)

1. **Orphan, then swap** (`docs/flux-tenants.md` §Moving an app). The old Kustomizations
   are `flux-system/services-agentbox` (path `./apps/services/agentbox-kubectl-readonly`)
   and `flux-system/observability-agentbox-alerts`. Both get `prune: false` first. The
   PrometheusRule `observability/agentbox-alerts` is not adopted: the tenant makes
   `agentbox/agentbox-alerts`, so delete the old one by hand after the swap (with prune off,
   removing the Kustomization leaves it behind), or Prometheus loads both rules and every
   alert fires twice.
2. **The k3s2 stub** `clusters/k3s2/tenants/agentbox.yaml`: `tenant: agentbox`,
   `repo: lordmuffin/agentbox`, `branch: deploy/live`, `flux_path: ./deploy/flux/k3s2/live`.
   `deploy/live` exists only after the first release (`deploy/README.md` §Release flow),
   and no git tag exists yet. The first `main` build after this merges is a fresh image
   (no `ctx-` tag to reuse), so its digest differs from today's `v0.3.65`, and
   `release.yml` refuses to move `v0.3.65` onto it. So, in order:
   1. merge this PR; `build.yml` pushes `sha-<7>` and creates `deploy/lab`;
   2. bump `VERSION` to `0.3.66` in a PR (no image input changes, so that build retags
      the same digest), merge, and push tag `v0.3.66` on the merge commit;
      `release.yml` creates `deploy/live` pinned to `v0.3.66@<digest>`;
   3. in the orphan PR, also bump homelab-gitops' StatefulSet to that
      `v0.3.66@<digest>`. agentbox-0 restarts once, there, under the old Kustomization,
      and the swap then adopts identical objects: no second restart, pod UID kept.
   When prod runs live (D1), change it to
   `branch: deploy/lab`, `flux_path: ./deploy/flux/k3s2/lab`; the entry Kustomization is
   named `agentbox` in both, so that change prunes nothing.
3. **Credentials** (`docs/flux-tenants.md` §Credentials): the 1Password items
   `flux-tenant-agentbox-deploy-key` and `flux-tenant-agentbox-commit-status`, a
   read-only deploy key on lordmuffin/agentbox. The prod instance is also tenant
   `agentbox`, so one item name serves both clusters' Connects; use one key per cluster
   anyway if the vault allows it.
4. **Lists the plan names**: the reflector lists for `tetherd-server-tls`
   (`apps/networking/traefik-tether-mtls/certificates.yaml`, `agentbox` already there for
   k3s2; prod's copy needs it too), Velero (namespace stays covered), the health-gate
   `leaves:` (`services-agentbox` and `observability-agentbox-alerts` out,
   `tenant-agentbox` in), `docs/architecture.md`, CLAUDE.md's app list.
5. **Tests that stay in homelab-gitops.** `tests/tdd/test_agentbox.py` is ported to
   `tests/deploy/test_agentbox.py` here, except the classes that read only platform files:
   `Backups` (Velero schedules), `ContainmentDocs`, `OperatorDocs`, `HerdrMachineDocs`
   and `TestEnvironment` (homelab-gitops' own `make test` contract). Keep those in
   homelab-gitops (for example as `test_agentbox_platform.py`). From
   `test_agentbox_prod_kubeconfig.py` only `test_targets_agentbox_0s_home_volume` reads the
   StatefulSet; it is ported here as `ProdKubeconfigHome`. The rest tests
   `scripts/prod-bootstrap/` and `deploy-cloud-prod.yml` and stays. Its `STS` path must be
   re-pointed or that one test dropped at the swap. The new `RenderParity` class here and
   `test_agentbox.py`'s `FluxWiring`, `KubectlReadonly.test_the_base_build_leaves_it_out...`
   and `Alerts.test_leaf_flux_kustomization` now hold the tenant shape instead of the old
   `services-agentbox` wiring.
6. **docs/agentbox.md**: §Image names the image and digest k3s2 runs. That pin is now
   moved by this repo's CI (`deploy/k8s/components/image-*`), so the doc should name the
   channel and point here instead of a tag. Its §Decisions `node`, `resources` and
   `egress-cidrs` lines are still read by the ported tests, from the pinned homelab-gitops
   checkout. Moving docs/agentbox.md (or at least §Decisions) into this repo would stop a
   resource change needing a platform PR; that is a follow-up, not part of S3.

## Prod

The prod overlay (`deploy/k8s/agentbox-prod/`) **cannot schedule until stream S1's
capacity exists.** agentbox requests 8Gi and limits 14Gi, and the prod nodes are
`cpx21` (4 GB) since 2026-11-26 (D2; see S1's `docs/prod-capacity-hostinger.md` when it
lands). The overlay's node selector, `homelab.apj.dev/agentbox: "true"`, names a label no
prod node has, so agentbox-0 stays Pending instead of starving a cpx21. Every prod-only
value is in `deploy/k8s/agentbox-prod/values.yaml`:

| Knob | Value now | Decide with S1 |
|---|---|---|
| node selector | `homelab.apj.dev/agentbox: "true"` | label the S1 node with it, or change the selector |
| resources | requests 500m / 8Gi, limits 4 / 14Gi (k3s2's) | keep unless S1's node is smaller |
| storage class | `hcloud-volumes` (as the task asked) | **only attaches to Hetzner nodes.** A Hostinger node (D2) needs another class |
| affinity | removed (k3s2's `critical-stateful` allowlist) | add one if prod gets an allowlist |

Also before the prod stub:

- **Egress.** `deploy/k8s/agentbox-prod/egress.yaml` allows `0.0.0.0/0` except
  `169.254.169.254/32`, on every port, as asked. That also admits the prod nodes' private
  network and, with kube-router, other pods' IPs. Narrow it once the prod destinations are
  known.
- **PriorityClass `agentbox`** on prod (above).
- **tcp 22 from prod to home** for the deploy key (`docs/flux-tenants.md` §Credentials:
  prod reaches home on 443 only).
- **Image pull**: prod's kubelet pulls `git.apj.dev/lordmuffin/agentbox` over the home path
  with `agentbox-registry-pull`; check that path once the node exists.
- **Not on prod**: kubectl-readonly (k3s2's API servers) and the alerts (no
  prometheus-operator, so no PrometheusRule CRD).
- **One writer.** k3s2 and prod both run an `agentbox-0` with the same OnePasswordItems
  (the tether hub's keys, the Forgejo token, the lifeos-user push key). Two hubs sharing
  those keys at once is not something tetherd or the lifeos push were built for; decide
  whether k3s2 scales to 0 while prod runs, or which items prod gets, before both run.

## Hub instance: agentbox-hub

A second agentbox on k3s2, a **satellite of the multi-tenant Tether hub**
(`https://tetherd-hub.apj.dev`, homelab-gitops `apps/services/tetherd-hub/`), in its own
tenant and namespace beside the live one. The live instance (`agentbox`, namespace
`agentbox`, hub of `tether.apj.dev`) and everything this file lists above are not touched:
`tests/deploy` renders `agentbox`, `agentbox-lab` and `agentbox-prod` and fails if their
output changes. The instance's objects and why each differs from the live one are in
`deploy/README.md` §Hub instance; this section is only what the platform must provide.

### The stub (one, k3s2 only)

`clusters/k3s2/tenants/agentbox-hub.yaml`, listed in `clusters/k3s2/tenants/kustomization.yaml`,
`tenant-agentbox-hub` under `leaves:` in `tests/tdd/flux_health_gate_allowlist.yaml`:

```
tenant:    agentbox-hub                      (= the namespace = the file name)
cluster:   k3s2
repo:      lordmuffin/agentbox
branch:    deploy/live                       (the live channel's image, like k3s2's live overlay)
flux_path: ./deploy/flux/k3s2/hub
```

(`pod_security_enforce: baseline` and `pod_security_warn: restricted` are fine here: the pod
is non-root, drops every capability and has no hostPath. Leave them out to keep `privileged`.)

The entry the stub makes is `agentbox-hub/flux-tenant`; the Kustomization this repo applies
from `flux_path` is **`agentbox-hub`**, never `agentbox`, so it is a different object from the
live instance's wherever the two are listed. `deploy/live` carries the hub overlay only
after the release that follows this PR's merge (`deploy/README.md` §Release flow), so merge,
bump `VERSION`, tag, then wire the stub; or point the stub at `deploy/lab` to take it at once.

### Cluster-scoped objects: no new ones, besides the Namespace

| Object | For the hub instance |
|---|---|
| Namespace `agentbox-hub` | made by the stub, with `homelab.apj.dev/tenant: agentbox-hub` |
| PriorityClass `agentbox` | **reused**, already provided (section 2 above). The StatefulSet names it, the pod does not start without it. Nothing to add. |
| ClusterRole and ClusterRoleBinding `agentbox-reader` | **not needed**: the hub overlay has no kubectl-readonly component. The existing binding names `agentbox/agentbox-reader` only, so nothing changes. Do not add a subject for this namespace. |
| StorageClass `agentbox-xfs`, PV `agentbox-home-xfs` | **not used**: the home is a `local-path` claim (`agentbox-hub/values.yaml`). `agentbox-xfs` has one static PV, already bound to the live pod. |
| Secret `agentbox-ssh-pc-token` | **not needed**: no PC ssh path in the hub instance (its ServiceAccount, Role and RoleBinding are deleted from the render). |

So the platform has nothing cluster-scoped to author for this tenant. A tenant cannot make a
core `Secret` (`flux_tenant_lint` rule `secret`), and this one does not: every secret below
arrives through a `OnePasswordItem` in the tenant, as the live instance's do.

### Secrets: the 1Password items (HomeLab vault) the namespace needs

Each is its own item, prefixed `agentbox-hub-`; the overlay patches every `itemPath`, and a test
fails on any item the live render also reads, but one: `agentbox-lifeos-user-push`, which moves here
from agentbox-0 with the hourly backup. That one and `lifeos-user-readonly-deploy-key` have no
prefix; both are named in homelab-gitops `docs/lifeos-user-backup.md`. Nor has
`agentbox-tsf-forge-token`, the factory's, which every box shares.
**Items are not created here.** The Kubernetes Secret each makes is named as in the live
namespace, in the namespace `agentbox-hub`.

| 1Password item (field) | Becomes Secret | Required | New value, or may it reuse the live one's? |
|---|---|---|---|
| `agentbox-hub-tether-hmac` (`key`) | `agentbox-tether-hmac` | **yes** (volume not optional; no key, no tetherd) | **new**: `openssl rand -hex 32`. Never the live key: it signs approval decisions. |
| `agentbox-hub-tether-hub-secret` (`secret`) | `agentbox-tether-hub-secret` | no (without it tetherd runs as a plain, non-satellite tetherd) | **new**: `openssl rand -hex 32`, at least 32 bytes, not the HMAC key. The hub holds the same value (the Computer's secret from the hub's PWA, or the hub's `TETHER_SATELLITES` entry: task C). |
| `agentbox-hub-registry-pull` (`.dockerconfigjson`) | `agentbox-registry-pull` | **yes** (else ImagePullBackOff) | **may copy the value** of `agentbox-registry-pull` (a `read:package` token, nothing else), but make it its own item so it can be revoked alone. |
| `agentbox-hub-forgejo-token` (`token`) | `agentbox-forgejo-token` | **yes** (volume not optional) | **new token recommended**, scoped to what this satellite's agents may do; the live one is `lordmuffin`'s. Reusing it works. tetherd's `merge_pull_request` uses it too, so its account needs write access to a repository it is to merge in (`deploy/README.md` §Merging its own pull requests; the same for `agentbox-pc-forgejo-token`). |
| `agentbox-hub-git-ssh` (`private-key`) | `agentbox-git-ssh` | no | **new SSH key**; its public half is added in Forgejo. Reusing the live key makes the two pods one identity. |
| `agentbox-hub-anthropic-api-key` (`credential`) | `agentbox-anthropic-api-key` | no | **new or none**: with it Claude Code bills the API; without it the pod uses a subscription login made once inside the pod (`claude login`, stored on the home volume). That login is its own, so decide whose account. |
| `lifeos-user-readonly-deploy-key` (`private-key`) | `agentbox-lifeos-user-readonly` | no (without it the pod starts with LifeOS's blank personal files) | **new SSH key**, its public half a **read-only** deploy key on `lordmuffin/lifeos-user`. Never `agentbox-lifeos-user-push`'s: that one can write. With it, Andrew's personal LifeOS files are brought up to date in this pod at each start; `deploy/README.md` §Hub instance says how to take them out before anyone else gets access. |
| `agentbox-lifeos-user-push` (`private-key`) | `agentbox-lifeos-user-push` | no (without it nothing backs these files up) | **the item agentbox-0's push uses**, nothing to make. **Stop agentbox-0's push before the release that brings this**: the files have one owner. |
| `agentbox-tsf-forge-token` (`token`) | `agentbox-tsf-forge-token` | no (without it the factory's runs open no pull request) | **the item agentbox-0 uses**, nothing to make. |

Not needed, so no item (the live instance has them): `agentbox-tether-app-session`,
`agentbox-tether-seal`, `agentbox-tether-vapid`,
`agentbox-tether-satellite-andrew-gamingpc` (hub-only); `agentbox-tether-ingress` and
`LiteLLM Proxy Key - agentbox` (the Tether hub takes the ticket-to-merge factory's webhook and classifies,
§The factory's webhook; suggestions and Jev, which use the last one too, belong to the tetherd that serves
the PWA; `TETHER_LITELLM_URL` is set, without a key); `NetBird Setup Key - agentbox` (see below);
the op service account (no `tetherd
secret` requests on a satellite; the base has no volume for it).

**NetBird**: not joined (`AGENTBOX_NETBIRD=off`). The live pod's NetBird setup key puts its
peer `agentbox` in group `prod-k3s-agentbox`, which reaches the prod cluster; a satellite
other people's agents run in should not. If it ever needs the overlay: a **new** reusable key
in the NetBird dashboard, an own item `agentbox-hub-netbird-setup-key`, `NB_HOSTNAME=agentbox-hub`
(the default peer name, `agentbox`, would collide with the live peer), its own auto-group, and
traefik `:8444` egress.

### Also on the platform side

- **Flux credentials** (`docs/flux-tenants.md` §Credentials): the 1Password items
  `flux-tenant-agentbox-hub-deploy-key` (a read-only deploy key on `lordmuffin/agentbox`)
  and `flux-tenant-agentbox-hub-commit-status`.
- **The hub accepts the satellite.** A satellite dials out through Traefik (the hub's
  `tetherd-hub-ingress` already admits Traefik on 7443). The hub needs the matching secret
  and name: either a Computer added in its PWA (wire name `agentbox-hub.<tenant id>`, whose
  secret the hub keeps in its `--computers-dir`, an `emptyDir` today, so it is lost at a hub
  restart: make that directory persistent first) or an entry
  `agentbox-hub=<file of agentbox-hub-tether-hub-secret>` in the hub's `TETHER_SATELLITES`
  (plain name, operator tenant). The overlay says `TETHER_SATELLITE_NAME=agentbox-hub`;
  for the first form change that one value to the wire name the sheet shows
  (`agentbox-hub/satellite.yaml`).
- **Velero** covers a namespace by name or label; check `agentbox-hub` is in or out on
  purpose (the home claim is `local-path`, so no `agentbox-xfs` cutover applies to it).
- **Nothing to reflect**: no `tetherd-server-tls`, so `traefik-tether-mtls`'s namespace list
  does not name `agentbox-hub`. **Nothing for Prometheus**: the alerts component is not in
  this overlay.
- `kubectl` read-only on k3s2 (2026-12-20): `lxc-k3s2-agent-a` is `critical-stateful`, 4%
  CPU used, 30% CPU and 61% memory requested of 13824Mi allocatable. The pod requests 250m
  and 3Gi, limits 4 and 10Gi (2 and 8Gi until the Claude Code 2.1.354 PR).

## PC instance: agentbox-pc

A second coding satellite of the same hub, on Andrew's gaming PC (`andrew-gamingpc`). What it is and
how it differs from agentbox-hub: `deploy/README.md` §PC instance. The platform's side is
homelab-gitops `docs/agentbox.md` §Third instance (the bring-up, in order) and
`docs/node-scheduling.md` §agentbox-pc on andrew-gamingpc (the exception to the critical-stateful
allowlist; the node does not get that label).

### The stub (k3s2 only)

`clusters/k3s2/tenants/agentbox-pc.yaml`, suspended until the items, the deploy key and a release that
carries `deploy/flux/k3s2/pc` exist:

```
tenant:    agentbox-pc                       (= the namespace = the file name)
cluster:   k3s2
repo:      lordmuffin/agentbox
branch:    deploy/live                       (each release, when agentbox-hub takes it)
flux_path: ./deploy/flux/k3s2/pc
```

The Kustomization applied from `flux_path` is **`agentbox-pc`**. Unsuspending the stub before
`deploy/live` holds that directory only makes the entry fail; merging this repo's side alone starts
nothing.

**Nothing new is cluster-scoped besides the Namespace** `agentbox-pc`, which the stub makes: PriorityClass
`agentbox` is reused, and there is no ClusterRole, StorageClass, PV or core Secret, as for
agentbox-hub.

### The 1Password items (HomeLab vault)

None is made here. None is shared with another instance, except the factory's forge token. Fields and
values: `deploy/README.md` §PC instance and §The factory.

- For the pod, required: `agentbox-pc-tether-hmac`, `agentbox-pc-registry-pull`,
  `agentbox-pc-forgejo-token`. `agentbox-pc-tether-hub-secret` is optional for the pod, but the hub
  does not start without it.
- Optional for the pod, but to be made before its first start: `agentbox-pc-git-ssh`. A missing item
  never blocks the pod (the volume is optional), but sessions then cannot push over ssh, and what
  was not pushed is lost with the PC. The command and where its public half goes: homelab-gitops
  `docs/agentbox.md` §Third instance.
- For the pod, optional: `agentbox-pc-anthropic-api-key`.
- For the ticket-to-merge factory, optional and **already there, nothing to make**:
  `agentbox-tsf-forge-token`, the item agentbox-0 uses and agentbox-hub too. Not the webhook secret and not the
  classifier's key: those are the hub's.
- For Flux: `flux-tenant-agentbox-pc-deploy-key` (a read-only deploy key on `lordmuffin/agentbox`)
  and `flux-tenant-agentbox-pc-commit-status`.
- None for Andrew's personal LifeOS files: this instance does not have them, so
  `lifeos-user-readonly-deploy-key` and `agentbox-lifeos-user-push` stay agentbox-hub's.

### The hub's side

The hub lists `agentbox-pc=<file of agentbox-pc-tether-hub-secret>` in its `TETHER_SATELLITES` (plain
name, operator tenant). The pod says `TETHER_SATELLITE_NAME=agentbox-pc`; the two must match.

### The factory's webhook

It goes to the **Tether hub** and to no box (`deploy/README.md` §The factory). Both boxes take their runs from
the hub over the stream they already hold, so nothing is routed to them. The platform's side is homelab-gitops
branch `feat/hub-takes-tickets`: the hub takes the tickets (`TETHER_TSF_HAND_OUT`, the webhook secret, the
classifier and its key, the repositories by name) and `POST https://tether-app.apj.dev/v1/ingress/events/forgejo`
goes to the hub. In this order:

1. the hub runs a Tether with #801 and #811. It is always updated before the boxes;
2. `feat/hub-takes-tickets` is applied, and the route goes to the hub. Tickets now wait in its line;
3. the agentbox release that carries this. The other way round a ticket reaches a box that no longer answers
   webhooks, and Forgejo does not send it again.

After it, nothing on the platform needs to know `agentbox-pc` for the webhook: Secret `tetherd-server-tls` need
not be reflected into that namespace any more, and Service `agentbox` and policy `agentbox-ingress` are gone from
it (Flux prunes them, with the items `agentbox-tether-ingress` and `litellm-proxy-key`; the 1Password items stay).

### What the node must know

- Requests 2 CPU and 3Gi, limits 8 CPU and 12Gi, beside the Forgejo runners.
- No `gaming` toleration: a restarted pod waits while Andrew plays, a running one stays.
- The PodDisruptionBudget (`maxUnavailable: 0`) is there as on every agentbox, so a `kubectl drain` of
  the PC waits for the pod to be deleted by hand.
- Two `local-path` claims on its disk, `home-agentbox-0` (20Gi) and `agentbox-cache` (15Gi), sizes
  nominal. The home is replaceable: sessions push often, and unpushed work, the Claude login and
  transcripts are lost with the PC. `agentbox-cache` is annotated `prune: disabled`, so removing the
  tenant leaves it to be deleted by hand; Velero skips the pod's `cache` volume.
