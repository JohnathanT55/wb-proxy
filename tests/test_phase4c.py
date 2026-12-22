import base64
import io
import json
import os
import socket
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "app"))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import wb_account_risk  # noqa: E402
import wb_accounts      # noqa: E402
import wb_proxy         # noqa: E402
import wb_settings      # noqa: E402
import wb_tasks         # noqa: E402
import wb_watchdog      # noqa: E402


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
    def __init__(self, path="/", method="GET", body=None):
        self.path = path
        self.command = method
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        self.rfile = io.BytesIO(raw)
        self.wfile = io.BytesIO()
        self.headers = {"Content-Length": str(len(raw))} if raw else {}
        self.status_code = None
        self.sent_body = b""
        self._client_model = ""
        self.key_entry = None
        self._tap_client_body = None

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

    def _key_id(self):
        return ""

    def _tap_capture(self, **kwargs):
        pass

    def _json_panel(self, code, obj):
        self.status_code = code
        self.sent_body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.wfile.write(self.sent_body)

    def _json(self, code, obj):
        self._json_panel(code, obj)


class _DelayedSSEUpstream:
    def __init__(self, frames):
        # frames: list of (delay_s, chunk_dict)
        self._frames = list(frames)
        self._idx = 0
        self.closed = False

    def readline(self):
        if self._idx >= len(self._frames):
            return b""
        delay, payload = self._frames[self._idx]
        self._idx += 1
        if delay:
            time.sleep(delay)
        if payload == "[DONE]":
            return b"data: [DONE]\n\n"
        return ("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8")

    def __iter__(self):
        return self

    def __next__(self):
        line = self.readline()
        if not line:
            raise StopIteration
        return line

    def close(self):
        self.closed = True


