import argparse
import base64
import contextlib
import gzip
import io
import json
import os
import sys
import tempfile
import time
import types
import unittest
import urllib.error
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
APP_DIR = os.path.join(REPO_ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import wb_accounts  # noqa: E402
import wb_proxy     # noqa: E402
import wb_settings  # noqa: E402
import wb_tap       # noqa: E402


def _fake_jwt(uid="u-1", exp=None):
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode()
    body = {"sub": uid, "iss": "https://copilot.tencent.com"}
    if exp is not None:
        body["exp"] = exp
    payload = base64.urlsafe_b64encode(json.dumps(body).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.sig"


class _StubHandler(wb_proxy.Handler):
    def __init__(self, path="/", headers=None, body=b"", panel_ok=True):
        self.path = path
        self.command = "GET"
        self.headers = dict(headers or {})
        if body and "Content-Length" not in self.headers:
            self.headers["Content-Length"] = str(len(body))
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.status_code = None
        self.response_headers = {}
        self.key_entry = None
        self._client_model = ""
        self._tap_client_body = None
        self._allow_panel = panel_ok
        self._body_consumed = False

    def send_response(self, code, message=None):
        self.status_code = code

    def send_header(self, keyword, value):
        self.response_headers[keyword] = value

    def end_headers(self):
        pass

    def _panel_ok(self):
        return self._allow_panel

    def _key_id(self):
        return ""

    def _tap_capture(self, **kwargs):
        pass

    def body_bytes(self):
        return self.wfile.getvalue()

    def body_json(self):
        return json.loads(self.body_bytes().decode("utf-8"))


class _FakeUpstream:
    def __init__(self, lines, status=200):
        self._lines = list(lines)
        self._idx = 0
        self.closed = False
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False

    def __iter__(self):
        return self

    def __next__(self):
        if self._idx >= len(self._lines):
            raise StopIteration
        ln = self._lines[self._idx]
        self._idx += 1
        return ln

    def close(self):
        self.closed = True


class TestVersionAndApiKeyMasking(unittest.TestCase):
    def test_base_version_is_230(self):
        parts = tuple(int(p) for p in wb_proxy.BASE_VERSION.split("-")[0].split("."))
        self.assertGreaterEqual(parts, (2, 3, 0))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WB_VERSION", None)
            self.assertEqual(wb_proxy._resolve_running_version(), wb_proxy.BASE_VERSION)

    def test_mask_api_key_helper(self):
        self.assertEqual(wb_proxy._mask_api_key(""), "")
        self.assertEqual(wb_proxy._mask_api_key(None), "")
        self.assertEqual(wb_proxy._mask_api_key("short-key"), "***")
        self.assertEqual(wb_proxy._mask_api_key("1234567890123456"), "***")
        long_key = "wb-0123456789abcdef9876"
        self.assertEqual(wb_proxy._mask_api_key(long_key), "wb-0123456***9876")
        self.assertNotIn(long_key, wb_proxy._mask_api_key(long_key))

    def test_startup_summary_never_leaks_existing_key_or_query_url(self):
        secret_key = "wb-super-secret-existing-key-9999"
        args = argparse.Namespace(host="0.0.0.0", port=8788)
        fake_pool = types.SimpleNamespace(accounts=[])

        def _run_banner(generated, env_override):
            buf = io.StringIO()
            with mock.patch.object(wb_proxy, "API_KEY", secret_key), \
                    mock.patch.object(wb_proxy, "POOL", fake_pool), \
                    mock.patch.object(wb_proxy, "current_account", return_value=None), \
                    mock.patch.object(wb_proxy, "_ensure_pools", return_value=(None, None)), \
                    mock.patch.object(wb_proxy, "local_ip_addresses", return_value=["192.168.1.10"]), \
                    mock.patch.object(wb_proxy, "log"), \
                    mock.patch.dict(os.environ, env_override, clear=False), \
                    contextlib.redirect_stdout(buf):
                if "WB_LOG_FULL_API_KEY" not in env_override:
                    os.environ.pop("WB_LOG_FULL_API_KEY", None)
                wb_proxy._log_startup_summary(args, api_key_generated=generated)
            return buf.getvalue()

        # Existing key, no opt-in -> masked, no ?key= URL
        out_existing = _run_banner(False, {})
        self.assertNotIn(secret_key, out_existing)
        self.assertNotIn("?key=", out_existing)
        self.assertIn(wb_proxy._mask_api_key(secret_key), out_existing)

        # Existing key EVEN WITH WB_LOG_FULL_API_KEY=1 -> still masked!
        out_existing_env = _run_banner(False, {"WB_LOG_FULL_API_KEY": "1"})
        self.assertNotIn(secret_key, out_existing_env)
        self.assertNotIn("?key=", out_existing_env)

        # Newly generated key without WB_LOG_FULL_API_KEY=1 -> still masked!
        out_gen_default = _run_banner(True, {})
        self.assertNotIn(secret_key, out_gen_default)
        self.assertNotIn("?key=", out_gen_default)

        # Newly generated key WITH WB_LOG_FULL_API_KEY=1 -> full key printed, no ?key= URL
        out_gen_full = _run_banner(True, {"WB_LOG_FULL_API_KEY": "1"})
        self.assertIn(secret_key, out_gen_full)
        self.assertNotIn("?key=", out_gen_full)


class TestPanelPasswordEnvInit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.acc_dir = os.path.join(self.tmp.name, "accounts")
        os.makedirs(self.acc_dir, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_init_from_env_when_default(self):
        logged = []
        secret_pw = "MyFirstBootPass!2026"
        with mock.patch.dict(os.environ, {"PANEL_PASSWORD": secret_pw}, clear=False), \
                mock.patch.object(wb_proxy, "log", side_effect=lambda msg, **kw: logged.append(msg)):
            changed = wb_proxy._init_panel_password_from_env(self.acc_dir)
        self.assertTrue(changed)
        self.assertFalse(wb_settings.panel_password_is_default(self.acc_dir))
        self.assertTrue(wb_settings.verify_panel_password(self.acc_dir, secret_pw))
        self.assertFalse(wb_settings.verify_panel_password(self.acc_dir, "admin"))
        self.assertTrue(any("panel: initialized password from PANEL_PASSWORD env" in m for m in logged))
        for m in logged:
            self.assertNotIn(secret_pw, m)

    def test_short_env_password_is_ignored(self):
        with mock.patch.dict(os.environ, {"PANEL_PASSWORD": "abc"}, clear=False), \
                mock.patch.object(wb_proxy, "log"):
            changed = wb_proxy._init_panel_password_from_env(self.acc_dir)
        self.assertFalse(changed)
        self.assertTrue(wb_settings.panel_password_is_default(self.acc_dir))

    def test_does_not_overwrite_non_default_password(self):
        wb_settings.set_panel_password(self.acc_dir, "existing-custom-pw")
        with mock.patch.dict(os.environ, {"PANEL_PASSWORD": "override-attempt"}, clear=False), \
                mock.patch.object(wb_proxy, "log"):
            changed = wb_proxy._init_panel_password_from_env(self.acc_dir)
        self.assertFalse(changed)
        self.assertTrue(wb_settings.verify_panel_password(self.acc_dir, "existing-custom-pw"))
        self.assertFalse(wb_settings.verify_panel_password(self.acc_dir, "override-attempt"))


class TestDashboardGzipAndEtag(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.acc_dir = os.path.join(self.tmp.name, "accounts")
        os.makedirs(self.acc_dir, exist_ok=True)
        self.html_path = os.path.join(self.tmp.name, "dashboard.html")
        self.sample_html = (
            '<!doctype html><html data-ui-language="__WB_UI_LANGUAGE__"><body>'
            + ("Hello Dashboard! " * 200)
            + "</body></html>"
        ).encode("utf-8")
        with open(self.html_path, "wb") as fh:
            fh.write(self.sample_html)

    def tearDown(self):
        self.tmp.cleanup()

    def test_dashboard_gzip_identity_and_304(self):
        with mock.patch.object(wb_proxy, "DASHBOARD_HTML", self.html_path), \
                mock.patch.object(wb_proxy, "ACCOUNTS_DIR", self.acc_dir):
            # 1. Identity request
            h_id = _StubHandler("/", headers={})
            h_id._dashboard()
            self.assertEqual(h_id.status_code, 200)
            self.assertNotIn("Content-Encoding", h_id.response_headers)
            self.assertEqual(h_id.response_headers.get("Vary"), "Accept-Encoding")
            etag_id = h_id.response_headers.get("ETag")
            self.assertTrue(etag_id)
            self.assertIn(b'data-ui-language="zh"', h_id.body_bytes())

            # 2. Gzip request
            h_gz = _StubHandler("/", headers={"Accept-Encoding": "gzip, deflate, br"})
            h_gz._dashboard()
            self.assertEqual(h_gz.status_code, 200)
            self.assertEqual(h_gz.response_headers.get("Content-Encoding"), "gzip")
            self.assertEqual(h_gz.response_headers.get("Vary"), "Accept-Encoding")
            etag_gz = h_gz.response_headers.get("ETag")
            self.assertTrue(etag_gz)
            self.assertNotEqual(etag_gz, etag_id)
            decompressed = gzip.decompress(h_gz.body_bytes())
            self.assertEqual(decompressed, h_id.body_bytes())
            self.assertLess(len(h_gz.body_bytes()), len(h_id.body_bytes()))

            # 3. 304 on matching gzip ETag (no body, Vary preserved)
            h_304 = _StubHandler("/", headers={
                "Accept-Encoding": "gzip",
                "If-None-Match": etag_gz,
            })
            h_304._dashboard()
            self.assertEqual(h_304.status_code, 304)
            self.assertEqual(h_304.body_bytes(), b"")
            self.assertEqual(h_304.response_headers.get("ETag"), etag_gz)
            self.assertEqual(h_304.response_headers.get("Vary"), "Accept-Encoding")

            # 4. Identity ETag sent with Accept-Encoding: gzip must NOT 304
            h_mismatch = _StubHandler("/", headers={
                "Accept-Encoding": "gzip",
                "If-None-Match": etag_id,
            })
            h_mismatch._dashboard()
            self.assertEqual(h_mismatch.status_code, 200)
            self.assertEqual(h_mismatch.response_headers.get("Content-Encoding"), "gzip")

            # 5. gzip;q=0 must serve uncompressed identity
            h_q0 = _StubHandler("/", headers={"Accept-Encoding": "gzip;q=0, identity"})
            h_q0._dashboard()
            self.assertEqual(h_q0.status_code, 200)
            self.assertNotIn("Content-Encoding", h_q0.response_headers)


class TestResponsesAndAnthropicStreamingParity(unittest.TestCase):
    def test_responses_midstream_channel_rejection_and_model_busy(self):
        acc = wb_accounts.Account({"uid": "u-resp-1", "accessToken": "tok", "realm": "cn"})
        up = _FakeUpstream([
            b'data: {"choices":[{"index":0,"delta":{"content":"hello"}}]}\n\n',
            b'data: {"code":11128,"msg":"Illegal API invocation","requestId":"secret-req"}\n\n',
            b'data: {"choices":[{"index":0,"delta":{"content":"never"}}]}\n\n',
            b'data: [DONE]\n\n',
        ])
        h = _StubHandler("/v1/responses")
        errors = []
        usages = []
        with mock.patch.object(wb_proxy, "record_error", side_effect=lambda *a, **kw: errors.append(kw)), \
                mock.patch.object(wb_proxy, "record_upstream_usage", side_effect=lambda *a, **kw: usages.append(kw)):
            h._responses_stream_response(
                up, "deepseek-v4.1-flash", set(), {}, {}, acc, time.time(), realm="cn")

        wire = h.body_bytes().decode("utf-8", "replace")
        self.assertTrue(up.closed)
        self.assertIn("event: error", wire)
        self.assertIn("channel_check_rejected", wire)
        self.assertNotIn("secret-req", wire)
        self.assertNotIn("response.completed", wire)
        self.assertNotIn("[DONE]", wire)
        self.assertEqual(len(usages), 0)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].get("outcome"), "channel_check_rejected")
        self.assertEqual(acc.throttle_wait("deepseek-v4.1-flash"), 0.0)

        # Model busy (14003) arms model-scoped cooldown only
        acc2 = wb_accounts.Account({"uid": "u-resp-2", "accessToken": "tok", "realm": "cn"})
        up_busy = _FakeUpstream([
            b'data: {"code":14003,"msg":"Model busy, try again later","retry_after":40}\n\n',
            b'data: [DONE]\n\n',
        ])
        h2 = _StubHandler("/v1/responses")
        with mock.patch.object(wb_proxy, "record_error"), \
                mock.patch.object(wb_proxy, "record_upstream_usage") as mock_usage:
            h2._responses_stream_response(
                up_busy, "deepseek-v4.1-flash", set(), {}, {}, acc2, time.time(), realm="cn")
        self.assertTrue(up_busy.closed)
        self.assertEqual(mock_usage.call_count, 0)
        self.assertGreater(acc2.throttle_wait("deepseek-v4.1-flash"), 0.0)
        self.assertEqual(acc2.throttle_wait("glm-5.1"), 0.0)

    def test_anthropic_midstream_channel_rejection_and_model_busy(self):
        acc = wb_accounts.Account({"uid": "u-anth-1", "accessToken": "tok", "realm": "cn"})
        up = _FakeUpstream([
            b'data: {"id":"cmpl-1","choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n',
            b'data: {"code":11128,"msg":"Illegal API invocation","requestId":"secret-req"}\n\n',
            b'data: {"choices":[{"index":0,"delta":{"content":"never"}}]}\n\n',
            b'data: [DONE]\n\n',
        ])
        h = _StubHandler("/v1/messages")
        errors = []
        usages = []
        with mock.patch.object(wb_proxy, "record_error", side_effect=lambda *a, **kw: errors.append(kw)), \
                mock.patch.object(wb_proxy, "record_upstream_usage", side_effect=lambda *a, **kw: usages.append(kw)):
            h._messages_stream_response(
                up, "deepseek-v4.1-flash", {}, acc, time.time(), realm="cn")

        wire = h.body_bytes().decode("utf-8", "replace")
        self.assertTrue(up.closed)
        self.assertIn("event: error", wire)
        self.assertIn("channel_check_rejected", wire)
        self.assertNotIn("secret-req", wire)
        self.assertNotIn("message_stop", wire)
        self.assertNotIn("[DONE]", wire)
        self.assertEqual(len(usages), 0)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].get("outcome"), "channel_check_rejected")
        self.assertEqual(acc.throttle_wait("deepseek-v4.1-flash"), 0.0)

        # Model busy (14003) arms model-scoped cooldown only
        acc2 = wb_accounts.Account({"uid": "u-anth-2", "accessToken": "tok", "realm": "cn"})
        up_busy = _FakeUpstream([
            b'data: {"code":14003,"msg":"Model busy, try again later","retry_after":35}\n\n',
            b'data: [DONE]\n\n',
        ])
        h2 = _StubHandler("/v1/messages")
        with mock.patch.object(wb_proxy, "record_error"), \
                mock.patch.object(wb_proxy, "record_upstream_usage") as mock_usage:
            h2._messages_stream_response(
                up_busy, "deepseek-v4.1-flash", {}, acc2, time.time(), realm="cn")
        self.assertTrue(up_busy.closed)
        self.assertEqual(mock_usage.call_count, 0)
        self.assertGreater(acc2.throttle_wait("deepseek-v4.1-flash"), 0.0)
        self.assertEqual(acc2.throttle_wait("glm-5.1"), 0.0)

    def test_anthropic_stream_idle_timeout_and_reset(self):
        # Keepalive-only stream exceeding timeout raises TimeoutError
        keepalives = [b": keepalive\n", b"\n", b": ping\n"]
        clock = iter([100.0, 102.0, 106.0, 120.0])
        with mock.patch.object(wb_proxy, "stream_data_idle_timeout", return_value=5.0), \
                mock.patch.object(wb_proxy.time, "monotonic", side_effect=lambda: next(clock)):
            with self.assertRaises(TimeoutError):
                list(wb_proxy.stream_messages_events(_FakeUpstream(keepalives), "deepseek-v4.1-flash", {}))

        # Real data: line resets last_data_at so total elapsed > cap still succeeds
        mixed = [
            b": keepalive\n",
            b'data: {"id":"m1","choices":[{"delta":{"content":"a"}}]}\n\n',
            b": keepalive\n",
            b'data: {"id":"m1","choices":[{"delta":{"content":"b"},"finish_reason":"stop"}]}\n\n',
            b"data: [DONE]\n\n",
        ]
        # t0=100, keepalive=103 (3<=5), data1 resets=104, keepalive=108 (4<=5), data2 resets=109, done=110
        clock_ok = iter([100.0, 103.0, 104.0, 108.0, 109.0, 110.0])
        with mock.patch.object(wb_proxy, "stream_data_idle_timeout", return_value=5.0), \
                mock.patch.object(wb_proxy.time, "monotonic", side_effect=lambda: next(clock_ok)):
            frames = list(wb_proxy.stream_messages_events(_FakeUpstream(mixed), "deepseek-v4.1-flash", {}))
        wire = b"".join(frames).decode("utf-8", "replace")
        self.assertIn("message_stop", wire)


