"""Integration tests: real bridge + mock webhooks, all on ephemeral ports.

Run with: python3 -m unittest -v test_wrapper.py
"""

import contextlib
import hashlib
import hmac
import http.client
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import server

API_TOKEN = "test-api-token"
SIGNING_SECRET = "test-signing-secret"
OTHER_SECRET = "other-signing-secret"
HERE = os.path.dirname(os.path.abspath(__file__))


def request(port, method, path, body=None, token=None, raw_response=False):
    """Returns (status, parsed JSON). body may be raw bytes or a JSON value."""
    headers = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None and not isinstance(body, bytes):
        body = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        data = response.read()
        if raw_response:
            return response.status, data, dict(response.getheaders())
        return response.status, (json.loads(data) if data else None)
    finally:
        conn.close()


def send_callback(payload, token=None, **fields):
    """Do what the routine does: POST to callback_url with callback_token."""
    url = urllib.parse.urlsplit(payload["callback_url"])
    return request(
        url.port, "POST", url.path,
        {"request_id": payload["request_id"], **fields},
        payload["callback_token"] if token is None else token,
    )


class MockWebhook(BaseHTTPRequestHandler):
    """Verifies the signature and payload, then optionally calls back."""

    def do_POST(self):
        mock = self.server
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        try:
            header = self.headers[mock.signature_header]
            parts = dict(p.split("=", 1) for p in header.split(","))
            expected = hmac.new(
                mock.secret.encode(), parts["t"].encode() + b"." + raw,
                hashlib.sha256,
            ).hexdigest()
            assert hmac.compare_digest(expected, parts["v1"]), "bad signature"
            assert abs(time.time() - int(parts["t"])) < 30, "stale timestamp"
            assert self.headers["Content-Type"] == "application/json"
            payload = json.loads(raw)
            assert set(payload) == {
                "request_id", "query", "callback_url", "callback_token",
            }, "unexpected payload fields"
            assert raw == json.dumps(payload, separators=(",", ":")).encode()
        except Exception as exc:
            mock.problems.append(repr(exc))
            self._reply(400)
            return
        mock.payloads.append(payload)
        if mock.callback_first:
            send_callback(payload, **mock.callback_fields)
        self._reply(mock.status)
        if mock.callback_fields is not None and not mock.callback_first:
            threading.Thread(
                target=send_callback, args=(payload,), kwargs=mock.callback_fields,
                daemon=True,
            ).start()

    def _reply(self, status):
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


def make_mock(secret=SIGNING_SECRET, header="X-Webhook-Signature"):
    mock = ThreadingHTTPServer(("127.0.0.1", 0), MockWebhook)
    mock.payloads = []
    mock.problems = []
    mock.status = 200
    mock.callback_fields = {"result": "42"}  # None: never call back
    mock.callback_first = False
    mock.secret = secret
    mock.signature_header = header
    return mock


class BridgeTest(unittest.TestCase):
    ttl = "3600"
    use_bots_file = False

    def setUp(self):
        # Keep any HTTP proxy in the environment away from loopback calls.
        old = os.environ.get("no_proxy")
        os.environ["no_proxy"] = "127.0.0.1"
        self.addCleanup(
            lambda: os.environ.pop("no_proxy") if old is None
            else os.environ.__setitem__("no_proxy", old)
        )
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)  # no stray bots.json
        self.addCleanup(os.chdir, self.cwd)

        self.log = io.StringIO()
        redirect = contextlib.redirect_stderr(self.log)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

        self.mock = make_mock()
        self._serve(self.mock)
        self.mocks = [self.mock]

        env = {
            "PORT": "0",
            "API_TOKEN": f" {API_TOKEN}\n",
            "RESULT_TTL_SECONDS": self.ttl,
        }
        if self.use_bots_file:
            env.update(self.bots_env())
        else:
            env.update({
                "WEBHOOK_URL": f"http://127.0.0.1:{self.mock.server_port}/hook",
                "WEBHOOK_SIGNING_SECRET": SIGNING_SECRET + "\n",
            })
        config = server.Config(env)
        self.wrapper = server.BridgeServer(config, host="127.0.0.1")
        self.port = self.wrapper.server_address[1]
        self.wrapper.callback_base_url = f"http://127.0.0.1:{self.port}"
        self._serve(self.wrapper)

    def _serve(self, srv):
        thread = threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

    def tearDown(self):
        for mock in self.mocks:
            self.assertEqual(mock.problems, [])
        log = self.log.getvalue()
        for secret in [API_TOKEN, SIGNING_SECRET, OTHER_SECRET] + [
            p["callback_token"] for m in self.mocks for p in m.payloads
        ]:
            self.assertNotIn(secret, log)
        self.assertNotIn("Traceback", log)

    def ask(self, token=API_TOKEN, **body):
        body.setdefault("query", "hi")
        body.setdefault("timeout_ms", 5000)
        return request(self.port, "POST", "/ask", body, token)

    def result(self, request_id, token=API_TOKEN):
        return request(self.port, "GET", f"/result/{request_id}", token=token)

    def rpc(self, method, params=None, rpc_id=1, token=API_TOKEN):
        msg = {"jsonrpc": "2.0", "method": method}
        if rpc_id is not None:
            msg["id"] = rpc_id
        if params is not None:
            msg["params"] = params
        return request(self.port, "POST", "/mcp", msg, token)

    def call(self, name, arguments=None):
        status, body = self.rpc("tools/call", {"name": name, "arguments": arguments or {}})
        self.assertEqual(status, 200, body)
        return body["result"]


