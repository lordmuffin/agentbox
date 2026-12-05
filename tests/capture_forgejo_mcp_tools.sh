#!/usr/bin/env bash
# Regenerates tests/fixtures/forgejo-mcp-tools.json from a real `tools/list` over stdio.
# Run it after bumping FORGEJO_MCP_VERSION/FORGEJO_MCP_SHA256 in the Dockerfile, then commit
# the fixture and forgejo-mcp-read-tools.txt. Needs curl, sha256sum, python3 and jq.
#
# It downloads the Dockerfile's pinned binary, checks the sha256, and sends `initialize`,
# `notifications/initialized` and `tools/list` to `forgejo-mcp stdio`. v0.0.7 asks the server
# for /api/v1/version at startup, so it needs a reachable Forgejo that allows anonymous reads
# and a non-empty token (a single space; the server never checks it). git.apj.dev requires
# sign-in, so the default is https://codeberg.org. Nothing is called beyond that one request;
# the tool list is static. Override with SERVER=... if codeberg is unreachable.
#
# Usage: tests/capture_forgejo_mcp_tools.sh [BINARY]   (BINARY skips the download)
set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
out=$root/tests/fixtures/forgejo-mcp-tools.json
server=${SERVER:-https://codeberg.org}

arg() { sed -n "s/^ARG $1=//p" "$root/Dockerfile"; }
version=$(arg FORGEJO_MCP_VERSION)
sha256=$(arg FORGEJO_MCP_SHA256)

bin=${1:-}
if [[ -z $bin ]]; then
  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' EXIT
  bin=$tmp/forgejo-mcp
  curl -fsSLo "$bin" "https://github.com/raohwork/forgejo-mcp/releases/download/v${version}/forgejo-mcp.linux.amd64"
  echo "${sha256}  ${bin}" | sha256sum -c -
  chmod 0755 "$bin"
fi

python3 -I - "$bin" "$server" "$version" "$out" <<'PY'
import json, os, subprocess, sys

binary, server, version, out = sys.argv[1:]
env = dict(os.environ, FORGEJOMCP_SERVER=server, FORGEJOMCP_TOKEN=" ")
proc = subprocess.Popen([binary, "stdio"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL, env=env, text=True)

def send(msg):
    proc.stdin.write(json.dumps(msg) + "\n")
    proc.stdin.flush()

def recv(want_id):
    for line in proc.stdout:
        msg = json.loads(line)
        if msg.get("id") == want_id:
            return msg
    raise SystemExit("forgejo-mcp closed stdout before answering id %s" % want_id)

send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
      "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                 "clientInfo": {"name": "capture", "version": "0"}}})
recv(1)
send({"jsonrpc": "2.0", "method": "notifications/initialized"})
tools, cursor, n = [], None, 2
while True:
    send({"jsonrpc": "2.0", "id": n, "method": "tools/list",
          "params": {"cursor": cursor} if cursor else {}})
    res = recv(n)
    if "error" in res:
        raise SystemExit("tools/list failed: %s" % res["error"])
    tools += res["result"]["tools"]
    cursor = res["result"].get("nextCursor")
    n += 1
    if not cursor:
        break
proc.stdin.close()
proc.terminate()

rows = [{"name": t["name"], "readOnlyHint": (t.get("annotations") or {}).get("readOnlyHint")}
        for t in tools]
rows.sort(key=lambda r: r["name"])
with open(out, "w") as f:
    json.dump({"version": version, "tools": rows}, f, indent=2)
    f.write("\n")
print("wrote %d tools to %s" % (len(rows), out))
PY

# The read list the image ships (README §Forgejo MCP): tools the server marks read-only, or,
# if it sets no hints at all, names starting list_, get_ or search_. Review its diff by hand.
jq -r '.tools | if any(.readOnlyHint != null) then map(select(.readOnlyHint == true))
       else map(select(.name | test("^(list|get|search)_"))) end | .[].name' "$out" \
  | sort >"$root/forgejo-mcp-read-tools.txt"
echo "wrote $(wc -l <"$root/forgejo-mcp-read-tools.txt") read tools to $root/forgejo-mcp-read-tools.txt"