class TestModelsProbeEndpoint(unittest.TestCase):
    def test_models_probe_requires_panel_auth(self):
        h = _StubHandler("/models/probe", body=b'{"model":"deepseek-v4.1-flash","realm":"cn"}', panel_ok=False)
        h.do_POST()
        self.assertEqual(h.status_code, 401)

    def test_models_probe_success_and_error_cases(self):
        tok_cn = _fake_jwt("uid-cn-1234567890", exp=int(time.time()) + 3600)
        acc_cn = wb_accounts.Account({
            "uid": "uid-cn-1234567890",
            "accessToken": tok_cn,
            "realm": "cn",
            "enabled": True,
        })
        fake_pool = types.SimpleNamespace(accounts=[acc_cn])

        ok_resp = _FakeUpstream([
            b'data: {"choices":[{"index":0,"delta":{"content":"pong"}}]}\n\n',
            b'data: [DONE]\n\n',
        ], status=200)

        with mock.patch.object(wb_proxy, "POOL", fake_pool), \
                mock.patch.object(wb_proxy, "_ensure_pools", return_value=(None, None)), \
                mock.patch.object(wb_accounts, "urlopen", return_value=ok_resp):
            h = _StubHandler("/models/probe", body=json.dumps({
                "model": "deepseek-v4.1-flash",
                "realm": "cn",
            }).encode("utf-8"), panel_ok=True)
            h.do_POST()

        self.assertEqual(h.status_code, 200)
        data = h.body_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["model"], "deepseek-v4.1-flash")
        self.assertEqual(data["realm"], "cn")
        self.assertEqual(data["account"], "uid-cn-1")
        self.assertEqual(data["status"], 200)
        self.assertIsInstance(data["ttfb_ms"], int)
        self.assertIsInstance(data["ttft_ms"], int)
        self.assertIsInstance(data["elapsed_ms"], int)
        self.assertIsNone(data["error_kind"])
        self.assertEqual(data["error"], "")
        raw_out = h.body_bytes().decode("utf-8")
        self.assertNotIn(tok_cn, raw_out)
        self.assertNotIn("uid-cn-1234567890", raw_out)
        self.assertNotIn("ping", raw_out)

        # Requested realm with no account -> ok=False, error_kind=no_account
        with mock.patch.object(wb_proxy, "POOL", fake_pool), \
                mock.patch.object(wb_proxy, "_ensure_pools", return_value=(None, None)):
            h_empty = _StubHandler("/models/probe", body=b'{"model":"gpt-6-sol","realm":"intl"}', panel_ok=True)
            h_empty.do_POST()
        self.assertEqual(h_empty.status_code, 200)
        d_empty = h_empty.body_json()
        self.assertFalse(d_empty["ok"])
        self.assertEqual(d_empty["error_kind"], "no_account")

        # Invalid realm -> 400
        h_bad = _StubHandler("/models/probe", body=b'{"model":"m","realm":"mars"}', panel_ok=True)
        h_bad.do_POST()
        self.assertEqual(h_bad.status_code, 400)

        # HTTP error with secret token in body must sanitize token
        err_body = io.BytesIO(f"unauthorized Bearer {tok_cn}".encode("utf-8"))
        http_err = urllib.error.HTTPError("https://example.invalid", 401, "Unauthorized", {}, err_body)
        with mock.patch.object(wb_proxy, "POOL", fake_pool), \
                mock.patch.object(wb_proxy, "_ensure_pools", return_value=(None, None)), \
                mock.patch.object(wb_accounts, "urlopen", side_effect=http_err):
            h_err = _StubHandler("/models/probe", body=b'{"model":"deepseek-v4.1-flash","realm":"cn"}', panel_ok=True)
            h_err.do_POST()
        d_err = h_err.body_json()
        self.assertFalse(d_err["ok"])
        self.assertEqual(d_err["status"], 401)
        self.assertEqual(d_err["error_kind"], "auth")
        self.assertNotIn(tok_cn, json.dumps(d_err))


