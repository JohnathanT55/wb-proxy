import base64
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "app"))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import wb_accounts   # noqa: E402
import wb_identity   # noqa: E402
import wb_settings   # noqa: E402


def _fake_jwt(uid="u-1", iss="https://copilot.tencent.com", exp=None):
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode()
    body = {"sub": uid, "iss": iss}
    if exp is not None:
        body["exp"] = exp
    payload = base64.urlsafe_b64encode(json.dumps(body).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.sig"


def _make_account(uid, realm="cn", **extra):
    exp = extra.pop("exp", int(time.time()) + 86400)
    iss = "https://copilot.tencent.com" if realm == "cn" else "https://www.workbuddy.ai"
    data = {
        "uid": uid,
        "nickname": extra.pop("nickname", f"nick-{uid[:8]}"),
        "accessToken": extra.pop("accessToken", _fake_jwt(uid, iss=iss, exp=exp)),
        "refreshToken": extra.pop("refreshToken", f"rt-{uid}"),
        "expiresAt": extra.pop("expiresAt", exp),
        "realm": realm,
        "enabled": extra.pop("enabled", True),
    }
    data.update(extra)
    return wb_accounts.Account(data)


class TestV240CatalogRotation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pool = wb_accounts.AccountPool(self.tmp.name, log=lambda *a, **k: None)

    def tearDown(self):
        self.tmp.cleanup()

    def test_representative_candidates_ordering_filtering_and_no_chat_mutation(self):
        now = time.time()
        a_ready1 = _make_account("cn-ready-1", realm="cn")
        a_ready2 = _make_account("cn-ready-2", realm="cn")
        a_cooling = _make_account("cn-cool-1", realm="cn")
        a_cooling.cooldown_until = now + 600
        a_disabled = _make_account("cn-dis-1", realm="cn", enabled=False)
        a_banned = _make_account("cn-ban-1", realm="cn")
        a_banned.account_banned = True
        a_expired = _make_account("cn-exp-1", realm="cn")
        a_expired.token_expired = True
        a_notok = _make_account("cn-notok-1", realm="cn", accessToken="")
        a_skipped = _make_account("cn-skip-1", realm="cn")
        a_intl = _make_account("intl-1", realm="intl")

        # Put cooling before ready in pool.accounts to verify ready-first ordering.
        self.pool.accounts = [
            a_disabled, a_banned, a_expired, a_notok,
            a_cooling, a_skipped, a_ready1, a_intl, a_ready2,
        ]
        self.pool._catalog_skip_until[a_skipped.uid] = now + 300
        cursor_before = self.pool._cursor

        with mock.patch.object(wb_accounts.Account, "refresh", side_effect=AssertionError("must not refresh")):
            cands = self.pool.representative_candidates("cn", limit=5)

        self.assertEqual([a.uid for a in cands], ["cn-ready-1", "cn-ready-2", "cn-cool-1"])
        # Limit truncation respected
        self.assertEqual(
            [a.uid for a in self.pool.representative_candidates("cn", limit=2)],
            ["cn-ready-1", "cn-ready-2"],
        )
        self.assertEqual(self.pool.representative_candidates("cn", limit=0), [])
        # Chat dispatch state untouched
        self.assertEqual(self.pool._cursor, cursor_before)
        self.assertEqual(a_ready1.last_used_at, 0)
        self.assertEqual(a_ready1.cooldown_until, 0.0)
        self.assertEqual(a_ready2.cooldown_until, 0.0)

        # Once the skip TTL expires, a_skipped becomes eligible again
        self.pool._catalog_skip_until[a_skipped.uid] = now - 1
        cands_after = self.pool.representative_candidates("cn", limit=5)
        self.assertIn("cn-skip-1", [a.uid for a in cands_after])
        self.assertNotIn(a_skipped.uid, self.pool._catalog_skip_until)

    def test_mark_catalog_auth_failure_transient_does_not_affect_chat(self):
        a1 = _make_account("cn-tr-1", realm="cn")
        a2 = _make_account("cn-tr-2", realm="cn")
        self.pool.accounts = [a1, a2]
        self.pool.cost_ledger_enabled = False
        self.pool.idle_weight_per_hour = 0.0

        self.pool.mark_catalog_auth_failure(a1, revoked=False, ttl=300)

        # Catalog skips a1, rotates to a2
        cands = self.pool.representative_candidates("cn", limit=5)
        self.assertEqual([a.uid for a in cands], ["cn-tr-2"])
        self.assertGreater(self.pool._catalog_skip_until.get(a1.uid, 0.0), time.time() + 250)

        # Chat dispatch is completely unaffected
        self.assertFalse(a1.token_expired)
        self.assertEqual(a1.cooldown_until, 0.0)
        self.assertTrue(a1.ready(refresh=False))
        picked = self.pool.pick(realm="cn")
        self.assertIsNotNone(picked)
        self.assertEqual(picked.uid, a1.uid)

        # Re-adding the account clears any catalog skip window
        self.pool.add(_make_account("cn-tr-1", realm="cn"))
        self.assertNotIn("cn-tr-1", self.pool._catalog_skip_until)

    def test_mark_catalog_auth_failure_revoked_persists_and_records_risk(self):
        a1 = _make_account("cn-rev-1", realm="cn")
        a2 = _make_account("cn-rev-2", realm="cn")
        self.pool.add(a1)
        self.pool.add(a2)
        self.pool._catalog_skip_until[a1.uid] = time.time() + 300

        with mock.patch.object(a1, "_record_risk_event", wraps=a1._record_risk_event) as spy_risk:
            self.pool.mark_catalog_auth_failure(a1, revoked=True, ttl=300)

        self.assertTrue(a1.token_expired)
        self.assertNotIn(a1.uid, self.pool._catalog_skip_until)
        spy_risk.assert_called_once()
        self.assertEqual(spy_risk.call_args.args[0], "catalog_token_revoked")
        self.assertEqual(spy_risk.call_args.args[1], "critical")

        # Excluded from both catalog candidates and chat ready()
        self.assertEqual([a.uid for a in self.pool.representative_candidates("cn")], ["cn-rev-2"])
        self.assertFalse(a1.ready(refresh=False))

        # Persisted to disk and survives reload
        self.assertTrue(os.path.isfile(a1.path))
        with open(a1.path, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertTrue(saved.get("tokenExpired"))

        reloaded = wb_accounts.AccountPool(self.tmp.name, log=lambda *a, **k: None)
        reloaded.load()
        reloaded_a1 = reloaded.get("cn-rev-1")
        self.assertIsNotNone(reloaded_a1)
        self.assertTrue(reloaded_a1.token_expired)
        self.assertEqual([a.uid for a in reloaded.representative_candidates("cn")], ["cn-rev-2"])


class TestV240PollLoginHardening(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pool = wb_accounts.AccountPool(self.tmp.name, log=lambda *a, **k: None)

    def tearDown(self):
        self.tmp.cleanup()

    def test_poll_login_uses_retries_1_and_pops_state_immediately(self):
        state = "st-retries-1"
        self.pool.logins[state] = {
            "created": time.time(),
            "platform": "CLI",
            "realm": "cn",
            "proxy_slot": "",
            "proxy": "",
            "auto_slot": False,
            "expected_uid": "",
            "region": "",
        }
        tok = _fake_jwt("u-login-1", iss="https://copilot.tencent.com", exp=int(time.time()) + 3600)
        captured_kwargs = {}
        state_in_logins_during_add = []

        orig_add = self.pool.add

        def spy_add(acc):
            state_in_logins_during_add.append(state in self.pool.logins)
            return orig_add(acc)

        def fake_http_json(url, **kwargs):
            captured_kwargs.update(kwargs)
            return {"code": 0, "data": {"accessToken": tok, "refreshToken": "rt-1"}}

        with mock.patch.object(wb_accounts, "http_json", side_effect=fake_http_json), \
             mock.patch.object(self.pool, "add", side_effect=spy_add), \
             mock.patch.object(wb_accounts.Account, "checkin", return_value={"ok": True}):
            res = self.pool.poll_login(state)

        self.assertEqual(res["status"], "ok")
        self.assertEqual(captured_kwargs.get("retries"), 1)
        # State MUST already be removed before add() / checkin() runs
        self.assertEqual(state_in_logins_during_add, [False])
        self.assertNotIn(state, self.pool.logins)
        self.assertNotIn(state, self.pool._login_polling)

    def test_poll_login_concurrent_calls_do_not_double_exchange(self):
        state = "st-concurrent-1"
        self.pool.logins[state] = {
            "created": time.time(),
            "platform": "CLI",
            "realm": "intl",
            "proxy_slot": "",
            "proxy": "",
            "auto_slot": False,
            "expected_uid": "",
            "region": "",
        }
        tok = _fake_jwt("u-conc-1", iss="https://www.workbuddy.ai", exp=int(time.time()) + 3600)
        entered = threading.Event()
        release = threading.Event()
        http_calls = []

        def slow_http_json(url, **kwargs):
            http_calls.append(kwargs.get("retries"))
            entered.set()
            release.wait(timeout=5)
            return {"code": 0, "data": {"accessToken": tok, "refreshToken": "rt-conc"}}

        results = {}

        def worker1():
            results["t1"] = self.pool.poll_login(state)

        with mock.patch.object(wb_accounts, "http_json", side_effect=slow_http_json), \
             mock.patch.object(wb_accounts.urllib.request, "urlopen", side_effect=RuntimeError("skip profile")), \
             mock.patch.dict(sys.modules, {"wb_region": mock.MagicMock(complete_intl_onboarding=mock.MagicMock(return_value={"ok": True}))}):
            t1 = threading.Thread(target=worker1)
            t1.start()
            self.assertTrue(entered.wait(timeout=5))
            # Second concurrent poll must NOT touch upstream while first is in flight
            results["t2"] = self.pool.poll_login(state)
            release.set()
            t1.join(timeout=5)
            # Third poll after token received must also NOT touch upstream
            results["t3"] = self.pool.poll_login(state)

        self.assertEqual(http_calls, [1])
        self.assertEqual(results["t1"]["status"], "ok")
        self.assertEqual(results["t2"]["status"], "pending")
        self.assertEqual(results["t3"]["status"], "unknown")

    def test_poll_login_pending_releases_inflight_guard_for_next_poll(self):
        state = "st-pending-1"
        self.pool.logins[state] = {
            "created": time.time(),
            "platform": "CLI",
            "realm": "cn",
            "proxy_slot": "",
            "proxy": "",
            "auto_slot": False,
            "expected_uid": "",
            "region": "",
        }
        with mock.patch.object(wb_accounts, "http_json", return_value={"code": wb_accounts.LOGIN_PENDING, "msg": "waiting"}):
            r1 = self.pool.poll_login(state)
            r2 = self.pool.poll_login(state)
        self.assertEqual(r1["status"], "pending")
        self.assertEqual(r2["status"], "pending")
        self.assertIn(state, self.pool.logins)
        self.assertNotIn(state, self.pool._login_polling)


class TestV240DeviceTokenHeadroom(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        wb_accounts.reload_device_token(self.tmp.name)

    def tearDown(self):
        wb_accounts.reload_device_token(self.tmp.name)
        self.tmp.cleanup()

    def test_device_token_accepts_128kib_visible_ascii_and_rejects_oversize_or_invalid(self):
        self.assertEqual(wb_accounts._DEVICE_TOKEN_MAX_BYTES, 131072)

        tok_128k = "A" * 131072
        tok_over = "A" * 131073
        tok_crlf = "valid-prefix\r\nX-Injected: 1"
        tok_space = "has space inside"
        tok_non_ascii = "token-中文"

        # Account-level device_token
        acc_ok = _make_account("cn-dt-ok", realm="cn", deviceToken=tok_128k)
        self.assertEqual(len(acc_ok.device_token), 131072)
        self.assertEqual(acc_ok._device_token(), tok_128k)
        self.assertEqual(acc_ok.headers(purpose="chat").get("X-Device-Token"), tok_128k)

        acc_over = _make_account("cn-dt-over", realm="cn", deviceToken=tok_over)
        self.assertEqual(acc_over.device_token, "")
        self.assertEqual(acc_over._device_token(), "")

        for bad in (tok_crlf, tok_space, tok_non_ascii):
            acc_bad = _make_account("cn-dt-bad", realm="cn", deviceToken=bad)
            self.assertEqual(acc_bad.device_token, "")

        # File-based resolve_device_token up to 128 KiB (with trailing newline)
        tok_file = os.path.join(self.tmp.name, "device.token")
        with open(tok_file, "w", encoding="utf-8") as fh:
            fh.write(tok_128k + "\n")
        with mock.patch.object(wb_settings, "upstream_config", return_value={"device_token_file": tok_file}):
            resolved = wb_accounts.reload_device_token(self.tmp.name)
        self.assertEqual(resolved, tok_128k)

        # File-based > 128 KiB rejected
        with open(tok_file, "w", encoding="utf-8") as fh:
            fh.write(tok_over)
        with mock.patch.object(wb_settings, "upstream_config", return_value={"device_token_file": tok_file}):
            resolved_over = wb_accounts.reload_device_token(self.tmp.name)
        self.assertEqual(resolved_over, "")

        # Literal > 128 KiB and CRLF rejected, 128 KiB accepted
        with mock.patch.object(wb_settings, "upstream_config", return_value={"device_token": tok_128k}):
            self.assertEqual(wb_accounts.reload_device_token(self.tmp.name), tok_128k)
        with mock.patch.object(wb_settings, "upstream_config", return_value={"device_token": tok_over}):
            self.assertEqual(wb_accounts.reload_device_token(self.tmp.name), "")
        with mock.patch.object(wb_settings, "upstream_config", return_value={"device_token": tok_crlf}):
            self.assertEqual(wb_accounts.reload_device_token(self.tmp.name), "")

        # Respects wb_identity.omit_device_token_for_realm when provided
        with mock.patch.object(wb_identity, "omit_device_token_for_realm", create=True, side_effect=lambda r: r == "cn"):
            self.assertEqual(acc_ok._device_token(), "")


class TestV240ExpiringCreditsHelper(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pool = wb_accounts.AccountPool(self.tmp.name, log=lambda *a, **k: None)
        self.pool.cost_ledger_enabled = False
        self.pool.idle_weight_per_hour = 0.0

    def tearDown(self):
        self.tmp.cleanup()

    def test_earliest_expiry_ts_handles_formats_and_skips_ineligible_packages(self):
        now = time.time()
        ts_2d = int(now + 2 * 86400)
        ts_5d = int(now + 5 * 86400)
        ts_past = int(now - 3600)
        ts_sentinel = int(now + 900 * 86400)

        acc = _make_account("cn-exp-helper", realm="cn")
        self.assertIsNone(acc.earliest_expiry_ts())

        acc.credits = {
            "packages": [
                {"name": "expired", "remain": 50, "expire_ts": ts_past, "is_expired": False},
                {"name": "flagged_expired", "remain": 50, "expire_ts": ts_2d, "is_expired": True},
                {"name": "depleted", "remain": 0, "expire_ts": int(now + 3600)},
                {"name": "enterprise", "package_code": "enterprise", "remain": 100, "expire_ts": int(now + 1800)},
                {"name": "no_exp", "no_expiry": True, "remain": 100, "expire_ts": int(now + 1800)},
                {"name": "point_pack", "unit": "point", "remain": 100, "expire_ts": int(now + 1800)},
                {"name": "sentinel", "remain": 100, "expire_ts": ts_sentinel},
                {"name": "valid_5d", "remain": 100, "expire_time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts_5d))},
                {"name": "valid_2d", "remain": 20, "expire_time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts_2d))},
            ]
        }
        earliest = acc.earliest_expiry_ts()
        self.assertIsInstance(earliest, float)
        self.assertAlmostEqual(earliest, float(ts_2d), delta=2.0)

        # Fallback to days_left when no timestamp string/number is present
        acc_days = _make_account("cn-exp-days", realm="cn")
        acc_days.credits = {"packages": [{"name": "d1", "remain": 10, "days_left": 1.5}]}
        ts_days = acc_days.earliest_expiry_ts()
        self.assertIsNotNone(ts_days)
        self.assertAlmostEqual(ts_days, now + 1.5 * 86400.0, delta=5.0)

        # Only ineligible packages -> None
        acc_none = _make_account("cn-exp-none", realm="cn")
        acc_none.credits = {"packages": [{"name": "empty", "remain": 0, "expire_ts": ts_2d}]}
        self.assertIsNone(acc_none.earliest_expiry_ts())

    def test_pick_prefer_expiring_true_vs_default_false(self):
        now = time.time()
        a_none = _make_account("cn-p-none", realm="cn")
        a_late = _make_account("cn-p-late", realm="cn")
        a_late.credits = {"packages": [{"name": "late", "remain": 50, "expire_ts": int(now + 10 * 86400)}]}
        a_soon = _make_account("cn-p-soon", realm="cn")
        a_soon.credits = {"packages": [{"name": "soon", "remain": 50, "expire_ts": int(now + 1 * 86400)}]}
        a_cool = _make_account("cn-p-cool", realm="cn")
        a_cool.credits = {"packages": [{"name": "sooner_but_cooling", "remain": 50, "expire_ts": int(now + 3600)}]}
        a_cool.cooldown_until = now + 600

        self.pool.accounts = [a_none, a_late, a_soon, a_cool]

        # Default prefer_expiring=False keeps normal round-robin starting at a_none
        p_default = self.pool.pick(realm="cn")
        self.assertEqual(p_default.uid, "cn-p-none")

        # prefer_expiring=True picks soonest ready expiring account (a_soon), skipping cooling a_cool
        p_exp1 = self.pool.pick(realm="cn", prefer_expiring=True)
        self.assertEqual(p_exp1.uid, "cn-p-soon")

        # Excluding a_soon picks next soonest (a_late)
        p_exp2 = self.pool.pick(realm="cn", exclude={"cn-p-soon"}, prefer_expiring=True)
        self.assertEqual(p_exp2.uid, "cn-p-late")

        # Excluding both expiring accounts falls back cleanly to a_none
        p_exp3 = self.pool.pick(realm="cn", exclude={"cn-p-soon", "cn-p-late"}, prefer_expiring=True)
        self.assertEqual(p_exp3.uid, "cn-p-none")


if __name__ == "__main__":
    unittest.main()
