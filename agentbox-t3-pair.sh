#!/usr/bin/env bash
# agentbox-t3-pair: print one fresh pairing link for this box's T3 Code, and nothing else (README §T3 Code).
# Andrew runs it from outside:
#
#   kubectl -n agentbox-pc exec agentbox-0 -c agentbox -- agentbox-t3-pair
#
# The link signs a device in as its owner, works once and ends after 5 minutes. `kubectl exec` output is
# in no log. What an agent runs is in its transcript, so it refuses inside a Claude session: that is
# against accidents, not a lock (the agent is the same user).
set -euo pipefail

fail() { echo "agentbox-t3-pair: $*" >&2; exit 1; }

bin=${AGENTBOX_T3CODE_BIN:-/opt/t3code/t3}
url=${AGENTBOX_T3CODE_URL:-}

[[ -z ${CLAUDECODE:-} ]] || fail "not from an agent's session: the link would be in its transcript"
[[ ${AGENTBOX_T3CODE:-off} == on ]] || fail "T3 Code is off in this box (AGENTBOX_T3CODE)"
[[ $url =~ ^https://[a-z0-9.-]+$ ]] || fail "AGENTBOX_T3CODE_URL is not an https address"
# shellcheck disable=SC2016  # the $ are the inner bash's
timeout 5 bash -c 'exec 3<>"/dev/tcp/$1/$2"' _ "${AGENTBOX_T3CODE_ADDR:-}" "${AGENTBOX_T3CODE_PORT:-3773}" 2>/dev/null \
  || fail "T3 Code is not running; the pod's log has lines with \"t3code\""

export T3CODE_HOME=$HOME/.t3code-server T3CODE_TELEMETRY_ENABLED=false
link=$(timeout 30 "$bin" auth pairing create --base-url "$url" --json 2>/dev/null </dev/null | jq -er .pairUrl 2>/dev/null) \
  || fail "T3 Code made no link"
[[ $link == "$url/pair#token="?* ]] || fail "T3 Code's answer was not a link for $url"
printf '%s\n' "$link"
