import base64
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
APP_DIR = os.path.join(REPO_ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import wb_accounts  # noqa: E402
import wb_proxy     # noqa: E402
import wb_tap       # noqa: E402
import wb_tasks     # noqa: E402


def _fake_jwt(uid="u-1", exp=None):
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode()
    body = {"sub": uid, "iss": "https://copilot.tencent.com"}
    if exp is not None:
        body["exp"] = exp
    payload = base64.urlsafe_b64encode(json.dumps(body).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.sig"


class TestTapSizeAndAgePruning(unittest.TestCase):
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

    def test_tap_max_size_mb_config_and_size_pruning_reclaims_disk(self):
        cfg = wb_tap.save_config(self.acc_dir, {
            "enabled": True,
            "retention_days": 7,
            "max_sessions": 300,
            "max_size_mb": 20,
        })
        self.assertEqual(cfg["max_size_mb"], 20)
        cfg_unlim = wb_tap.save_config(self.acc_dir, {"max_size_mb": 0})
        self.assertEqual(cfg_unlim["max_size_mb"], 0)

        # Capture 10 bulky turns across distinct sessions (~25KB each -> ~300KB+ DB)
        t0 = 1_800_000_000
        big_text = "A" * 24000
        for i in range(10):
            wb_tap.capture(
                body={"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": f"session-{i} {big_text}"}]},
                text=f'data: {{"choices":[{{"delta":{{"content":"reply-{i} {big_text[:8000]}"}}}}]}}\n\ndata: [DONE]\n\n',
                accounts_dir=self.acc_dir,
                usage_dir=self.usage_dir,
                now=t0 + i * 60,
            )

        st_before = wb_tap.stats(usage_dir=self.usage_dir)
        self.assertEqual(st_before["turns"], 10)
        self.assertGreater(st_before["size_bytes"], 150_000)

        # Prune down to 260 KB cap -> oldest turns evicted, disk space shrunk, newest turns preserved!
        res = wb_tap.prune(
            accounts_dir=self.acc_dir,
            usage_dir=self.usage_dir,
            max_size_bytes=260_000,
            now=t0 + 1000,
        )
        self.assertGreater(res["turns"], 0)
        self.assertTrue(res["vacuumed"])
        self.assertLessEqual(res["size_bytes"], 260_000)
        st_after = wb_tap.stats(usage_dir=self.usage_dir)
        self.assertLess(st_after["turns"], 10)
        self.assertGreater(st_after["turns"], 0)
        # Newest session should survive while oldest sessions were evicted
        sessions = wb_tap.list_sessions(usage_dir=self.usage_dir, page=1, size=20)["items"]
        newest_users = [s["first_user"] for s in sessions]
        self.assertTrue(any("session-9" in u for u in newest_users))
        self.assertFalse(any("session-0" in u for u in newest_users))


