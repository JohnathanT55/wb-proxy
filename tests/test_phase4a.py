import base64
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "app"))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import wb_accounts         # noqa: E402
import wb_compat           # noqa: E402
import wb_identity         # noqa: E402
import wb_media_client     # noqa: E402
import wb_pool_text        # noqa: E402
import wb_proxy            # noqa: E402
import wb_settings         # noqa: E402
import wb_tasks            # noqa: E402
import wb_update_portable  # noqa: E402
import wb_updates          # noqa: E402


def _fake_jwt(uid="u-1", iss="https://copilot.tencent.com", exp=None):
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode()
    body = {"sub": uid, "iss": iss}
    if exp is not None:
        body["exp"] = exp
    payload = base64.urlsafe_b64encode(json.dumps(body).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.sig1234"


def _make_account(uid, realm="cn", **extra):
    data = {
        "uid": uid,
        "nickname": extra.pop("nickname", f"nick-{uid[:6]}"),
        "accessToken": extra.pop("accessToken", _fake_jwt(
            uid,
            iss=("https://copilot.tencent.com" if realm == "cn" else "https://www.workbuddy.ai"),
            exp=int(time.time()) + 86400,
        )),
        "refreshToken": extra.pop("refreshToken", f"rt-{uid}"),
        "realm": realm,
        "enabled": extra.pop("enabled", True),
    }
    data.update(extra)
    return wb_accounts.Account(data)


class _StubSSEUpstream:
    def __init__(self, chunks):
        self._lines = []
        for ch in chunks:
            if isinstance(ch, str):
                self._lines.append(ch.encode("utf-8"))
            else:
                self._lines.append(("data: " + json.dumps(ch, ensure_ascii=False) + "\n\n").encode("utf-8"))
        self._lines.append(b"data: [DONE]\n\n")
        self._idx = 0
        self.closed = False

    def readline(self):
        if self._idx >= len(self._lines):
            return b""
        line = self._lines[self._idx]
        self._idx += 1
        return line

    def __iter__(self):
        return self

    def __next__(self):
        line = self.readline()
        if not line:
            raise StopIteration
        return line

    def read(self, n=-1):
        return b"".join(self._lines[self._idx:])

    def close(self):
        self.closed = True


class _StubHandler(wb_proxy.Handler):
    def __init__(self):
        self.wfile = io.BytesIO()
        self.headers = {}
        self.path = "/v1/chat/completions"
        self.command = "POST"
        self.status_code = None
        self.response_headers = []
        self._client_model = ""
        self.key_entry = None
        self._tap_client_body = None

    def send_response(self, code, message=None):
        self.status_code = code

    def send_header(self, keyword, value):
        self.response_headers.append((keyword, value))

    def end_headers(self):
        pass

    def _key_id(self):
        return ""

    def _tap_capture(self, **kwargs):
        pass

    def _json(self, code, obj):
        self.status_code = code
        self.wfile.write(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


class TestPhase4AInboundCompat(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_dir = wb_proxy.ACCOUNTS_DIR
        self.old_usage_dir = wb_proxy.USAGE_DIR
        wb_proxy.ACCOUNTS_DIR = self.tmp.name
        wb_proxy.USAGE_DIR = os.path.join(self.tmp.name, "usage")
        os.makedirs(wb_proxy.USAGE_DIR, exist_ok=True)

    def tearDown(self):
        wb_proxy.ACCOUNTS_DIR = self.old_dir
        wb_proxy.USAGE_DIR = self.old_usage_dir
        self.tmp.cleanup()

    def test_v2_chat_completions_alias_registered(self):
        self.assertIn("/v2/chat/completions", wb_proxy._CHAT_PATHS)
        handler = _StubHandler()
        handler.path = "/v2/chat/completions"
        handler.headers = {"Content-Type": "application/json"}
        body = json.dumps({"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
        handler.rfile = io.BytesIO(body)
        handler.headers["Content-Length"] = str(len(body))
        dispatched = []
        with mock.patch.object(handler, "_authorized", return_value=True), \
                mock.patch.object(handler, "_dispatch_chat_post", side_effect=lambda p, pl: dispatched.append((p, pl)) or handler._json(200, {"ok": True})):
            handler.do_POST()
        self.assertEqual(handler.status_code, 200)
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0][0], "/v2/chat/completions")

    def test_clamp_max_tokens(self):
        body = {"max_tokens": 999999}
        changed, old_v, new_v = wb_compat.clamp_max_tokens(body, "deepseek-v4.1-flash", max_output_cap=8192)
        self.assertTrue(changed)
        self.assertEqual((old_v, new_v, body["max_tokens"]), (999999, 8192, 8192))

        gpt_body = {"max_tokens": 1}
        changed, old_v, new_v = wb_compat.clamp_max_tokens(gpt_body, "gpt-6-astra", max_output_cap=16384)
        self.assertTrue(changed)
        self.assertEqual((old_v, new_v, gpt_body["max_tokens"]), (1, 16, 16))

        other_body = {"max_tokens": 0}
        changed, _, _ = wb_compat.clamp_max_tokens(other_body, "hy4-preview", max_output_cap=None)
        self.assertTrue(changed)
        self.assertEqual(other_body["max_tokens"], 1)

        untouched = {"max_tokens": 50000}
        changed, _, _ = wb_compat.clamp_max_tokens(untouched, "custom-model", max_output_cap=None)
        self.assertFalse(changed)
        self.assertEqual(untouched["max_tokens"], 50000)

    def test_normalize_chat_images(self):
        msgs = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "describe"},
                    {"type": "image_url", "image_url": "https://example.com/a.png"},
                    {"type": "input_image", "image_url": "https://example.com/b.png", "detail": "high"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "QUJD"}},
                    {"type": "image", "source": {"type": "url", "url": "https://example.com/c.png"}},
                    {"type": "image_url", "image_url": {"url": "https://example.com/d.png"}},
                ],
            }
        ]
        norm = wb_compat.normalize_chat_images(msgs)
        parts = norm[0]["content"]
        self.assertEqual(parts[0], {"type": "text", "text": "describe"})
        self.assertEqual(parts[1], {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}})
        self.assertEqual(parts[2], {"type": "image_url", "image_url": {"url": "https://example.com/b.png", "detail": "high"}})
        self.assertEqual(parts[3], {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}})
        self.assertEqual(parts[4], {"type": "image_url", "image_url": {"url": "https://example.com/c.png"}})
        self.assertEqual(parts[5], {"type": "image_url", "image_url": {"url": "https://example.com/d.png"}})

    def test_reasoning_fallback_nonstream_and_stream(self):
        acc = _make_account("uid-rf-1", realm="cn")
        # Non-stream OFF
        wb_settings.set_reasoning_fallback_to_content(self.tmp.name, False)
        h_off = _StubHandler()
        up_off = _StubSSEUpstream([
            {"id": "c1", "choices": [{"delta": {"reasoning_content": "step by step"}, "finish_reason": "stop"}]},
        ])
        with mock.patch.object(wb_proxy, "record_upstream_usage"):
            h_off._chat_nonstream_response(up_off, "deepseek-v4.1-flash", {}, acc, time.time(), realm="cn")
        payload_off = json.loads(h_off.wfile.getvalue().decode("utf-8"))
        self.assertEqual(payload_off["choices"][0]["message"]["content"], "")

        # Non-stream ON
        wb_settings.set_reasoning_fallback_to_content(self.tmp.name, True)
        h_on = _StubHandler()
        up_on = _StubSSEUpstream([
            {"id": "c2", "choices": [{"delta": {"reasoning_content": "final thought"}, "finish_reason": "stop"}]},
        ])
        with mock.patch.object(wb_proxy, "record_upstream_usage"):
            h_on._chat_nonstream_response(up_on, "deepseek-v4.1-flash", {}, acc, time.time(), realm="cn")
        payload_on = json.loads(h_on.wfile.getvalue().decode("utf-8"))
        self.assertEqual(payload_on["choices"][0]["message"]["content"], "final thought")

        # Non-stream ON skipped when tool_calls exist
        msg_tc = {"role": "assistant", "content": "", "reasoning_content": "call tool", "tool_calls": [{"id": "t1"}]}
        self.assertFalse(wb_compat.apply_reasoning_fallback_to_message(msg_tc))
        self.assertEqual(msg_tc["content"], "")

        # Stream ON emits fallback text chunk before finish
        h_stream = _StubHandler()
        up_stream = _StubSSEUpstream([
            {"id": "c3", "choices": [{"delta": {"reasoning_content": "stream thought"}, "finish_reason": None}]},
            {"id": "c3", "choices": [{"delta": {}, "finish_reason": "stop"}]},
        ])
        with mock.patch.object(wb_proxy, "record_upstream_usage"):
            h_stream._chat_stream_response(up_stream, "deepseek-v4.1-flash", {}, acc, time.time(), realm="cn")
        stream_out = h_stream.wfile.getvalue().decode("utf-8")
        self.assertIn('"content": "stream thought"', stream_out)


