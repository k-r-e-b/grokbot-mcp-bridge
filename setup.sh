#!/usr/bin/env bash
# Quickstart helper: creates .api_token and bots.json if they don't exist.
# Never prints secret values.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
umask 077

command -v python3 >/dev/null 2>&1 || { echo "python3 is required" >&2; exit 1; }

if [ ! -f .api_token ]; then
  python3 -c 'import secrets; print(secrets.token_hex(32))' > .api_token
  echo "Created .api_token (clients authenticate with this bearer token)."
else
  echo ".api_token already exists; leaving it unchanged."
fi
chmod 600 .api_token

if [ ! -f bots.json ]; then
  cp bots.example.json bots.json
  chmod 600 bots.json
  echo "Created bots.json from bots.example.json. Edit it: set each webhook_url and signing secret."
else
  echo "bots.json already exists; leaving it unchanged."
fi

echo
echo "Next steps:"
echo "  1. Edit bots.json (webhook URLs) and save each webhook signing secret to the file named by signing_secret_file (chmod 600)."
echo "  2. Run the tests:   python3 -m unittest -v test_wrapper.py"
echo "  3. Start it:        BOTS_CONFIG_FILE=bots.json API_TOKEN_FILE=.api_token CALLBACK_BASE_URL=http://<host-reachable-by-the-routine>:8787 python3 server.py"
echo "  4. Check health:    curl http://127.0.0.1:8787/health"
echo "See README.md for systemd, Tailscale Funnel and Claude setup."