class TestBillingCycleAndFrozenCredits(unittest.TestCase):
    def test_recurring_monthly_vs_onetime_expiry_and_placeholders(self):
        early = 1798732799  # 2026-12-31 23:59:59 +08:00
        late = 2033562418   # 2034

        # CN monthly pack uses CycleEndTime, NOT 2034 DeductionEndTime
        ts_cn, _ = wb_accounts._resolve_package_expiry(
            {"CycleEndTime": early, "DeductionEndTime": late * 1000},
            pkg_code="TCACA_code_008_cfWoLwvjU4",
        )
        self.assertEqual(int(ts_cn), early)

        # CN monthly pack with missing/placeholder CycleEndTime stays unknown (does NOT show 2034)
        ts_missing, txt_missing = wb_accounts._resolve_package_expiry(
            {"CycleEndTime": "1", "DeductionEndTime": late * 1000, "SlicePeriodUsageDetails": [{"CycleEndTime": 12345678901}]},
            pkg_code="TCACA_code_008_cfWoLwvjU4",
        )
        self.assertIsNone(ts_missing)
        self.assertEqual(txt_missing, "")

        # SlicePeriodUsageDetails ISO-UTC fallback when outer is placeholder
        ts_slice, _ = wb_accounts._resolve_package_expiry(
            {"CycleEndTime": "0000000001", "SlicePeriodUsageDetails": [{"CycleEndTime": "2026-12-31T15:59:59Z"}]},
            pkg_code="TCACA_code_035_ArVxJcGDsm",
        )
        self.assertEqual(int(ts_slice), early)

        # Invalid calendar date rejected cleanly
        ts_bad, _ = wb_accounts._parse_billing_timestamp("2026-02-29")
        self.assertIsNone(ts_bad)

        # One-time bonus/checkin pack keeps later DeductionEndTime
        ts_bonus, _ = wb_accounts._resolve_package_expiry(
            {"CycleEndTime": early, "DeductionEndTime": late * 1000},
            pkg_code="TCACA_code_053_E7ena9i4Ov",
        )
        self.assertEqual(int(ts_bonus), late)

    def test_frozen_credits_deducted_once_in_package_and_summary(self):
        acc = wb_accounts.Account({"uid": "u-bill-1", "accessToken": _fake_jwt("u-bill-1", exp=int(time.time()) + 3600), "realm": "cn"})
        # Case A: remain + used == size -> frozen not yet deducted from remain -> deduct once
        parsed_a = acc._parse_package_account({
            "PackageName": "Monthly",
            "PackageCode": "TCACA_code_008_cfWoLwvjU4",
            "CycleCapacitySizePrecise": "500.00",
            "CycleCapacityUsedPrecise": "100.00",
            "CycleCapacityRemainPrecise": "400.00",
            "CycleFrozenCapacityPrecise": "25.50",
        })
        self.assertEqual(parsed_a["frozen"], 25.5)
        self.assertEqual(parsed_a["remain"], 374.5)

        # Case B: remain already excluded frozen (374.5 + 100 != 500) -> do NOT deduct a second time
        parsed_b = acc._parse_package_account({
            "PackageName": "Monthly",
            "PackageCode": "TCACA_code_008_cfWoLwvjU4",
            "CycleCapacitySizePrecise": "500.00",
            "CycleCapacityUsedPrecise": "100.00",
            "CycleCapacityRemainPrecise": "374.50",
            "CycleFrozenCapacityPrecise": "25.50",
        })
        self.assertEqual(parsed_b["remain"], 374.5)

    def test_fetch_credits_fallback_exposes_top_level_frozen_sum(self):
        acc = wb_accounts.Account({
            "uid": "u-intl-1",
            "accessToken": _fake_jwt("u-intl-1", exp=int(time.time()) + 3600),
            "realm": "intl",
        })
        mock_resp = {
            "data": {
                "Response": {
                    "Data": {
                        "Accounts": [
                            {
                                "PackageName": "Global Monthly",
                                "PackageCode": "TCACA_code_035_ArVxJcGDsm",
                                "CapacityUnit": "credit",
                                "CycleCapacitySizePrecise": "500.00",
                                "CycleCapacityUsedPrecise": "100.00",
                                "CycleCapacityRemainPrecise": "400.00",
                                "CycleFrozenCapacityPrecise": "12.35",
                            },
                            {
                                "PackageName": "Global Bonus",
                                "PackageCode": "TCACA_code_037_WxOD3MpI2o",
                                "CapacityUnit": "credits",
                                "CycleCapacitySizePrecise": "200.00",
                                "CycleCapacityUsedPrecise": "50.00",
                                "CycleCapacityRemainPrecise": "142.35",
                                "CycleFrozenCapacityPrecise": "7.65",
                            },
                            {
                                "PackageName": "Non-Credit Point Pack",
                                "PackageCode": "TCACA_point_pack",
                                "CapacityUnit": "point",
                                "CycleCapacitySizePrecise": "1000.00",
                                "CycleCapacityUsedPrecise": "0.00",
                                "CycleCapacityRemainPrecise": "1000.00",
                                "CycleFrozenCapacityPrecise": "99.00",
                            },
                        ]
                    }
                }
            }
        }
        with mock.patch.object(wb_accounts, "http_json", return_value=mock_resp):
            res = acc._fetch_credits_fallback()

        self.assertTrue(res["ok"])
        credits = res["credits"]
        self.assertIn("frozen", credits)
        expected_frozen = round(sum(p["frozen"] for p in credits["packages"]), 2)
        self.assertEqual(credits["frozen"], 20.0)
        self.assertEqual(credits["frozen"], expected_frozen)
        self.assertEqual(len(credits["packages"]), 2)
        self.assertEqual(credits["size"], 700.0)
        self.assertEqual(credits["used"], 150.0)
        self.assertEqual(credits["remain"], 530.0)