class EndpointTests(BridgeTest):
    def test_health(self):
        self.assertEqual(request(self.port, "GET", "/health"), (200, {"ok": True}))

    def test_ask_round_trip(self):
        self.mock.callback_fields = {"result": {"answer": "çok iyi"}}
        query = 'say "hi" \\ ünïcode'
        status, body = self.ask(query=query)
        payload = self.mock.payloads[0]
        self.assertEqual(status, 200)
        self.assertEqual(body, {
            "request_id": payload["request_id"],
            "bot": "default",
            "status": "ok",
            "result": {"answer": "çok iyi"},
        })
        self.assertEqual(payload["query"], query)
        self.assertRegex(payload["callback_token"], r"^[0-9a-f]{64}$")
        self.assertEqual(self.result(body["request_id"]), (200, body))

    def test_callback_error_status(self):
        self.mock.callback_fields = {"status": "error", "result": None, "error": "boom"}
        status, body = self.ask()
        self.assertEqual(status, 200)
        self.assertEqual((body["status"], body["error"]), ("error", "boom"))

    def test_callback_without_result_key(self):
        self.mock.callback_fields = {"callback_token": "x", "answer": 1, "n": [2]}
        status, body = self.ask()
        self.assertEqual(status, 200)
        self.assertEqual(body["result"], {"answer": 1, "n": [2]})

    def test_callback_before_webhook_returns(self):
        self.mock.callback_first = True
        for webhook_status in (200, 500):
            with self.subTest(webhook_status=webhook_status):
                self.mock.status = webhook_status
                status, body = self.ask()
                self.assertEqual((status, body["result"]), (200, "42"))

    def test_ask_requires_api_token(self):
        for token in (None, "wrong", "", "tökén"):
            with self.subTest(token=token):
                self.assertEqual(self.ask(token=token)[0], 401)
        self.assertEqual(self.mock.payloads, [])

    def test_ask_validation(self):
        bad = [
            b"{not json", b"", b"[1]", b'{"query": "x", "timeout_ms": NaN}',
            {}, {"query": ""}, {"query": "  "}, {"query": 5},
            {"query": "x", "timeout_ms": 0}, {"query": "x", "timeout_ms": -1},
            {"query": "x", "timeout_ms": "5"}, {"query": "x", "timeout_ms": True},
            {"query": "x", "bot": 3},
        ]
        for body in bad:
            with self.subTest(body=body):
                status, _ = request(self.port, "POST", "/ask", body, API_TOKEN)
                self.assertEqual(status, 400)
        self.assertEqual(self.mock.payloads, [])

    def test_ask_unknown_bot(self):
        status, body = self.ask(bot="nope")
        self.assertEqual(status, 404)
        self.assertIn("nope", body["error"])
        self.assertEqual(self.mock.payloads, [])

    def test_timeout_then_late_callback(self):
        self.mock.callback_fields = None
        status, body = self.ask(timeout_ms=150)
        request_id = self.mock.payloads[0]["request_id"]
        self.assertEqual(status, 504)
        self.assertEqual(body, {
            "request_id": request_id,
            "bot": "default",
            "status": "timeout",
            "poll_url": f"/result/{request_id}",
        })
        self.assertEqual(
            request(self.port, "GET", body["poll_url"], token=API_TOKEN),
            (200, {"request_id": request_id, "bot": "default", "status": "pending"}),
        )
        self.assertEqual(
            send_callback(self.mock.payloads[0], result="late"), (200, {"ok": True})
        )
        self.assertEqual(
            self.result(request_id),
            (200, {"request_id": request_id, "bot": "default", "status": "ok", "result": "late"}),
        )

    def test_callback_auth_and_validation(self):
        self.mock.callback_fields = None
        self.ask(timeout_ms=100)
        payload = self.mock.payloads[0]
        wrong = send_callback(payload, token="wrong", result="x")
        unknown = send_callback({**payload, "request_id": "nope"}, result="x")
        self.assertEqual(wrong[0], 401)
        self.assertEqual(wrong, unknown)
        self.assertEqual(send_callback(payload, token=API_TOKEN, result="x")[0], 401)
        for body in ({"result": "x"}, {"request_id": ["x"]}, b"{"):
            with self.subTest(body=body):
                status, _ = request(
                    self.port, "POST", "/callback", body, payload["callback_token"]
                )
                self.assertEqual(status, 400)
        self.assertEqual(send_callback(payload, status="weird")[0], 400)
        self.assertEqual(self.result(payload["request_id"])[1]["status"], "pending")

    def test_second_callback_conflicts(self):
        status, body = self.ask()
        self.assertEqual(status, 200)
        self.assertEqual(send_callback(self.mock.payloads[0], result="2nd")[0], 409)
        self.assertEqual(self.result(body["request_id"])[1]["result"], "42")

    def test_result_auth_and_unknown(self):
        self.assertEqual(self.result("nope")[0], 404)
        self.assertEqual(self.result("nope", token=None)[0], 401)
        self.assertEqual(self.result("nope", token="wrong")[0], 401)

    def test_webhook_http_failure(self):
        self.mock.callback_fields = None
        for code in (500, 302):
            with self.subTest(code=code):
                self.mock.status = code
                status, body = self.ask()
                self.assertEqual(status, 502)
                self.assertEqual(body["status"], "error")
                self.assertIn(str(code), body["error"])
                self.assertEqual(self.result(body["request_id"]), (200, body))

    def test_webhook_unreachable(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), MockWebhook) as closed:
            port = closed.server_port
        self.wrapper.config.registry._bots["default"].webhook_url = f"http://127.0.0.1:{port}/"
        status, body = self.ask()
        self.assertEqual((status, body["status"]), (502, "error"))

    def test_unknown_paths(self):
        for method, path in (("GET", "/"), ("GET", "/ask"), ("POST", "/health")):
            with self.subTest(method=method, path=path):
                self.assertEqual(request(self.port, method, path)[0], 404)

    def test_body_too_large(self):
        big = b"x" * (server.MAX_BODY_BYTES + 1)
        self.assertEqual(request(self.port, "POST", "/ask", big, API_TOKEN)[0], 413)
        self.assertEqual(request(self.port, "POST", "/callback", big)[0], 413)
        self.assertEqual(request(self.port, "POST", "/mcp", big, API_TOKEN)[0], 413)

    @unittest.skipUnless(
        shutil.which("bash") and shutil.which("curl"), "needs bash and curl"
    )
    def test_client_script(self):
        script = os.path.join(HERE, "ask-grokbot.sh")
        env = {
            **os.environ,
            "GROKBOT_BRIDGE_URL": f"http://127.0.0.1:{self.port}",
            "GROKBOT_API_TOKEN": API_TOKEN,
            "TIMEOUT_MS": "5000",
        }

        def run(args, stdin="", **extra):
            return subprocess.run(
                ["bash", script, *args], input=stdin, env={**env, **extra},
                capture_output=True, text=True, timeout=20,
            )

        done = run(['it\'s "quoted"', "$HOME \\ {x}"])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["result"], "42")
        self.assertEqual(self.mock.payloads[-1]["query"], 'it\'s "quoted" $HOME \\ {x}')

        done = run([], stdin="line 1\nline 2")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.mock.payloads[-1]["query"], "line 1\nline 2")

        with tempfile.TemporaryDirectory() as tmp:
            token_file = os.path.join(tmp, "token")
            with open(token_file, "w") as fh:
                fh.write(API_TOKEN + "\n")
            done = run(["x"], GROKBOT_API_TOKEN="", GROKBOT_API_TOKEN_FILE=token_file)
            self.assertEqual(done.returncode, 0, done.stderr)

        done = run(["x"], GROKBOT_API_TOKEN="wrong")
        self.assertEqual(done.returncode, 1)
        self.assertEqual(json.loads(done.stdout), {"error": "unauthorized"})


