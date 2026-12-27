# grokbot-mcp-bridge

A small, self-contained bridge that lets **Claude Chat, Claude Code, or any MCP/HTTP client** talk to your **Grok Bot webhook routines synchronously**.

Grok Bot webhook routines are asynchronous: a webhook call starts a run and returns immediately, without the answer. This bridge triggers the webhook, waits for the routine to call back with its answer, and returns that answer to the caller in the same request. It exposes:

- a **remote MCP server** at `POST /mcp` (Streamable HTTP, stateless) with the tools `list_bots`, `ask_bot` and `get_result`;
- a **REST API**: `POST /ask`, `GET /result/<request_id>`, `GET /health`;
- **multiple bots** from one `bots.json`, so adding a bot is one config entry.

Python 3 standard library only (3.9+). No dependencies, no database.

## Quickstart

```bash
git clone https://github.com/<your-account>/grokbot-mcp-bridge.git
cd grokbot-mcp-bridge

./setup.sh                 # creates .api_token and bots.json (from bots.example.json)
$EDITOR bots.json          # set each bot's webhook_url
# save each webhook's signing secret into the file named by signing_secret_file:
umask 077 && printf '%s' '<signing-secret-from-the-webhook-settings>' > .webhook_signing_secret

python3 -m unittest -v test_wrapper.py   # optional: run the tests

BOTS_CONFIG_FILE="$PWD/bots.json" \
API_TOKEN_FILE="$PWD/.api_token" \
CALLBACK_BASE_URL="http://<address-the-routine-can-reach>:8787" \
python3 server.py
```

Check it: `curl http://127.0.0.1:8787/health` → `{"ok": true}`.

## Architecture

```
Claude ──POST /mcp (ask_bot) or /ask──▶ bridge ──signed POST──▶ bot webhook ──▶ routine
   ▲                                     │                                        │
   └──────── answer in same response ────┴──────── POST /callback ◀───────────────┘
```

1. The client calls `ask_bot` (MCP) or `POST /ask` with a query and optional bot name. The bridge keeps the connection open.
2. The bridge picks the bot from `bots.json`, signs a payload containing `request_id`, `query`, `callback_url` and a one-time `callback_token`, and POSTs it to that bot's webhook.
3. The routine does the work and POSTs the answer to `callback_url` (`/callback`), authenticating with the `callback_token`.
4. The waiting request returns the answer. If the routine takes longer than `timeout_ms`, the caller gets the `request_id` and can fetch the answer later with `get_result` or `GET /result/<request_id>`.

State is in memory only: a restart loses pending requests and stored results.

**The routine must be able to reach `CALLBACK_BASE_URL`.** If the routine runs in the cloud and cannot reach your private network, use a publicly reachable HTTPS URL, for example the Tailscale Funnel URL described below (the `/callback` endpoint is protected by per-request one-time tokens).

## Configuration

### Environment variables

See [`.env.example`](.env.example).

| Variable | Default | Meaning |
|---|---|---|
| `PORT` | `8787` | Listen port; binds `0.0.0.0` |
| `BOTS_CONFIG_FILE` | `bots.json` | Multi-bot config file (reloaded automatically when it changes) |
| `API_TOKEN` / `API_TOKEN_FILE` | required | Bearer token required by `/mcp`, `/ask` and `/result` |
| `CALLBACK_BASE_URL` | `http://127.0.0.1:<PORT>` | Base of the `callback_url` sent to routines |
| `RESULT_TTL_SECONDS` | `3600` | How long results are kept |
| `WEBHOOK_URL` | | Single-bot fallback, used only if no bots file exists |
| `WEBHOOK_SIGNING_SECRET` / `WEBHOOK_SIGNING_SECRET_FILE` | | Signing secret for the single-bot fallback |

The `_FILE` variants take precedence. Whitespace around secrets is stripped.

### `bots.json`

Copy [`bots.example.json`](bots.example.json):

```json
{
  "default_bot": "default",
  "bots": {
    "default": {
      "description": "General-purpose Grok Bot webhook assistant",
      "webhook_url": "https://api2.cursor.sh/automations/webhook/<webhook-id>",
      "signing_secret_file": ".webhook_signing_secret",
      "signature_header": "X-Webhook-Signature"
    }
  }
}
```

