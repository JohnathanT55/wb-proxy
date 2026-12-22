import base64
import hashlib
import io
import json
import os
import sys
import time
import unittest
import urllib.error
from unittest import mock

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "app"))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import wb_accounts   # noqa: E402
import wb_proxy      # noqa: E402
import wb_scheduler  # noqa: E402


def _fake_jwt(uid, exp=None):
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode()
    body = {"sub": uid}
    if exp is not None:
        body["exp"] = exp
    payload = base64.urlsafe_b64encode(json.dumps(body).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.sig"


class TestPhase2ErrorCodes(unittest.TestCase):
    def test_11101_is_model_scoped(self):
        self.assertIn(11101, wb_proxy.MODEL_SCOPED_ERROR_CODES)

    def test_6020_queue_waiting_no_cool_no_rotate(self):
        self.assertTrue(wb_proxy.rate_limit_is_queue_waiting('{"code":6020,"msg":"queue.waiting"}'))
        self.assertTrue(wb_proxy.rate_limit_is_queue_waiting('{"code":"6020"}'))
        self.assertTrue(wb_proxy.rate_limit_is_queue_waiting('upstream queue.waiting'))
        self.assertFalse(wb_proxy.rate_limit_is_queue_waiting('{"code":6004,"msg":"limit"}'))

        acc1 = wb_accounts.Account({"uid": "aaaaaaaa-0000-0000-0000-000000000001", "accessToken": "t1", "refreshToken": "r1", "realm": "intl"})
        acc2 = wb_accounts.Account({"uid": "bbbbbbbb-0000-0000-0000-000000000002", "accessToken": "t2", "refreshToken": "r2", "realm": "intl"})
        calls = []

        class _FakeTexts:
            def accounts(self):
                return [acc1, acc2]

            def apply_remaining_weights(self, *args, **kwargs):
                pass

            def count_ready(self, *args, **kwargs):
                return 2

            def pick_for_session(self, **kwargs):
                return acc1 if not calls else acc2

        class _FakePool:
            accounts = [acc1, acc2]

            def apply_remaining_weights(self, *args, **kwargs):
                pass

            class affinity:
                @staticmethod
                def demote(*args):
                    raise AssertionError("queue.waiting must not demote affinity")

        def fake_urlopen(req, timeout=120, proxy=""):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(
                req.full_url, 429, "Too Many Requests", hdrs={},
                fp=io.BytesIO(b'{"code":6020,"msg":"queue.waiting"}'),
            )

        with mock.patch.object(wb_proxy, "_ensure_pools", return_value=(_FakeTexts(), None)), \
             mock.patch.object(wb_proxy, "POOL", _FakePool()), \
             mock.patch.object(wb_proxy, "account_slot_acquire", return_value=True), \
             mock.patch.object(wb_proxy, "account_slot_release"), \
             mock.patch.object(wb_proxy, "upstream_timeouts", return_value=(10.0, 10.0)), \
             mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen):
            with self.assertRaises(wb_proxy.RateLimited):
                wb_proxy.open_upstream(
                    {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                    target_realm="intl",
                )

        self.assertEqual(len(calls), 1)
        self.assertEqual(acc1.cooldown_until, 0)
        self.assertEqual(acc1.soft_streak, 0)
        self.assertEqual(acc1.model_cooldowns, {})


class TestPhase2StreamingAndToolCalls(unittest.TestCase):
    def test_stream_tool_call_normalizer_protects_ids_and_fills_defaults(self):
        norm = wb_proxy.StreamToolCallNormalizer()
        c1 = {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_abc", "function": {"name": "search", "arguments": "{\"q\":"}}]}}]}
        norm.normalize_chunk(c1)
        self.assertEqual(c1["choices"][0]["delta"]["tool_calls"][0]["id"], "call_abc")
        self.assertEqual(c1["choices"][0]["delta"]["tool_calls"][0]["type"], "function")

        c2 = {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "   ", "function": {"name": "", "arguments": "\"hi\"}"}}]}}]}
        norm.normalize_chunk(c2)
        self.assertNotIn("id", c2["choices"][0]["delta"]["tool_calls"][0])
        self.assertNotIn("name", c2["choices"][0]["delta"]["tool_calls"][0]["function"])

        # First chunk missing id & name, second chunk supplies name.
        c3 = {"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "", "function": {"arguments": "{"}}]}}]}
        norm.normalize_chunk(c3)
        self.assertTrue(c3["choices"][0]["delta"]["tool_calls"][0]["id"].startswith("call_wb_"))
        self.assertEqual(c3["choices"][0]["delta"]["tool_calls"][0]["type"], "function")
        c4 = {"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "", "function": {"name": "fetch", "arguments": "}"}}]}}]}
        norm.normalize_chunk(c4)
        self.assertNotIn("id", c4["choices"][0]["delta"]["tool_calls"][0])
        self.assertEqual(c4["choices"][0]["delta"]["tool_calls"][0]["function"]["name"], "fetch")

    def test_aggregate_stream_ignores_blank_subsequent_id(self):
        lines = [
            b'data: {"id":"c1","choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_keep","function":{"name":"go","arguments":"{"}}]}}]}\n',
            b'data: {"id":"c1","choices":[{"delta":{"tool_calls":[{"index":0,"id":"","function":{"name":"","arguments":"}"}}]}}]}\n',
            b'data: [DONE]\n',
        ]
        res = wb_proxy.aggregate_stream(lines, "deepseek-v4.1-flash", "r1")
        tcs = res["choices"][0]["message"]["tool_calls"]
        self.assertEqual(len(tcs), 1)
        self.assertEqual(tcs[0]["id"], "call_keep")
        self.assertEqual(tcs[0]["function"]["name"], "go")
        self.assertEqual(tcs[0]["function"]["arguments"], "{}")

    def test_stream_idle_timeout_env_and_heartbeat_disconnect(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WB_STREAM_IDLE_TIMEOUT", None)
            self.assertEqual(wb_proxy.stream_data_idle_timeout(), 120.0)
        with mock.patch.dict(os.environ, {"WB_STREAM_IDLE_TIMEOUT": "0"}, clear=False):
            self.assertEqual(wb_proxy.stream_data_idle_timeout(), 0.0)
        with mock.patch.dict(os.environ, {"WB_STREAM_IDLE_TIMEOUT": "bad"}, clear=False):
            self.assertEqual(wb_proxy.stream_data_idle_timeout(), 120.0)

        aborted = []

        def broken_write(_data):
            raise BrokenPipeError("client closed")

        hb = wb_proxy.SSEHeartbeat(broken_write, interval=0.05, on_disconnect=lambda: aborted.append(True))
        time.sleep(0.18)
        hb.close()
        self.assertEqual(aborted, [True])


class TestPhase2ProtocolParity(unittest.TestCase):
    def test_anthropic_top_k_and_strict_tool(self):
        chat = wb_proxy.messages_to_chat({
            "model": "deepseek-v4.1-flash",
            "top_k": 40,
            "tools": [{"name": "t1", "description": "d", "strict": True, "input_schema": {"type": "object"}}],
            "messages": [{"role": "user", "content": "hi"}],
        })
        self.assertEqual(chat["top_k"], 40)
        self.assertTrue(chat["tools"][0]["function"]["strict"])

    def test_responses_content_filter_maps_to_incomplete(self):
        obj = wb_proxy.chat_to_response({
            "choices": [{"message": {"role": "assistant", "content": "partial"}, "finish_reason": "content_filter"}],
        }, "deepseek-v4.1-flash")
        self.assertEqual(obj["status"], "incomplete")
        self.assertEqual(obj["incomplete_details"], {"reason": "content_filter"})


class TestPhase2KeepaliveAndAccountSafety(unittest.TestCase):
    def test_keepalive_due_72h_14d_and_unknown_exp_throttle(self):
        now = 1_800_000_000.0
        # 60h left -> inside 72h default lead -> due
        self.assertTrue(wb_scheduler.keepalive_due(now + 60 * 3600, now=now))
        # 10 days left, refreshed 2 days ago -> not due
        self.assertFalse(wb_scheduler.keepalive_due(now + 10 * 86400, now=now, last_refresh_at=now - 2 * 86400))
        # 30 days left, refreshed 15 days ago -> 14-day floor -> due
        self.assertTrue(wb_scheduler.keepalive_due(now + 30 * 86400, now=now, last_refresh_at=now - 15 * 86400))
        # unknown expiry, refreshed 2h ago -> 24h throttle -> not due
        self.assertFalse(wb_scheduler.keepalive_due(0, now=now, last_refresh_at=now - 2 * 3600))
        # unknown expiry, refreshed 25h ago -> due
        self.assertTrue(wb_scheduler.keepalive_due(0, now=now, last_refresh_at=now - 25 * 3600))

    def test_device_headers_toggle(self):
        acc = wb_accounts.Account({"uid": "11111111-0000-0000-0000-000000000001", "accessToken": "tok", "realm": "cn"})
        with mock.patch.dict(os.environ, {"WB_DEVICE_HEADERS": "off"}, clear=False):
            self.assertFalse(wb_accounts.device_headers_enabled())
            h_off = acc.headers(purpose="billing")
            self.assertNotIn("X-Machine-ID", h_off)
            self.assertNotIn("X-Session-ID", h_off)
        with mock.patch.dict(os.environ, {"WB_DEVICE_HEADERS": "hub"}, clear=False):
            self.assertTrue(wb_accounts.device_headers_enabled())
            h_on = acc.headers(purpose="billing")
            self.assertIn("X-Machine-ID", h_on)
            self.assertIn("X-Session-ID", h_on)

    def test_refresh_logs_rt_fingerprint_and_sets_last_refresh_at(self):
        rt = "secret-refresh-token-value"
        expected_fp = hashlib.sha256(rt.encode("utf-8")).hexdigest()[:8]
        acc = wb_accounts.Account({"uid": "u1", "accessToken": "old", "refreshToken": rt, "realm": "intl"})
        with mock.patch.object(wb_accounts, "http_json", side_effect=RuntimeError("HTTP 429 rate limit")):
            ok = acc.refresh()
        self.assertFalse(ok)
        self.assertIn(f"rt={expected_fp}", acc.last_error)
        self.assertNotIn(rt, acc.last_error)

        new_tok = _fake_jwt("u1", exp=int(time.time()) + 86400)
        acc.credits = {"remain": 100, "need_relogin": True}
        with mock.patch.object(wb_accounts, "http_json", return_value={"data": {"accessToken": new_tok, "refreshToken": "rt2"}}):
            ok2 = acc.refresh()
        self.assertTrue(ok2)
        self.assertGreater(acc.last_refresh_at, 0)
        self.assertNotIn("need_relogin", acc.credits)

    def test_credits_two_consecutive_401_marks_need_relogin(self):
        acc = wb_accounts.Account({"uid": "u2", "accessToken": "old", "refreshToken": "", "realm": "cn"})
        acc.credits = {"remain": 500}
        with mock.patch.object(wb_accounts, "http_json", side_effect=RuntimeError("HTTP 401 Unauthorized")):
            r1 = acc._fetch_credits_cn_detailed()
            self.assertFalse(r1["ok"])
            self.assertFalse(r1["need_relogin"])
            self.assertNotIn("need_relogin", acc.credits)
            r2 = acc._fetch_credits_cn_detailed()
            self.assertFalse(r2["ok"])
            self.assertTrue(r2["need_relogin"])
            self.assertTrue(acc.credits["need_relogin"])

    def test_login_ttl_and_expected_uid_lock(self):
        self.assertEqual(wb_accounts.LOGIN_TTL_SECONDS, 900)
        pool = wb_accounts.AccountPool.__new__(wb_accounts.AccountPool)
        pool._lock = __import__("threading").RLock()
        pool.logins = {"st1": {"created": time.time(), "realm": "intl", "platform": "CLI", "expected_uid": "expected-uid-1234"}}
        wrong_tok = _fake_jwt("other-uid-9999")
        with mock.patch.object(wb_accounts, "http_json", return_value={"code": 0, "data": {"accessToken": wrong_tok}}):
            res = pool.poll_login("st1")
        self.assertEqual(res["status"], "error")
        self.assertIn("wrong account", res["message"])
        self.assertNotIn("st1", pool.logins)

    def test_clear_error_keep_caps_preserves_6004(self):
        acc = wb_accounts.Account({"uid": "u3", "accessToken": "tok", "realm": "cn"})
        future = time.time() + 3600
        acc.note_model_cap("hy3", future)
        acc.note_error("HTTP 429", model="hy3", until=future)
        acc.clear_error(model="hy3", keep_caps=True)
        self.assertGreater(acc.model_cooldowns.get("hy3", 0), time.time())


if __name__ == "__main__":
    unittest.main()
