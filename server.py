#!/usr/bin/env python3
"""grokbot-mcp-bridge: synchronous MCP + HTTP bridge in front of async Grok Bot webhook routines.

Clients call POST /mcp (MCP Streamable HTTP, tools: list_bots, ask_bot,
get_result) or POST /ask. The bridge triggers the chosen bot's webhook and
holds the response open until the bot's routine delivers its answer to
POST /callback. GET /result/<request_id> returns results that arrived later.

Bots are configured in bots.json (BOTS_CONFIG_FILE), reloaded automatically
when the file changes. Without a bots file, a single "default" bot is built
from WEBHOOK_URL + WEBHOOK_SIGNING_SECRET(_FILE).

Python 3 standard library only.
"""

import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SERVER_NAME = "grokbot-mcp-bridge"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
DEFAULT_PORT = 8787
DEFAULT_TTL_SECONDS = 3600
DEFAULT_TIMEOUT_MS = 180_000
MAX_TIMEOUT_MS = 600_000
WEBHOOK_TIMEOUT_SECONDS = 20
MAX_BODY_BYTES = 1024 * 1024
MAX_DRAIN_BYTES = 8 * MAX_BODY_BYTES
DEFAULT_SIGNATURE_HEADER = "X-Webhook-Signature"
DEFAULT_BOTS_FILE = "bots.json"


class ConfigError(Exception):
    pass


def _read_secret_file(path, label):
    try:
        with open(path, encoding="utf-8") as fh:
            value = fh.read().strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(
            f"cannot read {label} ({path}): {type(exc).__name__}"
        ) from None
    if not value:
        raise ConfigError(f"{label} ({path}) is empty")
    return value


def _load_secret(env, name):
    """Read a secret from <name>_FILE (preferred) or <name>."""
    path = env.get(name + "_FILE")
    if path:
        value = _read_secret_file(path, name + "_FILE")
    else:
        value = env.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} or {name}_FILE must be set and non-empty")
    return value


class Bot:
    def __init__(self, name, description, webhook_url, secret_file=None,
                 secret=None, signature_header=DEFAULT_SIGNATURE_HEADER):
        self.name = name
        self.description = description
        self.webhook_url = webhook_url
        self.secret_file = secret_file
        self._secret = secret
        self.signature_header = signature_header

    def signing_secret(self):
        # Read on every call so rotating the secret file needs no restart.
        if self.secret_file:
            return _read_secret_file(self.secret_file, "signing_secret_file")
        return self._secret


def _parse_bots(data, base_dir):
    if not isinstance(data, dict) or not isinstance(data.get("bots"), dict):
        raise ConfigError('bots config must be an object with a "bots" object')
    bots = {}
    for name, entry in data["bots"].items():
        if not isinstance(entry, dict):
            raise ConfigError(f"bot {name!r}: entry must be an object")
        url = entry.get("webhook_url")
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            raise ConfigError(f"bot {name!r}: webhook_url must be an http(s) URL")
        secret_file = entry.get("signing_secret_file")
        secret = entry.get("signing_secret")
        if secret_file is not None:
            if not isinstance(secret_file, str) or not secret_file:
                raise ConfigError(f"bot {name!r}: signing_secret_file must be a path")
            if not os.path.isabs(secret_file):
                secret_file = os.path.join(base_dir, secret_file)
        elif isinstance(secret, str) and secret.strip():
            secret = secret.strip()
        else:
            raise ConfigError(
                f"bot {name!r}: signing_secret_file (recommended) or signing_secret is required"
            )
        header = entry.get("signature_header", DEFAULT_SIGNATURE_HEADER)
        if not isinstance(header, str) or not header.strip():
            raise ConfigError(f"bot {name!r}: signature_header must be a string")
        description = entry.get("description", "")
        if not isinstance(description, str):
            raise ConfigError(f"bot {name!r}: description must be a string")
        bots[name] = Bot(name, description, url, secret_file,
                         secret if secret_file is None else None, header.strip())
    if not bots:
        raise ConfigError("bots config defines no bots")
    default = data.get("default_bot")
    if default is None:
        default = next(iter(bots))
    if default not in bots:
        raise ConfigError(f"default_bot {default!r} is not defined in bots")
    return default, bots