class TestMidstreamErrorsAndTokenRecovery(unittest.TestCase):
    def test_midstream_channel_rejection_does_not_cooldown_or_complete(self):
        class _CapWFile:
            def __init__(self):
                self.chunks = []

            def write(self, data):
                self.chunks.append(data)

            def flush(self):
                pass

        class _ChannelRejectUpstream:
            def __init__(self):
                self.closed = False
                self._lines = [
                    b'data: {"choices":[{"index":0,"delta":{"content":"partial"}}]}\n\n',
                    b'data: {"code":11128,"msg":"Illegal API invocation","requestId":"secret-req-id"}\n\n',
                    b'data: {"choices":[{"delta":{"content":"after-denial"}}]}\n\n',
                    b'data: [DONE]\n\n',
                ]
                self._i = 0

            def __iter__(self):
                return self

            def __next__(self):
                if self._i >= len(self._lines):
                    raise StopIteration
                ln = self._lines[self._i]
                self._i += 1
                return ln

            def close(self):
                self.closed = True

        h = wb_proxy.Handler.__new__(wb_proxy.Handler)
        h.path = "/v1/chat/completions"
        h.wfile = _CapWFile()
        h.headers = {}
        h.key_entry = None
        h._client_model = "deepseek-v4.1-flash"
        h.send_response = lambda *a, **k: None
        h.send_header = lambda *a, **k: None
        h.end_headers = lambda *a, **k: None
        h._key_id = lambda: ""
        h._tap_capture = lambda **k: None

        acc = wb_accounts.Account({"uid": "u-mid-1", "accessToken": "tok", "realm": "cn"})
        up = _ChannelRejectUpstream()
        errors = []
        usage_calls = []

        with mock.patch.object(wb_proxy, "record_error", side_effect=lambda *a, **kw: errors.append((a, kw))), \
                mock.patch.object(wb_proxy, "record_upstream_usage", side_effect=lambda *a, **kw: usage_calls.append(kw)):
            h._chat_stream_response(up, "deepseek-v4.1-flash", {}, acc, time.time(), realm="cn")

        wire = b"".join(h.wfile.chunks).decode("utf-8", "replace")
        self.assertTrue(up.closed)
        self.assertIn("channel_check_rejected", wire)
        self.assertNotIn("secret-req-id", wire)
        self.assertNotIn("after-denial", wire)
        self.assertNotIn("[DONE]", wire)
        self.assertEqual(len(usage_calls), 0)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0][1].get("outcome"), "channel_check_rejected")
        self.assertEqual(acc.throttle_wait("deepseek-v4.1-flash"), 0.0)

    def test_midstream_model_busy_cools_only_that_model(self):
        res = wb_proxy.classify_midstream_error({
            "code": 14003,
            "msg": "Model busy, try again later",
            "retry_after": 45,
        })
        self.assertIsNotNone(res)
        self.assertEqual(res["kind"], "model_busy")
        self.assertEqual(res["status"], 429)
        self.assertEqual(res["retry_after"], 45)

    def test_note_access_expired_triggers_ready_refresh_and_guards_echoed_token(self):
        old_tok = _fake_jwt("u-exp-1", exp=int(time.time()) + 7200)
        new_tok = _fake_jwt("u-exp-1", exp=int(time.time()) + 86400)
        acc = wb_accounts.Account({"uid": "u-exp-1", "accessToken": old_tok, "refreshToken": "rt-1", "realm": "cn"})

        # Server says token expired even though local exp is +2h
        acc.note_access_expired()
        # Case 1: upstream echoes same expired token -> refresh returns False and persists rotated RT
        with mock.patch.object(wb_accounts, "http_json", return_value={"data": {"accessToken": old_tok, "refreshToken": "rt-2"}}):
            self.assertFalse(acc.ready(refresh=True))
        self.assertEqual(acc.refresh_token, "rt-2")
        self.assertTrue(acc._access_expired_hint)

        # Case 2: upstream returns fresh token -> ready() recovers and clears hint
        with mock.patch.object(wb_accounts, "http_json", return_value={"data": {"accessToken": new_tok, "refreshToken": "rt-3"}}):
            self.assertTrue(acc.ready(refresh=True))
        self.assertEqual(acc.access_token, new_tok)
        self.assertFalse(acc._access_expired_hint)