class TestDiagnosticsSummaryEndpoint(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.acc_dir = os.path.join(self.tmp.name, "accounts")
        self.usage_dir = os.path.join(self.tmp.name, "usage")
        os.makedirs(self.acc_dir, exist_ok=True)
        os.makedirs(self.usage_dir, exist_ok=True)
        wb_tap.configure(accounts_dir=self.acc_dir, usage_dir=self.usage_dir)

    def tearDown(self):
        wb_tap.configure(accounts_dir=None, usage_dir=None)
        self.tmp.cleanup()

    def test_diagnostics_requires_panel_auth(self):
        h = _StubHandler("/diagnostics/summary", panel_ok=False)
        h.do_GET()
        self.assertEqual(h.status_code, 401)

    def test_diagnostics_summary_content_and_zero_secret_leaks(self):
        now = time.time()
        secret_uid_1 = "11112222-aaaa-bbbb-cccc-ddddeeeeffff"
        secret_uid_2 = "99998888-1111-2222-3333-444455556666"
        secret_email = "private.user@example.com"
        secret_api_key = "wb-very-secret-client-api-key-abcdef123456"
        secret_token = _fake_jwt(secret_uid_1, exp=int(now) + 3600)
        secret_prompt = "TOP_SECRET_USER_PROMPT_PAYLOAD_XYZ"

        acc_ready = wb_accounts.Account({
            "uid": secret_uid_1,
            "nickname": secret_email,
            "accessToken": secret_token,
            "realm": "cn",
            "enabled": True,
        })
        acc_banned = wb_accounts.Account({
            "uid": secret_uid_2,
            "nickname": "banned-user@example.com",
            "accessToken": "",
            "realm": "intl",
            "enabled": False,
            "accountBanned": True,
        })
        fake_pool = types.SimpleNamespace(accounts=[acc_ready, acc_banned])

        wb_settings.set_api_key(self.acc_dir, secret_api_key)
        wb_settings.set_account_max_concurrent(self.acc_dir, 2)
        wb_settings.set_realm_fallback_enabled(self.acc_dir, True)
        wb_tap.save_config(self.acc_dir, {"enabled": True, "max_size_mb": 25, "retention_days": 5})
        wb_tap.capture(
            body={"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": secret_prompt}]},
            text='data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n',
            accounts_dir=self.acc_dir,
            usage_dir=self.usage_dir,
            now=now,
        )

        usage_log = os.path.join(self.usage_dir, "usage.jsonl")
        rows = [
            {"at": now - 60, "model": "deepseek-v4.1-flash", "outcome": "completed", "account": secret_uid_1},
            {"at": now - 30, "model": "deepseek-v4.1-flash", "error": True, "status": 429, "outcome": "model_busy",
             "message": f"failed for {secret_email} prompt={secret_prompt}", "account": secret_uid_1},
            {"at": now - 20, "model": "deepseek-v4.1-flash", "error": True, "status": 400, "outcome": "channel_check_rejected"},
            # Older than 24h -> must NOT be counted
            {"at": now - 90000, "model": "deepseek-v4.1-flash", "error": True, "status": 500, "outcome": "failed"},
        ]
        with open(usage_log, "w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")

        with mock.patch.object(wb_proxy, "POOL", fake_pool), \
                mock.patch.object(wb_proxy, "ACCOUNTS_DIR", self.acc_dir), \
                mock.patch.object(wb_proxy, "USAGE_DIR", self.usage_dir), \
                mock.patch.object(wb_proxy, "USAGE_LOG", usage_log), \
                mock.patch.object(wb_proxy, "API_KEY", secret_api_key):
            h = _StubHandler("/diagnostics/summary", panel_ok=True)
            h.do_GET()

        self.assertEqual(h.status_code, 200)
        res = h.body_json()
        self.assertTrue(res["ok"])
        self.assertEqual(res["version"], wb_proxy._resolve_running_version())
        s = res["summary"]
        self.assertEqual(s["realms"]["cn"]["total"], 1)
        self.assertEqual(s["realms"]["cn"]["ready"], 1)
        self.assertEqual(s["realms"]["intl"]["total"], 1)
        self.assertEqual(s["realms"]["intl"]["banned"], 1)
        self.assertEqual(s["realms"]["intl"]["need_relogin"], 1)
        self.assertEqual(s["usage_24h"]["total"], 3)
        self.assertEqual(s["usage_24h"]["outcomes"]["completed"], 1)
        self.assertEqual(s["usage_24h"]["outcomes"]["model_busy"], 1)
        self.assertEqual(s["usage_24h"]["error_codes"]["429"], 1)
        self.assertEqual(s["usage_24h"]["error_codes"]["400"], 1)
        self.assertNotIn("500", s["usage_24h"]["error_codes"])
        self.assertEqual(s["config"]["concurrency"]["account_max_concurrent"], 2)
        self.assertTrue(s["config"]["cross_realm"]["realm_fallback_enabled"])
        self.assertIn("size_mb", s["config"]["tap"])
        self.assertIsInstance(res["text"], str)
        self.assertIn("wb-proxy Diagnostics Summary", res["text"])

        # Strict zero-leak assertion on entire serialized payload + text
        serialized = json.dumps(res, ensure_ascii=False)
        for forbidden in (
            secret_uid_1, secret_uid_1[:8],
            secret_uid_2, secret_uid_2[:8],
            secret_email, "banned-user@example.com",
            secret_api_key, secret_token, secret_prompt,
        ):
            self.assertNotIn(forbidden, serialized)