class BotRegistry:
    """Bot configuration, reloaded when the bots file changes on disk."""

    def __init__(self, env):
        self._lock = threading.Lock()
        self._stamp = None
        self._default = None
        self._bots = {}
        explicit = env.get("BOTS_CONFIG_FILE")
        self.path = explicit or DEFAULT_BOTS_FILE
        self._fallback = None
        if not os.path.exists(self.path):
            if explicit:
                raise ConfigError(f"BOTS_CONFIG_FILE ({explicit}) does not exist")
            url = env.get("WEBHOOK_URL", "").strip()
            if not url:
                raise ConfigError(
                    f"no {DEFAULT_BOTS_FILE} found; create one from bots.example.json "
                    "or set WEBHOOK_URL and WEBHOOK_SIGNING_SECRET(_FILE)"
                )
            secret_file = env.get("WEBHOOK_SIGNING_SECRET_FILE")
            secret = None if secret_file else _load_secret(env, "WEBHOOK_SIGNING_SECRET")
            if secret_file:
                _load_secret(env, "WEBHOOK_SIGNING_SECRET")  # validate readable now
            self._fallback = Bot("default", "General-purpose Grok Bot webhook assistant",
                                 url, secret_file, secret)
            self._default, self._bots = "default", {"default": self._fallback}
        else:
            self._reload_locked()

    def _reload_locked(self):
        try:
            st = os.stat(self.path)
        except OSError:
            if self._bots:
                return  # file vanished temporarily: keep the last good config
            raise ConfigError(f"cannot stat bots config {self.path}") from None
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        if stamp == self._stamp:
            return
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            default, bots = _parse_bots(data, os.path.dirname(os.path.abspath(self.path)))
        except (OSError, ValueError, ConfigError) as exc:
            if self._bots:
                print(f"warning: ignoring invalid bots config: {exc}", file=sys.stderr)
                self._stamp = stamp
                return
            if isinstance(exc, ConfigError):
                raise
            raise ConfigError(f"invalid bots config {self.path}: {exc}") from None
        self._default, self._bots, self._stamp = default, bots, stamp

    def snapshot(self):
        with self._lock:
            if self._fallback is None:
                self._reload_locked()
            return self._default, dict(self._bots)

    def get(self, name=None):
        default, bots = self.snapshot()
        if name is None or name == "":
            name = default
        return bots.get(name), default


class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        try:
            self.port = int(env.get("PORT") or DEFAULT_PORT)
            self.ttl = float(env.get("RESULT_TTL_SECONDS") or DEFAULT_TTL_SECONDS)
        except ValueError:
            raise ConfigError("PORT and RESULT_TTL_SECONDS must be numeric") from None
        if not 0 <= self.port <= 65535:
            raise ConfigError("PORT must be between 0 and 65535")
        if not self.ttl > 0:
            raise ConfigError("RESULT_TTL_SECONDS must be positive")
        # Empty means "derive from the bound port on loopback", see BridgeServer.
        self.callback_base_url = (env.get("CALLBACK_BASE_URL") or "").rstrip("/")
        self.api_token = _load_secret(env, "API_TOKEN")
        self.registry = BotRegistry(env)


class Record:
    def __init__(self, timeout, ttl, bot):
        self.request_id = str(uuid.uuid4())
        self.callback_token = secrets.token_hex(32)
        self.bot = bot
        self.status = "pending"
        self.fields = {}  # optional "result" / "error"
        self.created_at = time.monotonic()
        # Never expire while a caller may still be waiting on this record.
        self.expires_at = self.created_at + max(ttl, timeout + WEBHOOK_TIMEOUT_SECONDS)
        self.event = threading.Event()


