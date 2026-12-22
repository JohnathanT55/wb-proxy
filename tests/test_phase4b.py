import base64
import gzip
import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "app"))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import wb_accounts        # noqa: E402
import wb_model_recovery  # noqa: E402
import wb_modelmap        # noqa: E402
import wb_pool_text       # noqa: E402
import wb_proxy           # noqa: E402
import wb_settings        # noqa: E402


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


class _FakeHandler(wb_proxy.Handler):
    def __init__(self, path="/models/recovery", method="GET", body=None):
        self.path = path
        self.command = method
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        self.rfile = io.BytesIO(raw)
        self.wfile = io.BytesIO()
        self.headers = {"Content-Length": str(len(raw))} if raw else {}
        self.status_code = None
        self.sent_body = b""

    def send_response(self, code, message=None):
        self.status_code = code

    def send_header(self, k, v):
        pass

    def end_headers(self):
        pass

    def _panel_ok(self):
        return True

    def _authorized(self):
        return True

    def _json_panel(self, code, obj):
        self.status_code = code
        self.sent_body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.wfile.write(self.sent_body)

    def _json(self, code, obj):
        self._json_panel(code, obj)


class TestPhase4BModelMapAndModalities(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_dir = wb_proxy.ACCOUNTS_DIR
        wb_proxy.ACCOUNTS_DIR = self.tmp.name

    def tearDown(self):
        wb_proxy.ACCOUNTS_DIR = self.old_dir
        self.tmp.cleanup()

    def test_modalities_json_and_is_chat_model(self):
        table = wb_modelmap.load_modalities()
        self.assertIn("models", table)
        self.assertGreaterEqual(len(table["models"]), 20)

        for bad in ("hy-image-3.5", "kling-video-v3", "minimax-video-h3", "wan-video-2", "text-embedding-3-small", "whisper-1"):
            self.assertFalse(wb_proxy.is_chat_model(bad), f"{bad} should be excluded from chat")

        self.assertFalse(wb_proxy.is_chat_model("brand-new-gen", meta={"videoGeneration": {"minSeconds": 5}}))
        self.assertFalse(wb_proxy.is_chat_model("mystery-media", meta={"tags": ["text-to-image"]}))

        for good in ("deepseek-v4.1-flash", "glm-5v-turbo", "hy4-preview", "gpt-6-astra"):
            self.assertTrue(wb_proxy.is_chat_model(good), f"{good} should remain chat-eligible")

    def test_fallback_map_precedence_and_settings(self):
        rules = {
            "claude-sonnet-4": "glm-5.3",
            "claude-*": "deepseek-v4.1-flash",
            "*": "hy4-preview",
            "same-model": "same-model",
        }
        wb_settings.set_model_fallback_map(self.tmp.name, rules)
        saved = wb_settings.model_fallback_map(self.tmp.name)
        self.assertNotIn("same-model", saved)

        avail = {"deepseek-v4.1-flash", "glm-5.3", "hy4-preview"}
        self.assertEqual(wb_modelmap.resolve_fallback_model("glm-5.3", avail, saved), ("glm-5.3", False))
        self.assertEqual(wb_modelmap.resolve_fallback_model("claude-sonnet-4", avail, saved), ("glm-5.3", True))
        self.assertEqual(wb_modelmap.resolve_fallback_model("claude-opus-4", avail, saved), ("deepseek-v4.1-flash", True))
        self.assertEqual(wb_modelmap.resolve_fallback_model("unknown-x", avail, saved), ("hy4-preview", True))
        self.assertEqual(wb_modelmap.resolve_fallback_model("missing-target", {"only-a"}, {"missing-target": "also-missing"}), ("missing-target", False))


class TestPhase4BModelRecovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_dir = wb_proxy.ACCOUNTS_DIR
        self.old_pool = wb_proxy.POOL
        wb_proxy.ACCOUNTS_DIR = self.tmp.name
        wb_model_recovery.reset_for_tests()

    def tearDown(self):
        wb_proxy.ACCOUNTS_DIR = self.old_dir
        wb_proxy.POOL = self.old_pool
        wb_model_recovery.reset_for_tests()
        self.tmp.cleanup()

    def test_11102_backoff_recovery_and_preserves_6004(self):
        t0 = 1000.0
        entry = wb_model_recovery.record_11102(
            "cn", "model-a", detail="11102", accounts_dir=self.tmp.name, now=t0, backoff_steps=(10, 20, 40)
        )
        self.assertEqual(entry["next_probe_at"], t0 + 10)
        wb_model_recovery.record_11102(
            "cn", "model-b", detail="11102", accounts_dir=self.tmp.name, now=t0 + 1, backoff_steps=(10, 20, 40)
        )
        wb_model_recovery.record_11102(
            "cn", "model-c", detail="11102", accounts_dir=self.tmp.name, now=t0 + 2, backoff_steps=(10, 20, 40)
        )

        # Persistence reload check
        wb_model_recovery.reset_for_tests()
        st = wb_model_recovery.status(self.tmp.name)
        self.assertEqual(st["suspect_count"], 3)

        acc = _make_account("cn-rec-1", realm="cn")
        cap_until = time.time() + 3600
        acc.model_caps["capped-model"] = {"reset": cap_until, "at": time.time()}
        acc.model_cooldowns["capped-model"] = cap_until
        pool = wb_accounts.AccountPool(self.tmp.name, lambda *a, **k: None)
        pool.accounts = [acc]

        # Sweep respects max_probes=2; model-a fails -> backoff 20s, model-b succeeds -> recovered
        seen = []

        def probe(a, m):
            seen.append(m)
            return {"ok": m == "model-b", "error": "still 11102"}

        res = wb_model_recovery.run_recovery_sweep(
            pool, probe, now=t0 + 15, max_probes=2, accounts_dir=self.tmp.name, backoff_steps=(10, 20, 40)
        )
        self.assertEqual(res["checked"], 2)
        self.assertEqual(res["recovered"], 1)
        self.assertEqual(seen, ["model-a", "model-b"])
        # 6004 cap must remain intact after recovery clear_error(keep_caps=True)
        self.assertGreater(acc.cap_until("capped-model"), 0)

        st2 = wb_model_recovery.status(self.tmp.name)
        suspect_map = {e["model"]: e for e in st2["suspect"]}
        self.assertEqual(suspect_map["model-a"]["next_probe_at"], t0 + 15 + 20)

        # Real traffic success clears suspect immediately
        self.assertTrue(wb_model_recovery.record_success("cn", "model-a", accounts_dir=self.tmp.name, now=t0 + 16))
        self.assertEqual(wb_model_recovery.status(self.tmp.name)["suspect_count"], 1)

    def test_recovery_http_routes(self):
        wb_model_recovery.record_11102("cn", "m-http", accounts_dir=self.tmp.name)
        acc = _make_account("cn-http-1", realm="cn")
        pool = wb_accounts.AccountPool(self.tmp.name, lambda *a, **k: None)
        pool.accounts = [acc]
        wb_proxy.POOL = pool

        h_get = _FakeHandler(path="/models/recovery", method="GET")
        h_get.do_GET()
        self.assertEqual(h_get.status_code, 200)
        data = json.loads(h_get.sent_body.decode("utf-8"))
        self.assertEqual(data["suspect_count"], 1)

        h_post = _FakeHandler(path="/models/recovery/run", method="POST")
        with mock.patch.object(wb_proxy, "probe_model_recovery", return_value={"ok": True}):
            h_post.do_POST()
        self.assertEqual(h_post.status_code, 200)
        res = json.loads(h_post.sent_body.decode("utf-8"))
        self.assertEqual(res["recovered"], 1)


class TestPhase4BLargeBodyGzipRetry(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_dir = wb_proxy.ACCOUNTS_DIR
        self.old_pool = wb_proxy.POOL
        wb_proxy.ACCOUNTS_DIR = self.tmp.name

    def tearDown(self):
        wb_proxy.ACCOUNTS_DIR = self.old_dir
        wb_proxy.POOL = self.old_pool
        self.tmp.cleanup()

    def test_large_non_cli_body_auto_gzip_and_11_128_plain_retry(self):
        acc = _make_account("cn-gz-1", realm="cn", product="workbuddy")
        pool = wb_accounts.AccountPool(self.tmp.name, lambda *a, **k: None)
        pool.accounts = [acc]
        wb_proxy.POOL = pool

        big_text = "x" * 70000
        payload = {
            "model": "deepseek-v4.1-flash",
            "messages": [
                {"role": "system", "content": "sys instructions"},
                {"role": "user", "content": big_text},
            ],
            "stream": True,
        }
        calls = []

        class _OkResp:
            def read(self, n=-1):
                return b""

            def close(self):
                pass

        def fake_urlopen(req, timeout=30, proxy=None):
            enc = req.get_header("Content-encoding")
            calls.append((req.full_url, enc, len(req.data or b""), req.data))
            if len(calls) == 1:
                raise urllib.error.HTTPError(
                    req.full_url, 400, "Bad Request", {},
                    io.BytesIO(b'{"code":"11-128","msg":"channel check failed"}'),
                )
            return _OkResp()

        wb_settings.set_large_body_gzip_enabled(self.tmp.name, True)
        with mock.patch.object(wb_proxy, "_ensure_pools", return_value=(wb_pool_text.TextPool(pool), None)), \
                mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen):
            resp, used_acc, _ = wb_proxy.open_upstream(payload, target_realm="cn")
            resp.close()

        self.assertEqual(used_acc.uid, acc.uid)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1], "gzip")
        self.assertTrue(gzip.decompress(calls[0][3]))
        # Stage 0 retries uncompressed on /v2/chat/completions before system relocation or /console
        self.assertIsNone(calls[1][1])
        self.assertTrue(calls[1][0].endswith(wb_proxy.CHAT_PATH))
        retried_json = json.loads(calls[1][3].decode("utf-8"))
        self.assertEqual(retried_json["messages"][0]["role"], "system")

        # Toggle off -> stays uncompressed from the start
        calls.clear()
        wb_settings.set_large_body_gzip_enabled(self.tmp.name, False)
        with mock.patch.object(wb_proxy, "_ensure_pools", return_value=(wb_pool_text.TextPool(pool), None)), \
                mock.patch.object(wb_accounts, "urlopen", side_effect=lambda req, **kw: (calls.append(req.get_header("Content-encoding")) or _OkResp())):
            resp2, _, _ = wb_proxy.open_upstream(payload, target_realm="cn")
            resp2.close()
        self.assertEqual(calls, [None])

        # Small body -> stays uncompressed even when toggle is on
        calls.clear()
        wb_settings.set_large_body_gzip_enabled(self.tmp.name, True)
        small_payload = {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}], "stream": True}
        with mock.patch.object(wb_proxy, "_ensure_pools", return_value=(wb_pool_text.TextPool(pool), None)), \
                mock.patch.object(wb_accounts, "urlopen", side_effect=lambda req, **kw: (calls.append(req.get_header("Content-encoding")) or _OkResp())):
            resp3, _, _ = wb_proxy.open_upstream(small_payload, target_realm="cn")
            resp3.close()
        self.assertEqual(calls, [None])


if __name__ == "__main__":
    unittest.main()