| Field | Required | Meaning |
|---|---|---|
| `default_bot` | no | Bot used when the caller doesn't name one (defaults to the first bot) |
| `description` | no | Shown by `list_bots` |
| `webhook_url` | yes | The bot routine's webhook URL |
| `signing_secret_file` | yes* | File holding the webhook signing secret. Relative paths are resolved from the directory of `bots.json` |
| `signing_secret` | yes* | Inline secret, if you don't want a separate file (*one of the two) |
| `signature_header` | no | Header carrying the signature (default `X-Webhook-Signature`) |

`bots.json` is re-read whenever its modification time changes, so you can add or remove bots without restarting. If an edited file is invalid, the bridge logs a warning and keeps the last good configuration. Secret files are read on every call, so rotating a secret needs no restart. Keep `bots.json` and secret files `chmod 600` and out of version control (they are gitignored).

## Routine prompt template

Each bot needs a webhook-triggered routine that answers and calls back. Paste something like this into the bot as the routine's instructions:

```text
You are triggered by a webhook. The webhook payload is JSON with:
  request_id, query, callback_url, callback_token

1. Treat "query" as the user's request and do the work.
2. When done, POST the result to callback_url:
     curl -sS -X POST "$callback_url" \
       -H "Authorization: Bearer $callback_token" \
       -H "Content-Type: application/json" \
       -d '{"request_id": "<request_id>", "status": "ok", "result": "<your answer>"}'
   If you cannot complete the request, use "status": "error" and put the reason in "error".
3. Always send exactly one callback, even on failure. Do not include secrets in the result.
```

## MCP endpoint

`POST /mcp` speaks JSON-RPC 2.0 over Streamable HTTP and requires `Authorization: Bearer <API_TOKEN>`. `GET /mcp` returns `405` (the server is stateless and has no server-initiated stream).

| Method | Behaviour |
|---|---|
| `initialize` | Returns the client's `protocolVersion` (or `2025-03-26`), `capabilities: {"tools": {}}`, `serverInfo` |
| notifications (no `id`) | `202 Accepted`, empty body |
| `ping` | `{}` |
| `tools/list` | The three tools below |
| `tools/call` | `{"content": [{"type": "text", "text": "..."}], "isError": false}` |

Tools:

| Tool | Arguments | Result |
|---|---|---|
| `list_bots` | none | Configured bot names, descriptions and the default bot (never webhook URLs or secrets) |
| `ask_bot` | `query` (required), `bot` (optional), `timeout_ms` (optional, default 180000, max 600000) | The bot's answer. On timeout, an error result containing the `request_id` to poll with `get_result` |
| `get_result` | `request_id` (required) | JSON with `status` (`pending`, `ok`, `error`) and the result |

Try it with curl:

```bash
curl -sS https://<your-host>.<your-tailnet>.ts.net/mcp \
  -H "Authorization: Bearer $(cat .api_token)" \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"list_bots","arguments":{}}}'
```

## REST endpoints

| Endpoint | Auth | Responses |
|---|---|---|
| `GET /health` | none | `200 {"ok": true}` |
| `POST /ask` | API token | `200` result, `404` unknown bot, `502` webhook failed, `504` timed out |
| `POST /callback` | one-time callback token | `200`, `400`, `401`, `409` already completed |
| `GET /result/<request_id>` | API token | `200` pending/ok/error, `404` unknown or expired |

`/ask` takes `{"query": "...", "bot": "optional-name", "timeout_ms": 180000}`. `timeout_ms` is clamped to 600000. A routine that reports `"status": "error"` still produces HTTP 200, so check `status` in the body. On timeout the body is `{"request_id": ..., "bot": ..., "status": "timeout", "poll_url": "/result/..."}`.

`/callback` takes:

```json
{"request_id": "...", "status": "ok", "result": "any JSON value", "error": "optional"}
```

- `status` is `ok` (default) or `error`; other values get `400`.
- Without a `result` key, the whole body minus `request_id` and `callback_token` is stored as the result.
- Only the first callback counts; later ones get `409`.

Bodies over 1 MiB get `413`; chunked bodies get `411`.

## Deploy with systemd

[`deploy/grokbot-mcp-bridge.service`](deploy/grokbot-mcp-bridge.service) is a template with `<service-user>` and `<install-dir>` placeholders.

