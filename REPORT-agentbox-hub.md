# REPORT: agentbox-hub (task B)

PR: https://git.apj.dev/lordmuffin/agentbox/pulls/186 (`feat/agentbox-hub-overlay` into `main`), open, not merged. Label `review-me` exists on the repo and is applied. Two commits, both `feat:`; this report is not committed.

## Decisions
- **Collision**: a second namespace, base names reused (pod `agentbox-hub/agentbox-0`), and no new cluster-scoped object but the Namespace. PriorityClass `agentbox` reused; no ClusterRole/binding, no xfs StorageClass/PV (home is 40Gi `local-path`), no ssh-pc token Secret.
- **Entry**: `deploy/flux/k3s2/hub/`, Kustomization `agentbox-hub`; stub for task C: tenant `agentbox-hub`, branch `deploy/live`, flux_path `./deploy/flux/k3s2/hub` (PLATFORM-HANDOFF.md §Hub instance).
- **Node**: `lxc-k3s2-agent-a`; 250m/3Gi requested, 2 CPU/8Gi limit (the live 8Gi would not fit: 8462Mi of 13824Mi already requested).
- **Satellite name**: `agentbox-hub` in the overlay; for a Computer added in the hub's PWA it must become `agentbox-hub.<tenant id>` from the sheet's env block (one value, `satellite.yaml`).
- **Egress**: a subset of the base's rules; the hub rides the existing Traefik `:8443` rule, no VIP ipBlock (kube-router matches after DNAT).
- **Dropped** with reasons in deploy/README.md: proxy listener, hub-only settings, TSF/arena, suggestions/Jev/litellm, PC ssh, NetBird, lifeos push, kubectl-readonly, alerts. No tether-mcp sidecar exists in this repo's base.
- Six own `agentbox-hub-*` items; list in the PR body, README and handoff.

## Surprises
- The worktree started on a stale commit with no `deploy/`; I reset the (empty) branch to `origin/main`.
- kustomize panics on several `$patch: delete` documents in one patch file, so the deletes are one inline patch each.
- A strategic-merge `null` leaves the annotation `"null"` and does not match the port, so those removals are JSON-patch ops in `values.yaml`.
- Main's `image-live` pin is v0.3.81 (tether v1.2.12) but live runs v0.4.60; on `deploy/live` CI rewrites it, so the hub gets tether v1.12.0 against a v1.11.1 hub.
- The live pod has items and a tether-mcp sidecar this repo's base lacks (homelab-gitops is ahead); not touched.
- CORRECTION (2026-12-20): I first wrote that the hub keeps PWA-added Computers' secrets in an `emptyDir`. homelab-gitops main (c4e2e69a) has `TETHER_COMPUTERS_DIR=/data/computers` on the data volume, so they persist. My earlier read came from an older pinned copy of its docs. PR text and satellite.yaml/PLATFORM-HANDOFF.md were fixed to match.

## Verified
- `tests/deploy`: 136 OK, none skipped (kustomize on PATH, HOMELAB_GITOPS = archive of homelab-gitops at the pinned f2fca98). 18 are new (`HubInstance`).
- `flux_tenant_lint` k3s2: 77 objects, 0 violations; prod: 28, 0.
- live/lab/prod renders `cmp`-identical to `origin/main`.
- read-only `kubectl`: node labels, capacity, requests, the live pod's image and node.

## Could not verify
- Anything applied: no server dry-run, no pod start, no `local-path` writability on agent-a.
- That Traefik `:8443` carries the hub from this namespace's pod.
- That a v1.12.0 satellite works with the v1.11.1 hub, and that the hub accepts the name and `TETHER_HUB_SESSIONS` end to end (docs and config code only).
- Without `TETHER_ARENA`, no `tether` MCP server is registered for Claude here.
- Sizes are node-figure estimates, not measurements.