class TestPhase4CWatchdog(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_dir = wb_proxy.ACCOUNTS_DIR
        self.old_pool = wb_proxy.POOL
        wb_proxy.ACCOUNTS_DIR = self.tmp.name

    def tearDown(self):
        wb_proxy.ACCOUNTS_DIR = self.old_dir
        wb_proxy.POOL = self.old_pool
        self.tmp.cleanup()

    def test_ssrf_blocking_and_redirect_revalidation(self):
        for bad_url in (
            "file:///etc/passwd",
            "http://127.0.0.1:8788/health",
            "http://10.0.0.1/admin",
            "http://169.254.169.254/latest/meta-data",
            "http://[::1]:8080/",
            "http://[::ffff:127.0.0.1]/",
        ):
            with self.assertRaises(ValueError, msg=bad_url):
                wb_watchdog.validate_public_url(bad_url)

        def fake_resolver(host, port, proto=0):
            if host == "public.example.com":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
            if host == "internal.example.com":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.5", port))]
            raise OSError("unknown host")

        class _RedirectOpener:
            def open(self, req, timeout=15):
                raise urllib.error.HTTPError(
                    req.full_url, 302, "Found",
                    {"Location": "http://internal.example.com/secret"},
                    io.BytesIO(b""),
                )

        with self.assertRaises(ValueError):
            wb_watchdog.safe_fetch_url(
                "https://public.example.com/start",
                resolver=fake_resolver,
                opener=_RedirectOpener(),
            )

    def test_fingerprint_diff_llm_fallback_readonly_comp_and_notify(self):
        html_v1 = """
        <html><head><title>WorkBuddy</title>
        <script nonce="abc123" src="/assets/app.a1b2c3d4.js?t=111"></script></head>
        <body><h1>Home</h1><nav><a href="/login">Login</a></nav>
        <script>const p = "/v2/chat/completions"; const timestamp="999";</script></body></html>
        """
        html_v1_noise = html_v1.replace("abc123", "xyz789").replace("a1b2c3d4", "99887766").replace("t=111", "t=222").replace("999", "888")
        html_v2 = html_v1.replace("/v2/chat/completions", "/v3/chat/completions")

        fp1 = wb_watchdog.extract_structural_fingerprint(html_v1, "text/html")
        fp1_noise = wb_watchdog.extract_structural_fingerprint(html_v1_noise, "text/html")
        fp2 = wb_watchdog.extract_structural_fingerprint(html_v2, "text/html")
        self.assertEqual(fp1["hash"], fp1_noise["hash"])
        self.assertNotEqual(fp1["hash"], fp2["hash"])
        diff = wb_watchdog.diff_fingerprints(fp1, fp2)
        self.assertTrue(diff["changed"])

        analysis_ok = wb_watchdog.analyze_diff(
            "https://www.workbuddy.cn/", diff,
            llm_config={"enabled": True, "base_url": "https://llm.example/v1", "model": "m1", "api_key": "k"},
            llm_poster=lambda ep, pl, hd, to: {"choices": [{"message": {"content": "API upgraded to v3"}}]},
        )
        self.assertEqual(analysis_ok["severity"], "critical")
        self.assertEqual(analysis_ok["engine"], "rules+llm")

        analysis_fb = wb_watchdog.analyze_diff(
            "https://www.workbuddy.cn/", diff,
            llm_config={"enabled": True, "base_url": "https://llm.example/v1", "model": "m1"},
            llm_poster=lambda *a: (_ for _ in ()).throw(RuntimeError("llm down")),
        )
        self.assertEqual(analysis_fb["engine"], "rules")
        self.assertIn("llm down", analysis_fb["llm_error"])

        # SMTP + AstrBot notifications mocked
        smtp_sent = []
        bot_sent = []

        class _FakeSMTP:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def starttls(self):
                pass

            def login(self, u, p):
                smtp_sent.append(("login", u))

            def send_message(self, msg):
                smtp_sent.append(("send", msg["Subject"]))

        cfg = wb_watchdog.normalize_config({
            "enabled": True,
            "targets": ["https://www.workbuddy.cn/"],
            "check_compensation": True,
            "smtp": {"enabled": True, "host": "smtp.example.com", "port": 587, "username": "u", "password": "pw", "to_addr": "a@b.c"},
            "astrbot": {"enabled": True, "webhook_url": "http://127.0.0.1:6185/hook", "token": "btok", "target_id": "123"},
        })
        notify_res = wb_watchdog.send_notifications(
            "Test", "warning", "body", cfg,
            smtp_factory=lambda c: _FakeSMTP(),
            http_poster=lambda url, body, headers, to: bot_sent.append((url, headers.get("Authorization"), body)),
        )
        self.assertTrue(notify_res["smtp"]["ok"])
        self.assertTrue(notify_res["astrbot"]["ok"])
        self.assertEqual(len(smtp_sent), 2)
        self.assertEqual(bot_sent[0][1], "Bearer btok")

        # Run check verifies baseline init, diff alert, and read-only compensation (never calls claim_compensation)
        cn_acc = _make_account("cn-wd-1", realm="cn")
        pool = wb_accounts.AccountPool(self.tmp.name, lambda *a, **k: None)
        pool.accounts = [cn_acc]
        wb_proxy.POOL = pool

        with mock.patch.object(wb_tasks, "claim_compensation", side_effect=AssertionError("MUST NOT claim")):
            run1 = wb_watchdog.run_check(
                self.tmp.name, cfg, pool=pool,
                fetcher=lambda u: {"body": html_v1, "content_type": "text/html"},
                comp_checker=lambda a: {"ok": True, "eligible": True, "msg": "100 credits"},
                notify_fn=lambda t, s, m, c: {"mocked": True, "severity": s},
            )
            self.assertEqual(run1["changed_count"], 0)
            self.assertTrue(run1["notifications"]["mocked"])

            run2 = wb_watchdog.run_check(
                self.tmp.name, cfg, pool=pool,
                fetcher=lambda u: {"body": html_v2, "content_type": "text/html"},
                comp_checker=lambda a: {"ok": True, "eligible": False},
                notify_fn=lambda t, s, m, c: {"mocked": True, "severity": s},
            )
            self.assertEqual(run2["changed_count"], 1)
            self.assertEqual(run2["notifications"]["severity"], "critical")

    def test_watchdog_secret_masking_and_http_routes(self):
        # Save config with secrets
        h_cfg = _FakeHandler(path="/watchdog/config", method="POST", body={
            "enabled": True,
            "targets": ["https://www.workbuddy.cn/"],
            "llm": {"enabled": False, "api_key": "llm-secret-1"},
            "smtp": {"enabled": False, "password": "smtp-secret-2"},
            "astrbot": {"enabled": False, "token": "bot-secret-3"},
        })
        h_cfg.do_POST()
        self.assertEqual(h_cfg.status_code, 200)
        masked = json.loads(h_cfg.sent_body.decode("utf-8"))["config"]
        self.assertEqual(masked["llm"]["api_key"], "***")
        self.assertTrue(masked["llm"]["has_api_key"])
        self.assertEqual(masked["smtp"]["password"], "***")
        self.assertEqual(masked["astrbot"]["token"], "***")

        # Update with "***" and "" preserves stored secrets
        h_upd = _FakeHandler(path="/watchdog/config", method="POST", body={
            "interval_hours": 6,
            "llm": {"api_key": "***"},
            "smtp": {"password": ""},
        })
        h_upd.do_POST()
        stored = wb_settings.watchdog_config(self.tmp.name)
        self.assertEqual(stored["interval_hours"], 6)
        self.assertEqual(stored["llm"]["api_key"], "llm-secret-1")
        self.assertEqual(stored["smtp"]["password"], "smtp-secret-2")
        self.assertEqual(stored["astrbot"]["token"], "bot-secret-3")

        # HTTP status / run / ack / test-notify
        h_st = _FakeHandler(path="/watchdog/status", method="GET")
        h_st.do_GET()
        self.assertEqual(h_st.status_code, 200)
        self.assertNotIn("llm-secret-1", h_st.sent_body.decode("utf-8"))

        with mock.patch.object(wb_watchdog, "run_check", return_value={"changed_count": 0, "error_count": 0}):
            h_run = _FakeHandler(path="/watchdog/run", method="POST")
            h_run.do_POST()
            self.assertEqual(h_run.status_code, 200)

        h_ack = _FakeHandler(path="/watchdog/ack", method="POST", body={})
        h_ack.do_POST()
        self.assertEqual(h_ack.status_code, 200)

        with mock.patch.object(wb_watchdog, "send_notifications", return_value={"smtp": {"ok": True}}):
            h_tn = _FakeHandler(path="/watchdog/test-notify", method="POST")
            h_tn.do_POST()
            self.assertEqual(h_tn.status_code, 200)


class TestPhase4CRiskAndObservability(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_dir = wb_proxy.ACCOUNTS_DIR
        self.old_usage_dir = wb_proxy.USAGE_DIR
        self.old_usage_log = wb_proxy.USAGE_LOG
        self.old_pool = wb_proxy.POOL
        wb_proxy.ACCOUNTS_DIR = self.tmp.name
        wb_proxy.USAGE_DIR = os.path.join(self.tmp.name, "usage")
        wb_proxy.USAGE_LOG = os.path.join(wb_proxy.USAGE_DIR, "usage.jsonl")
        os.makedirs(wb_proxy.USAGE_DIR, exist_ok=True)

    def tearDown(self):
        wb_proxy.ACCOUNTS_DIR = self.old_dir
        wb_proxy.USAGE_DIR = self.old_usage_dir
        wb_proxy.USAGE_LOG = self.old_usage_log
        wb_proxy.POOL = self.old_pool
        self.tmp.cleanup()

    def test_risk_center_persistence_dedup_and_http_routes(self):
        pool = wb_accounts.AccountPool(self.tmp.name, lambda *a, **k: None)
        wb_proxy.POOL = pool
        t0 = time.time()
        e1 = wb_account_risk.record_event(self.tmp.name, "u1", "cn", "need_relogin", "critical", "401 need relogin", now=t0)
        e2 = wb_account_risk.record_event(self.tmp.name, "u1", "cn", "need_relogin", "critical", "401 need relogin", now=t0 + 60)
        self.assertEqual(e1["id"], e2["id"])
        self.assertEqual(e2["count"], 2)

        wb_account_risk.record_event(self.tmp.name, "u2", "intl", "breaker_tripped", "warning", "breaker", now=t0 + 70)

        h_list = _FakeHandler(path="/accounts/risks", method="GET")
        h_list.do_GET()
        self.assertEqual(h_list.status_code, 200)
        s = json.loads(h_list.sent_body.decode("utf-8"))
        self.assertEqual(s["unacked"], 2)
        self.assertEqual(s["critical"], 1)

        # Single ack
        h_ack1 = _FakeHandler(path="/accounts/risks/ack", method="POST", body={"id": e1["id"]})
        h_ack1.do_POST()
        self.assertEqual(json.loads(h_ack1.sent_body.decode("utf-8"))["unacked"], 1)

        # Ack all
        h_ack_all = _FakeHandler(path="/accounts/risks/ack", method="POST", body={})
        h_ack_all.do_POST()
        self.assertEqual(json.loads(h_ack_all.sent_body.decode("utf-8"))["unacked"], 0)

        # Clear all
        h_clr = _FakeHandler(path="/accounts/risks/clear", method="POST", body={})
        h_clr.do_POST()
        self.assertEqual(json.loads(h_clr.sent_body.decode("utf-8"))["total"], 0)

    def test_inactive_7d_warning_and_expiring_today_merge(self):
        old_ts = time.time() - 8 * 86400
        acc = _make_account("u-inact-1", realm="cn", lastUsedAt=old_ts)
        acc.save(self.tmp.name)
        with open(acc.path, encoding="utf-8") as fh:
            loaded = wb_accounts.Account(json.load(fh), acc.path)
        self.assertEqual(loaded.last_used_at, int(old_ts))
        pub = loaded.public()
        self.assertTrue(pub["inactiveWarning"])
        self.assertGreaterEqual(pub["inactiveDays"], 8)
        self.assertTrue(loaded.ready())  # soft warning only, never blocks dispatch

        today = time.strftime("%Y-%m-%d")
        pkgs = [
            {"name": "Pack A", "package_code": "p1", "remain": 100.0, "is_expired": False, "days_left": 0, "cycle_end_time": f"{today} 23:59:59"},
            {"name": "Pack B", "package_code": "p2", "remain": 250.5, "is_expired": False, "days_left": 0, "cycle_end_time": f"{today} 20:00:00"},
            {"name": "Pack C", "package_code": "p3", "remain": 500.0, "is_expired": False, "days_left": 5, "cycle_end_time": "2099-01-01 00:00:00"},
        ]
        earliest, exp_today = wb_accounts._summarize_expiring_packages(pkgs)
        self.assertEqual(exp_today["count"], 2)
        self.assertAlmostEqual(exp_today["remain"], 350.5)
        self.assertEqual(earliest["same_day_count"], 2)
        self.assertAlmostEqual(earliest["same_day_remain"], 350.5)

    def test_ttfb_vs_ttft_split_and_legacy_rollup(self):
        # Streaming: first frame is empty role chunk, second frame carries content
        acc = _make_account("u-lat-1", realm="cn")
        h = _FakeHandler()
        t_start = time.time()
        up = _DelayedSSEUpstream([
            (0.01, {"id": "c1", "choices": [{"delta": {"role": "assistant"}, "finish_reason": None}]}),
            (0.08, {"id": "c1", "choices": [{"delta": {"content": "hello"}, "finish_reason": "stop"}]}),
            (0.0, "[DONE]"),
        ])
        recorded = []
        with mock.patch.object(wb_proxy, "record_upstream_usage", side_effect=lambda *a, **kw: recorded.append(kw)):
            h._chat_stream_response(up, "deepseek-v4.1-flash", {}, acc, t_start, realm="cn")
        self.assertEqual(len(recorded), 1)
        ttfb = recorded[0]["ttfb_ms"]
        ttft = recorded[0]["ttft_ms"]
        self.assertIsNotNone(ttfb)
        self.assertIsNotNone(ttft)
        self.assertGreater(ttft, ttfb)

        # Non-stream aggregate_stream also splits first_chunk_at vs first_token_at
        up2 = _DelayedSSEUpstream([
            (0.01, {"id": "c2", "choices": [{"delta": {"role": "assistant"}, "finish_reason": None}]}),
            (0.06, {"id": "c2", "choices": [{"delta": {"content": "world"}, "finish_reason": "stop"}]}),
            (0.0, "[DONE]"),
        ])
        agg = wb_proxy.aggregate_stream(up2, "deepseek-v4.1-flash", None)
        self.assertGreater(agg["first_token_at"], agg["first_chunk_at"])

        # Usage rollup backwards-compatible with legacy row missing ttfb_ms
        usage_file = os.path.join(wb_proxy.USAGE_DIR, "usage.jsonl")
        now = time.time()
        with open(usage_file, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": now - 2, "model": "m1", "realm": "cn", "outcome": "completed", "elapsed_ms": 500, "ttft_ms": 200}) + "\n")
            fh.write(json.dumps({"at": now - 1, "model": "m1", "realm": "cn", "outcome": "completed", "elapsed_ms": 600, "ttfb_ms": 100, "ttft_ms": 300}) + "\n")
        perf = wb_proxy._perf_stats_uncached(sample=100)
        self.assertEqual(perf["ttft_ms"]["avg"], 250)
        self.assertEqual(perf["ttfb_ms"]["avg"], 100)

    def test_single_credits_refresh_and_reorder_with_note(self):
        a1 = _make_account("uid-ord-1", realm="cn", nickname="A1", note="VIP主力")
        a2 = _make_account("uid-ord-2", realm="cn", nickname="A2", note="备用")
        a1.save(self.tmp.name)
        a2.save(self.tmp.name)
        pool = wb_accounts.AccountPool(self.tmp.name, lambda *a, **k: None)
        pool.load()
        wb_proxy.POOL = pool

        # Single credit refresh
        target_acc = pool.get(a1.uid)

        def fake_fetch():
            target_acc.credits = {"remain": 888, "expiring_today": None}
            return {"ok": True, "credits": target_acc.credits}

        with mock.patch.object(target_acc, "fetch_credits", side_effect=fake_fetch):
            h_cr = _FakeHandler(path="/accounts/credits/refresh", method="POST", body={"uid": a1.uid})
            h_cr.do_POST()
        self.assertEqual(h_cr.status_code, 200)
        self.assertEqual(json.loads(h_cr.sent_body.decode("utf-8"))["credits"]["remain"], 888)

        # Reorder persists across pool reload & preserves note
        h_ro = _FakeHandler(path="/accounts/reorder", method="POST", body={"uids": [a2.uid, a1.uid]})
        h_ro.do_POST()
        self.assertEqual(h_ro.status_code, 200)
        self.assertEqual(json.loads(h_ro.sent_body.decode("utf-8"))["uids"], [a2.uid, a1.uid])

        reloaded = wb_accounts.AccountPool(self.tmp.name, lambda *a, **k: None)
        reloaded.load()
        self.assertEqual([a.uid for a in reloaded.accounts], [a2.uid, a1.uid])
        self.assertEqual(reloaded.get(a1.uid).note, "VIP主力")
        self.assertEqual(reloaded.get(a2.uid).sort_order, 0)
        self.assertEqual(reloaded.get(a1.uid).sort_order, 1)


if __name__ == "__main__":
    unittest.main()
