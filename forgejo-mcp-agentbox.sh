#!/usr/bin/env bash
# forgejo-mcp-agentbox: runs forgejo-mcp over stdio for Claude Code, with the Forgejo token
# read from a mounted secret file (README §Forgejo MCP). Claude Code registers this script
# as the MCP server's command, so the token stays out of ~/.claude.json, argv and logs.
#
#   AGENTBOX_FORGEJO_URL              Forgejo to talk to (default https://git.apj.dev)
#   AGENTBOX_FORGEJO_MCP_TOKEN_FILE   token file (default /run/secrets/agentbox/forgejo-mcp-token/token)
#
# A missing, unreadable or empty token file is one line on stderr and exit 1, before the
# server starts. Otherwise it execs `forgejo-mcp stdio` with the token in its environment
# only, so stdin and stdout pass straight through and nothing else writes to stdout.
set -euo pipefail

url=${AGENTBOX_FORGEJO_URL:-https://git.apj.dev}
file=${AGENTBOX_FORGEJO_MCP_TOKEN_FILE:-/run/secrets/agentbox/forgejo-mcp-token/token}

token=
if [[ -f $file && -r $file ]]; then
  token=$(<"$file") || token=
fi
# Strip surrounding whitespace (a trailing newline, mostly).
token=${token#"${token%%[![:space:]]*}"}
token=${token%"${token##*[![:space:]]}"}
if [[ -z $token ]]; then
  echo "forgejo-mcp-agentbox: no token at $file" >&2
  exit 1
fi

export FORGEJOMCP_SERVER=$url
export FORGEJOMCP_TOKEN=$token
exec forgejo-mcp stdio