```bash
sudo useradd --system --home /opt/grokbot-mcp-bridge --shell /usr/sbin/nologin grokbot   # optional dedicated user
sudo mkdir -p /opt/grokbot-mcp-bridge
sudo cp -r server.py bots.json .api_token .webhook_signing_secret ask-grokbot.sh /opt/grokbot-mcp-bridge/
sudo chown -R grokbot:grokbot /opt/grokbot-mcp-bridge
sudo chmod 600 /opt/grokbot-mcp-bridge/{bots.json,.api_token,.webhook_signing_secret}

sed -e 's|<service-user>|grokbot|g' -e 's|<install-dir>|/opt/grokbot-mcp-bridge|g' \
  deploy/grokbot-mcp-bridge.service | sudo tee /etc/systemd/system/grokbot-mcp-bridge.service
# Edit CALLBACK_BASE_URL in the unit to an address the routines can reach.
sudo systemctl daemon-reload
sudo systemctl enable --now grokbot-mcp-bridge
curl http://localhost:8787/health
```

## Public HTTPS with Tailscale Funnel (for Claude Chat)

Claude Chat runs in the cloud and cannot reach a private tailnet, so the MCP endpoint needs a public HTTPS URL. Tailscale Funnel provides one without opening firewall ports:

```bash
sudo tailscale funnel status          # check nothing is already served on 443
sudo tailscale funnel --bg 8787       # serves https://<your-host>.<your-tailnet>.ts.net -> localhost:8787
sudo tailscale funnel status
```

If Funnel is not enabled for your tailnet, Tailscale prints a URL to enable it. If port 443 is already used, serve on another port instead: `sudo tailscale funnel --bg --https=8443 8787` (URL `https://<your-host>.<your-tailnet>.ts.net:8443`).

Your MCP endpoint is then `https://<your-host>.<your-tailnet>.ts.net/mcp`.

Keep the bridge port itself closed to the public internet (Funnel proxies locally), e.g. with `ufw` allowing the port only on `tailscale0`.

## Connect from Claude Chat

1. In Claude, open **Settings → Connectors → Add custom connector**.
2. **URL:** `https://<your-host>.<your-tailnet>.ts.net/mcp`
3. **Authentication:** choose the API key / bearer option (or request headers) and send `Authorization: Bearer <contents of .api_token>`.
4. Save, enable the connector in a chat, and ask Claude to "list the Grok Bots" or "ask the default bot ...".

Claude gets three tools: `list_bots`, `ask_bot`, `get_result`.

## Connect from Claude Code

Over MCP (works over the tailnet or the public Funnel URL):

```bash
claude mcp add --transport http grokbot https://<your-host>.<your-tailnet>.ts.net/mcp \
  --header "Authorization: Bearer <contents of .api_token>"
```

Over REST with the helper script (needs `bash`, `curl` and `python3`):

```bash
export GROKBOT_BRIDGE_URL=http://<your-host>.<your-tailnet>.ts.net:8787
export GROKBOT_API_TOKEN_FILE=/path/to/.api_token
./ask-grokbot.sh "What changed in the last release?"
./ask-grokbot.sh --bot research "Summarise today's notes"
git diff | ./ask-grokbot.sh
TIMEOUT_MS=600000 ./ask-grokbot.sh "Something slow"
```

The script prints the JSON response and exits non-zero if the HTTP status is not 2xx. Claude Code's Bash tool stops a command after 2 minutes by default; use a longer tool timeout or lower `TIMEOUT_MS`.

## Security

- **Authentication:** `/mcp`, `/ask` and `/result` require the bearer token. Anyone with the token can trigger your bots, so treat it like a password and rotate it by replacing the file and restarting.
- **Transport:** the bridge speaks plain HTTP. Use Tailscale (encrypted within the tailnet) or Tailscale Funnel / a TLS reverse proxy for anything public. There is no rate limiting.
- **Secrets:** keep them in `chmod 600` files and out of version control. The server never logs tokens, headers, bodies or query strings. `list_bots` never reveals webhook URLs or secrets.
- **Callback tokens:** each request gets its own random 256-bit token, valid for completing that request once. Unknown ids and wrong tokens get the same `401`. All token checks are constant-time.
- **Webhook signature:** Stripe-style, over the exact bytes of the body:

  ```
  X-Webhook-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>." + raw_body)>
  ```

## License

MIT