class Store:
    """In-memory records. Expired ones are purged on every access."""

    def __init__(self, ttl):
        self._ttl = ttl
        self._lock = threading.Lock()
        self._records = {}

    def _purge(self):
        now = time.monotonic()
        for key in [k for k, r in self._records.items() if r.expires_at <= now]:
            del self._records[key]

    def create(self, timeout, bot):
        record = Record(timeout, self._ttl, bot)
        with self._lock:
            self._purge()
            self._records[record.request_id] = record
        return record

    def get(self, request_id):
        with self._lock:
            self._purge()
            return self._records.get(request_id)

    def complete(self, record, status, fields):
        """Finish a pending record. Returns False if it was already finished."""
        with self._lock:
            if record.status != "pending":
                return False
            record.status = status
            record.fields = fields
            record.expires_at = time.monotonic() + self._ttl
        record.event.set()
        return True

    def snapshot(self, record):
        with self._lock:
            return {
                "request_id": record.request_id,
                "bot": record.bot,
                "status": record.status,
                **record.fields,
            }


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Turn redirects into HTTPError instead of replaying the POST as a GET."""

    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def sign(secret, timestamp, body):
    message = f"{timestamp}.".encode() + body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def call_webhook(bot, payload):
    """POST the signed payload. Returns an error string, or None on success."""
    try:
        secret = bot.signing_secret()
    except ConfigError as exc:
        return f"bot {bot.name!r}: {exc}"
    body = json.dumps(payload, separators=(",", ":")).encode()
    timestamp = int(time.time())
    signature = sign(secret, timestamp, body)
    try:
        request = urllib.request.Request(
            bot.webhook_url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "User-Agent": SERVER_NAME,
                bot.signature_header: f"t={timestamp},v1={signature}",
            },
        )
        with _opener.open(request, timeout=WEBHOOK_TIMEOUT_SECONDS):
            return None  # urllib raises HTTPError for every non-2xx status
    except urllib.error.HTTPError as exc:
        exc.close()
        return f"webhook returned HTTP {exc.code}"
    except Exception as exc:  # network, TLS, timeout, malformed response or URL
        reason = getattr(exc, "reason", None) or exc
        return f"webhook request failed: {type(reason).__name__}"


def _reject_constant(name):
    raise ValueError(f"{name} is not valid JSON")


class HTTPFailure(Exception):
    def __init__(self, status, message, headers=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.headers = headers or {}


class ToolError(Exception):
    pass


def _check_timeout(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError("timeout_ms must be a positive number")
    return min(value, MAX_TIMEOUT_MS) / 1000


def _result_text(snapshot):
    """Human/LLM readable rendering of a finished or pending record."""
    status = snapshot["status"]
    if status == "ok":
        result = snapshot.get("result")
        if isinstance(result, str):
            return result
        if result is None and "result" not in snapshot:
            return json.dumps(snapshot, ensure_ascii=False)
        return json.dumps(result, ensure_ascii=False, indent=2)
    if status == "error":
        return f"Bot returned an error: {snapshot.get('error', 'unknown error')}"
    return f"Still pending. request_id={snapshot['request_id']}"


TOOLS = [
    {
        "name": "list_bots",
        "description": "List the Grok Bots configured on this bridge, with their names, "
                       "descriptions and which one is the default.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "ask_bot",
        "description": "Send a query to a Grok Bot and wait for its answer (synchronous). "
                       "If the bot does not answer within timeout_ms, the response includes "
                       "a request_id that can be polled later with get_result.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bot": {
                    "type": "string",
                    "description": "Bot name from list_bots. Omit to use the default bot.",
                },
                "query": {"type": "string", "description": "The message or task for the bot."},
                "timeout_ms": {
                    "type": "integer",
                    "description": "How long to wait for the answer, in milliseconds.",
                    "default": DEFAULT_TIMEOUT_MS,
                    "minimum": 1,
                    "maximum": MAX_TIMEOUT_MS,
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_result",
        "description": "Get the status and result of an earlier ask_bot call by request_id "
                       "(useful after a timeout).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string", "description": "request_id returned earlier."},
            },
            "required": ["request_id"],
            "additionalProperties": False,
        },
    },
]


class Handler(BaseHTTPRequestHandler):
    server_version = SERVER_NAME
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 30  # per socket operation; does not limit how long /ask waits

    # --- routing ---------------------------------------------------------

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_PUT(self):
        self._dispatch("PUT")

    def _dispatch(self, method):
        self._unread = 0
        path = self.path.split("?", 1)[0]
        try:
            self._parse_length()
            if (method, path) == ("GET", "/health"):
                self._send(200, {"ok": True})
            elif (method, path) == ("POST", "/ask"):
                self._ask()
            elif (method, path) == ("POST", "/callback"):
                self._callback()
            elif method == "GET" and path.startswith("/result/"):
                self._result(path[len("/result/"):])
            elif path == "/mcp" or path == "/mcp/":
                if method == "POST":
                    self._mcp()
                else:
                    raise HTTPFailure(405, "method not allowed", {"Allow": "POST"})
            else:
                raise HTTPFailure(404, "not found")
        except HTTPFailure as exc:
            self._send(exc.status, {"error": exc.message}, exc.headers)
        self._drain()

    # --- shared ask logic --------------------------------------------------

    def _start(self, bot_name, query, timeout):
        """Create a record and trigger the bot. Returns (record, error, deadline)."""
        bot, default = self.server.config.registry.get(bot_name)
        if bot is None:
            raise LookupError(f"unknown bot {bot_name!r} (default bot is {default!r})")
        store = self.server.store
        record = store.create(timeout, bot.name)
        deadline = record.created_at + timeout
        error = call_webhook(bot, {
            "request_id": record.request_id,
            "query": query,
            "callback_url": self.server.callback_base_url + "/callback",
            "callback_token": record.callback_token,
        })
        # complete() is False if the callback already arrived; its result wins.
        if error and store.complete(record, "error", {"error": error}):
            self.log_message("request %s: %s", record.request_id, error)
        return record, error, deadline

    # --- REST endpoints ----------------------------------------------------

    def _ask(self):
        self._require_api_token()
        body = self._read_json()
        query = body.get("query")
        if not isinstance(query, str) or not query.strip():
            raise HTTPFailure(400, "query must be a non-empty string")
        bot_name = body.get("bot")
        if bot_name is not None and not isinstance(bot_name, str):
            raise HTTPFailure(400, "bot must be a string")
        try:
            timeout = _check_timeout(body.get("timeout_ms", DEFAULT_TIMEOUT_MS))
        except ValueError as exc:
            raise HTTPFailure(400, str(exc)) from None

        try:
            record, error, deadline = self._start(bot_name, query, timeout)
        except LookupError as exc:
            raise HTTPFailure(404, str(exc)) from None
        store = self.server.store
        if error and record.status == "error":
            self._send(502, store.snapshot(record))
            return

        if record.event.wait(max(0, deadline - time.monotonic())):
            self._send(200, store.snapshot(record))
        else:
            self._send(504, {
                "request_id": record.request_id,
                "bot": record.bot,
                "status": "timeout",
                "poll_url": f"/result/{record.request_id}",
            })

    def _callback(self):
        body = self._read_json()
        request_id = body.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            raise HTTPFailure(400, "request_id is required")

        record = self.server.store.get(request_id)
        # Compare against a throwaway token for unknown ids, so both failures
        # follow the same path.
        expected = record.callback_token if record else secrets.token_hex(32)
        if not self._bearer_matches(expected) or record is None:
            raise HTTPFailure(401, "unauthorized")

        status = body.get("status")
        if status is None:
            status = "ok"
        if status not in ("ok", "error"):
            raise HTTPFailure(400, 'status must be "ok" or "error"')

        if "result" in body:
            fields = {"result": body["result"]}
        else:
            fields = {"result": {
                k: v for k, v in body.items()
                if k not in ("request_id", "callback_token")
            }}
        if "error" in body:
            fields["error"] = body["error"]

        if not self.server.store.complete(record, status, fields):
            raise HTTPFailure(409, "request already completed")
        self._send(200, {"ok": True})

    def _result(self, request_id):
        self._require_api_token()
        store = self.server.store
        record = store.get(request_id)
        if record is None:
            raise HTTPFailure(404, "unknown or expired request_id")
        self._send(200, store.snapshot(record))

    # --- MCP (Streamable HTTP, stateless) -----------------------------------

    def _mcp(self):
        self._require_api_token()
        if self._unread > MAX_BODY_BYTES:
            raise HTTPFailure(413, "request body too large")
        length, self._unread = self._unread, 0
        raw = self.rfile.read(length)
        try:
            message = json.loads(raw, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            self._send(400, _rpc_error(None, -32700, "Parse error"))
            return

        if isinstance(message, list):
            if not message:
                self._send(400, _rpc_error(None, -32600, "Invalid Request"))
                return
            responses = [r for r in (self._mcp_one(m) for m in message) if r is not None]
            if not responses:
                self._send_empty(202)
            else:
                self._send(200, responses)
            return
        response = self._mcp_one(message)
        if response is None:
            self._send_empty(202)
        else:
            self._send(200, response)

    def _mcp_one(self, message):
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" \
                or not isinstance(message.get("method"), str):
            if isinstance(message, dict) and "method" not in message and ("result" in message or "error" in message):
                return None  # a response from the client; nothing to do
            return _rpc_error(None, -32600, "Invalid Request")
        method = message["method"]
        if "id" not in message or method.startswith("notifications/"):
            return None  # notification
        rpc_id = message["id"]
        params = message.get("params") or {}
        if not isinstance(params, dict):
            return _rpc_error(rpc_id, -32602, "params must be an object")

        if method == "initialize":
            version = params.get("protocolVersion")
            if not isinstance(version, str) or not version:
                version = DEFAULT_PROTOCOL_VERSION
            return _rpc_result(rpc_id, {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            })
        if method == "ping":
            return _rpc_result(rpc_id, {})
        if method == "tools/list":
            return _rpc_result(rpc_id, {"tools": TOOLS})
        if method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                return _rpc_error(rpc_id, -32602, "arguments must be an object")
            handler = {
                "list_bots": self._tool_list_bots,
                "ask_bot": self._tool_ask_bot,
                "get_result": self._tool_get_result,
            }.get(name) if isinstance(name, str) else None
            if handler is None:
                return _rpc_error(rpc_id, -32602, f"Unknown tool: {name}")
            try:
                text, is_error = handler(args)
            except ToolError as exc:
                text, is_error = str(exc), True
            except Exception as exc:  # never leak a traceback to the client
                self.log_message("tool %s failed: %s", name, type(exc).__name__)
                text, is_error = "internal error", True
            return _rpc_result(rpc_id, {
                "content": [{"type": "text", "text": text}],
                "isError": is_error,
            })
        return _rpc_error(rpc_id, -32601, f"Method not found: {method}")

    def _tool_list_bots(self, args):
        default, bots = self.server.config.registry.snapshot()
        return json.dumps({
            "default_bot": default,
            "bots": [
                {"name": b.name, "description": b.description, "default": b.name == default}
                for b in bots.values()
            ],
        }, ensure_ascii=False, indent=2), False

    def _tool_ask_bot(self, args):
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ToolError("query must be a non-empty string")
        bot_name = args.get("bot")
        if bot_name is not None and not isinstance(bot_name, str):
            raise ToolError("bot must be a string")
        try:
            timeout = _check_timeout(args.get("timeout_ms", DEFAULT_TIMEOUT_MS))
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        try:
            record, error, deadline = self._start(bot_name, query, timeout)
        except LookupError as exc:
            raise ToolError(str(exc)) from None
        store = self.server.store
        if error and record.status == "error":
            return f"Could not reach bot {record.bot!r}: {error}", True
        if record.event.wait(max(0, deadline - time.monotonic())):
            snap = store.snapshot(record)
            return _result_text(snap), snap["status"] != "ok"
        return (f"Timed out after {int(timeout * 1000)} ms waiting for bot "
                f"{record.bot!r}. The bot may still answer; call get_result with "
                f"request_id \"{record.request_id}\"."), True

    def _tool_get_result(self, args):
        request_id = args.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            raise ToolError("request_id must be a non-empty string")
        store = self.server.store
        record = store.get(request_id)
        if record is None:
            raise ToolError("unknown or expired request_id")
        snap = store.snapshot(record)
        return json.dumps(snap, ensure_ascii=False, indent=2), snap["status"] == "error"

    # --- helpers ---------------------------------------------------------

    def _bearer_matches(self, expected):
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        # Bytes, because compare_digest rejects non-ASCII str.
        matches = hmac.compare_digest(
            token.strip().encode("utf-8", "replace"), expected.encode()
        )
        return matches and scheme.lower() == "bearer"

    def _require_api_token(self):
        if not self._bearer_matches(self.server.config.api_token):
            raise HTTPFailure(401, "unauthorized", {"WWW-Authenticate": "Bearer"})

    def _parse_length(self):
        if self.headers.get("Transfer-Encoding"):
            raise HTTPFailure(411, "Content-Length is required")
        length = self.headers.get("Content-Length", "0").strip()
        if not (length.isascii() and length.isdigit()) or len(length) > 18:
            raise HTTPFailure(400, "invalid Content-Length")
        self._unread = int(length)

    def _read_json(self):
        if self._unread > MAX_BODY_BYTES:
            raise HTTPFailure(413, "request body too large")
        length, self._unread = self._unread, 0
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            raise HTTPFailure(400, "invalid JSON") from None
        if not isinstance(body, dict):
            raise HTTPFailure(400, "JSON body must be an object")
        return body

    def _drain(self):
        """Discard a bounded amount of unread body after an early response.

        Closing a socket with unread input can reset the connection before the
        client has read the response.
        """
        remaining = min(self._unread, MAX_DRAIN_BYTES)
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass

    def _send(self, status, payload, headers=None):
        body = json.dumps(payload).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            # Client went away; any result stays available via /result.
            self.close_connection = True

    def _send_empty(self, status):
        try:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
        except OSError:
            self.close_connection = True

    def send_error(self, code, message=None, explain=None):
        """JSON instead of the stdlib's HTML error pages."""
        self._send(int(code), {"error": message or "request failed"})

    # --- logging (never headers, bodies or query strings) -----------------

    def log_request(self, code="-", size="-"):
        path = getattr(self, "path", None) or "-"
        self.log_message(
            "%s %s %s", self.command or "-", path.split("?", 1)[0], int(code)
        )

    def log_error(self, format, *args):
        self.log_message("request could not be processed")


def _rpc_result(rpc_id, result):
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}


def _rpc_error(rpc_id, code, message):
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}


class BridgeServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, config, host="0.0.0.0"):
        super().__init__((host, config.port), Handler)
        self.config = config
        self.store = Store(config.ttl)
        self.callback_base_url = (
            config.callback_base_url
            or f"http://127.0.0.1:{self.server_address[1]}"
        )


# Backwards-compatible alias.
WrapperServer = BridgeServer


def main():
    try:
        config = Config()
    except ConfigError as exc:
        sys.exit(f"configuration error: {exc}")
    with BridgeServer(config) as server:
        default, bots = config.registry.snapshot()
        print(
            f"{SERVER_NAME} {SERVER_VERSION} listening on 0.0.0.0:{server.server_address[1]}; "
            f"bots: {', '.join(bots)} (default: {default})",
            file=sys.stderr,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