class MCPTests(BridgeTest):
    def test_mcp_requires_auth(self):
        for token in (None, "wrong"):
            status, body = self.rpc("ping", token=token)
            self.assertEqual(status, 401)

    def test_get_mcp_405(self):
        for method in ("GET", "DELETE"):
            status, _, headers = request(self.port, method, "/mcp", token=API_TOKEN, raw_response=True)
            self.assertEqual(status, 405)
            self.assertEqual(headers.get("Allow"), "POST")

    def test_initialize(self):
        status, body = self.rpc("initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"},
        })
        self.assertEqual(status, 200)
        self.assertEqual(body["jsonrpc"], "2.0")
        self.assertEqual(body["id"], 1)
        self.assertEqual(body["result"], {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "grokbot-mcp-bridge", "version": "1.0.0"},
        })
        _, body = self.rpc("initialize", {})
        self.assertEqual(body["result"]["protocolVersion"], "2025-03-26")

    def test_notification_202(self):
        status, data, _ = request(
            self.port, "POST", "/mcp",
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            API_TOKEN, raw_response=True,
        )
        self.assertEqual((status, data), (202, b""))

    def test_ping(self):
        self.assertEqual(self.rpc("ping", rpc_id="abc"), (200, {"jsonrpc": "2.0", "id": "abc", "result": {}}))

    def test_unknown_method_and_parse_errors(self):
        _, body = self.rpc("nope/thing")
        self.assertEqual(body["error"]["code"], -32601)
        status, body = request(self.port, "POST", "/mcp", b"{bad", API_TOKEN)
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], -32700)
        _, body = request(self.port, "POST", "/mcp", {"id": 1}, API_TOKEN)
        self.assertEqual(body["error"]["code"], -32600)

    def test_tools_list(self):
        status, body = self.rpc("tools/list")
        self.assertEqual(status, 200)
        tools = {t["name"]: t for t in body["result"]["tools"]}
        self.assertEqual(set(tools), {"list_bots", "ask_bot", "get_result"})
        self.assertEqual(tools["ask_bot"]["inputSchema"]["required"], ["query"])
        self.assertEqual(tools["get_result"]["inputSchema"]["required"], ["request_id"])
        for tool in tools.values():
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertIsInstance(tool["description"], str)

    def test_list_bots_hides_secrets(self):
        result = self.call("list_bots")
        self.assertFalse(result["isError"])
        text = result["content"][0]["text"]
        data = json.loads(text)
        self.assertEqual(data["default_bot"], "default")
        self.assertEqual(data["bots"][0]["name"], "default")
        self.assertNotIn("http", text)
        self.assertNotIn(SIGNING_SECRET, text)

    def test_ask_bot_round_trip(self):
        self.mock.callback_fields = {"result": "PONG"}
        result = self.call("ask_bot", {"query": "Reply with just the word PONG.", "timeout_ms": 5000})
        self.assertEqual(result, {"content": [{"type": "text", "text": "PONG"}], "isError": False})
        self.assertEqual(self.mock.payloads[0]["query"], "Reply with just the word PONG.")

    def test_ask_bot_structured_result(self):
        self.mock.callback_fields = {"result": {"a": 1}}
        result = self.call("ask_bot", {"query": "x", "timeout_ms": 5000})
        self.assertEqual(json.loads(result["content"][0]["text"]), {"a": 1})

    def test_ask_bot_error_status(self):
        self.mock.callback_fields = {"status": "error", "error": "boom"}
        result = self.call("ask_bot", {"query": "x", "timeout_ms": 5000})
        self.assertTrue(result["isError"])
        self.assertIn("boom", result["content"][0]["text"])

    def test_ask_bot_validation(self):
        for args in ({}, {"query": ""}, {"query": 1}, {"query": "x", "bot": 2},
                     {"query": "x", "timeout_ms": 0}, {"query": "x", "timeout_ms": "5"}):
            with self.subTest(args=args):
                self.assertTrue(self.call("ask_bot", args)["isError"])
        result = self.call("ask_bot", {"query": "x", "bot": "missing"})
        self.assertTrue(result["isError"])
        self.assertIn("missing", result["content"][0]["text"])
        self.assertEqual(self.mock.payloads, [])
        _, body = self.rpc("tools/call", {"name": "no_such_tool"})
        self.assertEqual(body["error"]["code"], -32602)

    def test_ask_bot_timeout_then_get_result(self):
        self.mock.callback_fields = None
        result = self.call("ask_bot", {"query": "x", "timeout_ms": 150})
        self.assertTrue(result["isError"])
        text = result["content"][0]["text"]
        request_id = self.mock.payloads[0]["request_id"]
        self.assertIn(request_id, text)
        self.assertIn("get_result", text)

        pending = self.call("get_result", {"request_id": request_id})
        self.assertEqual(json.loads(pending["content"][0]["text"])["status"], "pending")
        send_callback(self.mock.payloads[0], result="late")
        done = self.call("get_result", {"request_id": request_id})
        self.assertFalse(done["isError"])
        self.assertEqual(json.loads(done["content"][0]["text"])["result"], "late")

    def test_get_result_errors(self):
        self.assertTrue(self.call("get_result", {"request_id": "nope"})["isError"])
        self.assertTrue(self.call("get_result", {})["isError"])

    def test_ask_bot_webhook_failure(self):
        self.mock.callback_fields = None
        self.mock.status = 500
        result = self.call("ask_bot", {"query": "x", "timeout_ms": 5000})
        self.assertTrue(result["isError"])
        self.assertIn("500", result["content"][0]["text"])

    def test_batch(self):
        status, body = request(self.port, "POST", "/mcp", [
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        ], API_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(body, [{"jsonrpc": "2.0", "id": 1, "result": {}}])
        status, data, _ = request(self.port, "POST", "/mcp",
                                  [{"jsonrpc": "2.0", "method": "notifications/initialized"}],
                                  API_TOKEN, raw_response=True)
        self.assertEqual((status, data), (202, b""))


class MultiBotTests(BridgeTest):
    use_bots_file = True

    def bots_env(self):
        self.other = make_mock(OTHER_SECRET, "X-Custom-Signature")
        self.other.callback_fields = {"result": "from other"}
        self._serve(self.other)
        self.secret_a = os.path.join(self.tmp.name, "secret_a")
        with open(self.secret_a, "w") as fh:
            fh.write(SIGNING_SECRET + "\n")
        self.bots_path = os.path.join(self.tmp.name, "my-bots.json")
        self.write_bots({
            "default_bot": "alpha",
            "bots": {
                "alpha": {
                    "description": "Alpha bot",
                    "webhook_url": f"http://127.0.0.1:{self.mock.server_port}/hook",
                    "signing_secret_file": "secret_a",
                },
                "beta": {
                    "description": "Beta bot",
                    "webhook_url": f"http://127.0.0.1:{self.other.server_port}/hook",
                    "signing_secret": OTHER_SECRET,
                    "signature_header": "X-Custom-Signature",
                },
            },
        })
        return {"BOTS_CONFIG_FILE": self.bots_path}

    def write_bots(self, data):
        with open(self.bots_path, "w") as fh:
            json.dump(data, fh)
        # Make sure the mtime visibly changes even on coarse filesystems.
        st = os.stat(self.bots_path)
        os.utime(self.bots_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    def setUp(self):
        super().setUp()
        self.mocks.append(self.other)

    def test_default_and_named_bot_rest(self):
        status, body = self.ask()
        self.assertEqual((status, body["bot"], body["result"]), (200, "alpha", "42"))
        status, body = self.ask(bot="beta")
        self.assertEqual((status, body["bot"], body["result"]), (200, "beta", "from other"))
        self.assertEqual(len(self.other.payloads), 1)

    def test_mcp_named_bot(self):
        result = self.call("ask_bot", {"bot": "beta", "query": "x", "timeout_ms": 5000})
        self.assertEqual(result["content"][0]["text"], "from other")
        listed = json.loads(self.call("list_bots")["content"][0]["text"])
        self.assertEqual(listed["default_bot"], "alpha")
        self.assertEqual([b["name"] for b in listed["bots"]], ["alpha", "beta"])
        self.assertEqual(listed["bots"][1]["description"], "Beta bot")
        self.assertNotIn("127.0.0.1", json.dumps(listed))

    def test_reload_on_change(self):
        self.write_bots({
            "default_bot": "beta",
            "bots": {
                "beta": {
                    "description": "Beta bot",
                    "webhook_url": f"http://127.0.0.1:{self.other.server_port}/hook",
                    "signing_secret": OTHER_SECRET,
                    "signature_header": "X-Custom-Signature",
                },
            },
        })
        status, body = self.ask()
        self.assertEqual((status, body["bot"]), (200, "beta"))
        self.assertEqual(self.ask(bot="alpha")[0], 404)

    def test_invalid_reload_keeps_previous(self):
        with open(self.bots_path, "w") as fh:
            fh.write("{broken")
        st = os.stat(self.bots_path)
        os.utime(self.bots_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        status, body = self.ask()
        self.assertEqual((status, body["bot"]), (200, "alpha"))
        self.assertIn("warning", self.log.getvalue())

    def test_secret_rotation_without_restart(self):
        with open(self.secret_a, "w") as fh:
            fh.write("rotated\n")
        self.mock.secret = "rotated"
        self.assertEqual(self.ask()[0], 200)


class ExpiryTests(BridgeTest):
    ttl = "0.3"

    def test_result_expires(self):
        _, body = self.ask()
        self.assertEqual(self.result(body["request_id"])[0], 200)
        time.sleep(0.4)
        self.assertEqual(self.result(body["request_id"])[0], 404)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, cwd)

    def test_fallback_defaults(self):
        config = server.Config({
            "WEBHOOK_URL": "https://example.com/hook",
            "WEBHOOK_SIGNING_SECRET": "s", "API_TOKEN": "env-token",
        })
        self.assertEqual((config.port, config.ttl), (8787, 3600))
        default, bots = config.registry.snapshot()
        self.assertEqual(default, "default")
        self.assertEqual(bots["default"].webhook_url, "https://example.com/hook")

    def test_bots_file_default_name(self):
        with open("bots.json", "w") as fh:
            json.dump({"bots": {"one": {"webhook_url": "https://example.com/h", "signing_secret": "s"}}}, fh)
        config = server.Config({"API_TOKEN": "t"})
        self.assertEqual(config.registry.snapshot()[0], "one")

    def test_file_takes_precedence(self):
        with open("token", "w") as fh:
            fh.write("  file-token\n\n")
        config = server.Config({
            "WEBHOOK_URL": "https://example.com/hook", "WEBHOOK_SIGNING_SECRET": "s",
            "API_TOKEN": "env-token", "API_TOKEN_FILE": "token",
        })
        self.assertEqual(config.api_token, "file-token")

    def test_missing_or_invalid_config_rejected(self):
        base = {"WEBHOOK_URL": "https://example.com/hook", "WEBHOOK_SIGNING_SECRET": "s", "API_TOKEN": "t"}
        with open("bad.json", "w") as fh:
            fh.write('{"bots": {}}')
        for env in (
            {}, {"API_TOKEN": "x"}, {**base, "API_TOKEN": " \n"},
            {**base, "API_TOKEN_FILE": "/nonexistent"},
            {"API_TOKEN": "t"},
            {"API_TOKEN": "t", "BOTS_CONFIG_FILE": "missing.json"},
            {"API_TOKEN": "t", "BOTS_CONFIG_FILE": "bad.json"},
            {**base, "WEBHOOK_SIGNING_SECRET": ""},
        ):
            with self.subTest(env=env), self.assertRaises(server.ConfigError):
                server.Config(env)


if __name__ == "__main__":
    unittest.main()