class TestPhase4AConcurrencyAndCleanup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_dir = wb_proxy.ACCOUNTS_DIR
        self.old_retired = wb_proxy._endpoint_models_retired
        self.old_pool = wb_proxy.POOL
        self.old_versions = wb_identity.configure_versions({})
        wb_proxy.ACCOUNTS_DIR = self.tmp.name
        wb_proxy._endpoint_models_retired = False
        wb_proxy._ACCOUNT_INFLIGHT.clear()

    def tearDown(self):
        wb_proxy.ACCOUNTS_DIR = self.old_dir
        wb_proxy._endpoint_models_retired = self.old_retired
        wb_proxy.POOL = self.old_pool
        wb_identity.configure_versions({})
        wb_proxy._ACCOUNT_INFLIGHT.clear()
        self.tmp.cleanup()

    def test_per_realm_concurrency_slots_and_wait(self):
        wb_settings.set_account_max_concurrent(self.tmp.name, 2)
        wb_settings.set_account_max_concurrent_cn(self.tmp.name, 0)     # explicit unlimited overrides global 2
        wb_settings.set_account_max_concurrent_intl(self.tmp.name, 1)   # stricter cap for intl/global
        wb_settings.set_account_slot_wait_seconds(self.tmp.name, 0.25)

        self.assertEqual(wb_settings.effective_account_max_concurrent(self.tmp.name, "cn"), 0)
        self.assertEqual(wb_settings.effective_account_max_concurrent(self.tmp.name, "intl"), 1)
        self.assertEqual(wb_settings.effective_account_max_concurrent(self.tmp.name, None), 2)
        self.assertAlmostEqual(wb_proxy.account_slot_wait_max(), 0.25)

        cn_acc = _make_account("cn-slot-1", realm="cn")
        intl_acc = _make_account("intl-slot-1", realm="intl")

        self.assertTrue(wb_proxy.account_slot_acquire(cn_acc))
        self.assertTrue(wb_proxy.account_slot_acquire(cn_acc))
        self.assertTrue(wb_proxy.account_slot_acquire(intl_acc))
        self.assertFalse(wb_proxy.account_slot_acquire(intl_acc))
        wb_proxy.account_slot_release(intl_acc)
        self.assertTrue(wb_proxy.account_slot_acquire(intl_acc))
        wb_proxy.account_slot_release(intl_acc)
        self.assertEqual(wb_proxy.account_inflight_snapshot(), {})

        # Setting > 10 works (raised cap to 50)
        self.assertEqual(wb_settings.set_account_max_concurrent(self.tmp.name, 25), 25)
        with self.assertRaises(ValueError):
            wb_settings.set_account_max_concurrent(self.tmp.name, 51)
        with self.assertRaises(ValueError):
            wb_settings.set_account_slot_wait_seconds(self.tmp.name, 31.0)

    def test_media_cold_start_ua_and_no_device_token(self):
        acc = _make_account("cn-media-1", realm="cn")
        acc.device_token = "dev-tok-secret"
        cli_headers = acc.headers(purpose="media", media_identity="cli")
        self.assertNotIn("X-Device-Token", cli_headers)

        captured = {}

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"data":{"models":[]}}'

        def fake_urlopen(req, timeout=15, proxy=None):
            captured["url"] = req.full_url
            captured["ua"] = req.get_header("User-agent")
            return _FakeResp()

        with mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen):
            wb_media_client._get_json(acc, wb_media_client.CONFIG_PATH, 10)
        self.assertEqual(captured["ua"], wb_identity.desktop_cli_ua("cn"))

    def test_tasks_dynamic_ua_and_miniprogram_constant(self):
        self.assertEqual(wb_tasks.MINIPROGRAM_VERSION, "2.4.0")
        self.assertEqual(wb_tasks.MP_REPORT_HEADERS["X-Client-Version"], "2.4.0")
        wb_identity.configure_versions({"desktop_cn": "6.0.1"})
        self.assertEqual(wb_tasks.desktop_version(), "6.0.1")
        self.assertIn("6.0.1", wb_tasks.desktop_ua())

    def test_update_repository_version_injection_and_portable_parse(self):
        self.assertEqual(wb_settings.update_repository(self.tmp.name), "")
        self.assertEqual(wb_updates.configured_repository(self.tmp.name), "JohnathanT55/wb-proxy")
        self.assertEqual(wb_update_portable.REPO_DEFAULT, "JohnathanT55/wb-proxy")
        self.assertEqual(
            wb_settings.set_update_repository(self.tmp.name, "https://github.com/myuser/my-wb-hub.git"),
            "myuser/my-wb-hub",
        )
        self.assertEqual(wb_updates.configured_repository(self.tmp.name), "myuser/my-wb-hub")
        with self.assertRaises(ValueError):
            wb_settings.set_update_repository(self.tmp.name, "https://evil.example.com/a/b")

        wb_settings.set_update_repository(self.tmp.name, "")
        with mock.patch.object(wb_updates, "DEFAULT_REPOSITORY", ""):
            checker = wb_updates.UpdateChecker(
                current_version="2.1.3-local.abc",
                settings_dir=self.tmp.name,
            )
            checker._enabled_fn = lambda: True
            st = checker.check(manual=True)
            self.assertEqual(st.get("skipped"), "unconfigured")
            self.assertFalse(st.get("configured"))

        with mock.patch.dict(os.environ, {"WB_VERSION": "2.1.3-local.deadbeef"}):
            self.assertEqual(wb_proxy._resolve_running_version(), "2.1.3-local.deadbeef")
        with mock.patch.dict(os.environ, {"WB_VERSION": "invalid version!"}):
            self.assertEqual(wb_proxy._resolve_running_version(), wb_proxy.BASE_VERSION)

        # Portable updater fallback reads BASE_VERSION
        proxy_py = os.path.join(self.tmp.name, "wb_proxy.py")
        with open(proxy_py, "w", encoding="utf-8") as fh:
            fh.write('BASE_VERSION = "2.1.3-local"\nclass Handler:\n    server_version = "wb-proxy/" + _resolve_running_version()\n')
        self.assertEqual(wb_update_portable._served_version(proxy_py), "2.1.3-local")

    def test_fetch_endpoint_models_retires_on_404(self):
        intl_acc = _make_account("intl-disc-1", realm="intl")
        pool = wb_accounts.AccountPool(self.tmp.name, lambda *a, **k: None)
        pool.accounts = [intl_acc]
        wb_proxy.POOL = pool
        wb_proxy._models_cache["intl"] = {"data": [("deepseek-v4.1-flash", {})], "at": time.time()}
        calls = []

        def fake_urlopen(req, timeout=30, proxy=None):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b"not found"))

        with mock.patch.object(wb_proxy, "_ensure_pools", return_value=(wb_pool_text.TextPool(pool), None)), \
                mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen):
            res1 = wb_proxy.fetch_endpoint_models()
            res2 = wb_proxy.fetch_endpoint_models()

        self.assertTrue(wb_proxy._endpoint_models_retired)
        self.assertEqual(len(calls), 1)
        self.assertEqual(res1, ["deepseek-v4.1-flash"])
        self.assertEqual(res2, ["deepseek-v4.1-flash"])


if __name__ == "__main__":
    unittest.main()