class TestNotifyEndpoints(unittest.TestCase):
    def test_notify_bodyless_allowlist(self):
        self.assertIn("/notify/test", wb_proxy.BODYLESS_PANEL_POSTS)
        self.assertIn("/notify/digest/run", wb_proxy.BODYLESS_PANEL_POSTS)

    def test_notify_routes_require_panel_auth(self):
        h_get = _StubHandler("/notify/config", panel_ok=False)
        h_get.do_GET()
        self.assertEqual(h_get.status_code, 401)

        for path in ("/notify/config", "/notify/test", "/notify/digest/run"):
            h_post = _StubHandler(path, body=b"{}", panel_ok=False)
            h_post.do_POST()
            self.assertEqual(h_post.status_code, 401, path)

    def test_notify_routes_wired_to_wb_notify_contract(self):
        fake_mod = mock.MagicMock()
        fake_mod.load_config.return_value = {"telegram": {"enabled": True, "bot_token": "raw-tok"}}
        fake_mod.public_config.side_effect = lambda c: {"telegram": {"enabled": True, "bot_token": "***", "has_bot_token": True}}
        fake_mod.save_config.return_value = {"telegram": {"enabled": True, "bot_token": "new-tok"}}
        fake_mod.get_state.return_value = {"last_digest_date": "2026-12-31", "last_digest_at": 1798675200.0}
        fake_mod.send_alert.return_value = {"telegram": {"ok": True}}
        fake_mod.send_daily_digest.return_value = {
            "ok": True,
            "sent": True,
            "date": "2026-12-31",
            "summary": {"total": 3},
            "notifications": {"telegram": {"ok": True}},
        }

        with mock.patch.object(wb_proxy, "wb_notify", fake_mod):
            # GET /notify/config
            h_get = _StubHandler("/notify/config", panel_ok=True)
            h_get.do_GET()
            self.assertEqual(h_get.status_code, 200)
            d_get = h_get.body_json()
            self.assertTrue(d_get["ok"])
            self.assertEqual(d_get["config"]["telegram"]["bot_token"], "***")
            self.assertEqual(d_get["last_digest_date"], "2026-12-31")
            fake_mod.load_config.assert_called_with(wb_proxy.ACCOUNTS_DIR)
            fake_mod.get_state.assert_called_with(wb_proxy.ACCOUNTS_DIR)

            # POST /notify/config
            payload = {"telegram": {"enabled": True, "bot_token": "new-tok", "chat_id": "123"}}
            h_save = _StubHandler("/notify/config", body=json.dumps(payload).encode("utf-8"), panel_ok=True)
            h_save.do_POST()
            self.assertEqual(h_save.status_code, 200)
            d_save = h_save.body_json()
            self.assertTrue(d_save["ok"])
            self.assertEqual(d_save["config"]["telegram"]["bot_token"], "***")
            fake_mod.save_config.assert_called_once_with(wb_proxy.ACCOUNTS_DIR, payload)

            # POST /notify/config validation error -> 400
            fake_mod.save_config.side_effect = ValueError("invalid webhook url")
            h_bad = _StubHandler("/notify/config", body=b'{"webhook":{"url":"ftp://bad"}}', panel_ok=True)
            h_bad.do_POST()
            self.assertEqual(h_bad.status_code, 400)
            fake_mod.save_config.side_effect = None

            # POST /notify/test (bodyless POST with `{}`)
            h_test = _StubHandler("/notify/test", body=b"{}", panel_ok=True)
            h_test.do_POST()
            self.assertEqual(h_test.status_code, 200)
            d_test = h_test.body_json()
            self.assertTrue(d_test["ok"])
            self.assertEqual(d_test["notifications"], {"telegram": {"ok": True}})
            fake_mod.send_alert.assert_called_once()

            # POST /notify/digest/run (bodyless POST with `{}`)
            h_dig = _StubHandler("/notify/digest/run", body=b"{}", panel_ok=True)
            h_dig.do_POST()
            self.assertEqual(h_dig.status_code, 200)
            d_dig = h_dig.body_json()
            self.assertTrue(d_dig["ok"])
            self.assertTrue(d_dig["sent"])
            self.assertEqual(d_dig["date"], "2026-12-31")
            fake_mod.send_daily_digest.assert_called_once_with(
                wb_proxy.POOL, wb_proxy.ACCOUNTS_DIR, wb_proxy.USAGE_DIR, force=True)

    def test_notify_routes_return_503_when_module_absent(self):
        with mock.patch.object(wb_proxy, "_get_notify_module", return_value=None):
            h = _StubHandler("/notify/config", panel_ok=True)
            h.do_GET()
            self.assertEqual(h.status_code, 503)


if __name__ == "__main__":
    unittest.main()