class TestAnthropicModelsAndCatTravel(unittest.TestCase):
    def test_as_anthropic_models_preserves_limits_and_capabilities(self):
        openai_payload = {
            "object": "list",
            "data": [
                {
                    "id": "deepseek-v4.1-flash",
                    "name": "DeepSeek V4.1 Flash",
                    "created": 1700000000,
                    "context_length": 1000000,
                    "max_output_tokens": 128000,
                    "supports_images": True,
                    "reasoning_supported_efforts": ["low", "high", "max"],
                    "reasoning_default_effort": "high",
                    "modalities": {"input": ["text", "image"], "output": ["text"]},
                },
                {
                    "id": "img-model",
                    "image_generation": True,
                    "context_length": 1000000,
                },
            ],
        }
        out = wb_proxy._as_anthropic_models(openai_payload)
        self.assertEqual(out["first_id"], "deepseek-v4.1-flash")
        self.assertEqual(out["last_id"], "img-model")
        m0 = out["data"][0]
        self.assertEqual(m0["type"], "model")
        self.assertEqual(m0["max_input_tokens"], 1000000)
        self.assertEqual(m0["max_tokens"], 128000)
        self.assertTrue(m0["capabilities"]["image_input"]["supported"])
        self.assertTrue(m0["capabilities"]["thinking"]["supported"])
        self.assertTrue(m0["capabilities"]["effort"]["high"]["supported"])
        self.assertFalse(m0["capabilities"]["effort"]["medium"]["supported"])
        # Media model does not receive chat token limits
        m1 = out["data"][1]
        self.assertNotIn("max_input_tokens", m1)
        self.assertNotIn("max_tokens", m1)

    def test_travel_status_handles_setup_unavailable_and_claim_reject(self):
        acc = wb_accounts.Account({"uid": "u-cat-1", "accessToken": "tok", "realm": "cn"})

        class _Resp:
            def __init__(self, obj):
                self._raw = json.dumps(obj).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return self._raw

        with mock.patch.object(wb_accounts, "urlopen", return_value=_Resp({"code": 0, "data": {"agreed": False}})):
            r_setup = wb_tasks.do_cat_travel(acc)
        self.assertFalse(r_setup["ok"])
        self.assertEqual(r_setup["action"], "setup")

        with mock.patch.object(wb_accounts, "urlopen", side_effect=[
            _Resp({"code": 0, "data": {"state": "arrived"}}),
            _Resp({"code": 50001, "msg": "already claimed"}),
        ]):
            r_claim = wb_tasks.do_cat_travel(acc)
        self.assertFalse(r_claim["ok"])
        self.assertIn("50001", r_claim["msg"])


if __name__ == "__main__":
    unittest.main()
