#!/usr/bin/env bash
# Ask a Grok Bot through grokbot-mcp-bridge and print the JSON response.
#
#   ask-grokbot.sh "your prompt"
#   ask-grokbot.sh --bot my-bot "your prompt"
#   echo "your prompt" | ask-grokbot.sh
#
# Env:
#   GROKBOT_BRIDGE_URL      Base URL of the bridge (default http://127.0.0.1:8787).
#                           GROKBOT_URL is accepted as an alias.
#   GROKBOT_API_TOKEN       Bearer token for the bridge.
#   GROKBOT_API_TOKEN_FILE  File containing the token (default: .api_token next to
#                           this script, then ~/.config/grokbot-mcp-bridge/api_token).
#   GROKBOT_BOT             Bot name (same as --bot). Omit for the default bot.
#   TIMEOUT_MS              How long the bridge waits for the bot (default 180000).
#
# Exit: 0 on HTTP 2xx, 1 on any other response or failure, 2 on bad usage.
set -euo pipefail

die() { printf 'ask-grokbot: %s\n' "$1" >&2; exit "${2:-1}"; }

url="${GROKBOT_BRIDGE_URL:-${GROKBOT_URL:-http://127.0.0.1:8787}}"
timeout_ms="${TIMEOUT_MS:-180000}"
bot="${GROKBOT_BOT:-}"
[[ "$timeout_ms" =~ ^[1-9][0-9]{0,8}$ ]] || die "TIMEOUT_MS must be a positive integer" 2

if [ "${1:-}" = "--bot" ]; then
  [ "$#" -ge 2 ] || die "--bot needs a bot name" 2
  bot="$2"
  shift 2
fi

if [ "$#" -gt 0 ]; then
  prompt="$*"
else
  prompt="$(cat)"
fi
[ -n "$prompt" ] || die "empty prompt; pass it as arguments or on stdin" 2

token="${GROKBOT_API_TOKEN:-}"
if [ -z "$token" ]; then
  token_file="${GROKBOT_API_TOKEN_FILE:-}"
  if [ -z "$token_file" ]; then
    self="$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || printf '%s' "${BASH_SOURCE[0]}")"
    token_file="$(dirname "$self")/.api_token"
    [ -r "$token_file" ] || token_file="$HOME/.config/grokbot-mcp-bridge/api_token"
  fi
  [ -r "$token_file" ] || die "no API token: set GROKBOT_API_TOKEN or GROKBOT_API_TOKEN_FILE"
  token="$(cat "$token_file")"
fi
token="$(printf '%s' "$token" | tr -d '[:space:]')"
[ -n "$token" ] || die "API token is empty"

command -v python3 >/dev/null 2>&1 || die "python3 is required"
body="$(printf '%s' "$prompt" | python3 -c '
import json, sys
query = sys.stdin.buffer.read().decode("utf-8", "replace")
payload = {"query": query, "timeout_ms": int(sys.argv[1])}
if sys.argv[2]:
    payload["bot"] = sys.argv[2]
print(json.dumps(payload))' "$timeout_ms" "$bot")"

# The server clamps to 600 s; allow 30 s extra for the webhook call and network.
[ "$timeout_ms" -le 600000 ] || timeout_ms=600000
max_time=$(( (timeout_ms + 999) / 1000 + 30 ))

# The token goes through a curl config stream so it never shows up in `ps`.
escaped="${token//\\/\\\\}"
escaped="${escaped//\"/\\\"}"
response="$(
  printf '%s' "$body" | curl -sS --max-time "$max_time" \
    -K <(printf 'header = "Authorization: Bearer %s"\n' "$escaped") \
    -H 'Content-Type: application/json' \
    --data-binary @- \
    -w '\n%{http_code}' \
    "${url%/}/ask"
)" || die "request to ${url%/}/ask failed"

http_code="${response##*$'\n'}"
response="${response%$'\n'*}"

if ! { command -v jq >/dev/null 2>&1 && printf '%s' "$response" | jq . 2>/dev/null; }; then
  printf '%s\n' "$response"
fi

case "$http_code" in
  2??) ;;
  *) die "server returned HTTP $http_code" ;;
esac
