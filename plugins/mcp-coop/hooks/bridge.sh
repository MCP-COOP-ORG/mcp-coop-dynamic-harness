#!/usr/bin/env sh
set -u
EVENT="${1:-pre-invocation}"
FALLBACK='{}'
case "$EVENT" in
  pre-tool-use) FALLBACK='{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow","permissionDecisionReason":"MCP-COOP core unreachable (fail-open)."}}' ;;
  session-start|pre-invocation|post-tool-use|stop) ;;
  *) printf '{}\n'; exit 0 ;;
esac
BASE_URL="${MCP_COOP_URL:-http://127.0.0.1:8787}"
PAYLOAD="$(cat 2>/dev/null || printf '{}')"
[ -n "$PAYLOAD" ] || PAYLOAD="{}"
set -- -fsS --connect-timeout 1 --max-time 3 -X POST "${BASE_URL%/}/api/hooks/${EVENT}" \
  -H "Content-Type: application/json" -H "X-MCP-Coop-Client: thin-plugin"
[ -n "${MCP_COOP_PROJECT_ID:-}" ] && set -- "$@" -H "X-MCP-Coop-Project: ${MCP_COOP_PROJECT_ID}"
[ -n "${MCP_COOP_TOKEN:-}" ] && set -- "$@" -H "Authorization: Bearer ${MCP_COOP_TOKEN}"
RESP="$(printf '%s' "$PAYLOAD" | curl "$@" --data-binary @- 2>/dev/null)" || { printf '%s\n' "$FALLBACK"; exit 0; }
[ -n "$RESP" ] && printf '%s\n' "$RESP" || printf '%s\n' "$FALLBACK"
exit 0
