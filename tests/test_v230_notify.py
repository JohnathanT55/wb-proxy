import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "app"))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import wb_accounts   # noqa: E402
import wb_notify     # noqa: E402
import wb_scheduler  # noqa: E402
import wb_settings   # noqa: E402
import wb_time       # noqa: E402
import wb_watchdog   # noqa: E402


class _FakeSMTP:
    def __init__(self, log_list, fail_on_send=False):
        self.log = log_list
        self.fail_on_send = fail_on_send

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def starttls(self):
        self.log.append(("starttls",))

    def login(self, user, pw):
        self.log.append(("login", user, pw))

    def send_message(self, msg):
        if self.fail_on_send:
            raise RuntimeError("smtp send failed")
        self.log.append(("send", msg["Subject"], msg["From"], msg["To"], msg.get_content()))


def _make_account(uid, realm="cn", **extra):
    data = {
        "uid": uid,
        "nickname": extra.pop("nickname", f"nick-{uid[:6]}"),
        "accessToken": extra.pop("accessToken", f"tok-secret-{uid}"),
        "refreshToken": extra.pop("refreshToken", f"rt-secret-{uid}"),
        "realm": realm,
        "enabled": extra.pop("enabled", True),
    }
    data.update(extra)
    return wb_accounts.Account(data)


class TestWbNotifyConfigAndSecrets(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_config_schema(self):
        cfg = wb_notify.default_config()
        self.assertFalse(cfg["realtime_risk_alerts"])
        self.assertEqual(cfg["daily_digest"], {"enabled": False, "hour": 9, "minute": 30})
        self.assertEqual(cfg["smtp"]["port"], 587)
        self.assertTrue(cfg["smtp"]["starttls"])
        self.assertEqual(cfg["astrbot"], {"enabled": False, "webhook_url": "", "token": "", "target_id": ""})
        self.assertEqual(cfg["telegram"], {"enabled": False, "bot_token": "", "chat_id": ""})
        self.assertEqual(cfg["bark"], {"enabled": False, "url": ""})
        self.assertEqual(cfg["webhook"], {"enabled": False, "url": "", "token": ""})

    def test_secret_masking_preservation_clearing_and_url_validation(self):
        # Write an unrelated key to settings.json to verify it is preserved.
        wb_settings.save(self.tmp.name, {"custom_unrelated_key": "keep-me"})

        saved = wb_notify.save_config(self.tmp.name, {
            "realtime_risk_alerts": True,
            "daily_digest": {"enabled": True, "hour": 25, "minute": -5},
            "smtp": {
                "enabled": True,
                "host": "smtp.example.com",
                "port": 465,
                "use_ssl": True,
                "username": "ops",
                "password": "smtp-pw-secret",
                "to_addr": "ops@example.com",
            },
            "astrbot": {
                "enabled": True,
                "webhook_url": "http://127.0.0.1:6185/hook",
                "token": "astr-tok-secret",
                "target_id": "group-1",
            },
            "telegram": {
                "enabled": True,
                "bot_token": "123456:TG-SECRET-TOKEN",
                "chat_id": "-100999",
            },
            "bark": {
                "enabled": True,
                "url": "https://api.day.app/my-bark-key/",
            },
            "webhook": {
                "enabled": True,
                "url": "https://hooks.example.com/notify",
                "token": "wh-tok-secret",
            },
        })

        # Clamped bounds
        self.assertEqual(saved["daily_digest"]["hour"], 23)
        self.assertEqual(saved["daily_digest"]["minute"], 0)

        # Unrelated key preserved in settings.json
        raw_settings = wb_settings.load(self.tmp.name)
        self.assertEqual(raw_settings.get("custom_unrelated_key"), "keep-me")
        self.assertIn("notify_config", raw_settings)

        # Public view masks all secrets and exposes has_* flags
        pub = wb_notify.public_config(saved)
        self.assertEqual(pub["smtp"]["password"], "***")
        self.assertTrue(pub["smtp"]["has_password"])
        self.assertEqual(pub["astrbot"]["token"], "***")
        self.assertTrue(pub["astrbot"]["has_token"])
        self.assertEqual(pub["telegram"]["bot_token"], "***")
        self.assertTrue(pub["telegram"]["has_bot_token"])
        self.assertEqual(pub["webhook"]["token"], "***")
        self.assertTrue(pub["webhook"]["has_token"])
        dumped_pub = json.dumps(pub)
        for secret in ("smtp-pw-secret", "astr-tok-secret", "123456:TG-SECRET-TOKEN", "wh-tok-secret"):
            self.assertNotIn(secret, dumped_pub)

        # Updating with "" or "***" preserves existing secrets
        updated = wb_notify.save_config(self.tmp.name, {
            "daily_digest": {"hour": 8, "minute": 15},
            "smtp": {"password": "***"},
            "astrbot": {"token": ""},
            "telegram": {"bot_token": "***"},
            "webhook": {"token": ""},
        })
        self.assertEqual(updated["daily_digest"], {"enabled": True, "hour": 8, "minute": 15})
        self.assertEqual(updated["smtp"]["password"], "smtp-pw-secret")
        self.assertEqual(updated["astrbot"]["token"], "astr-tok-secret")
        self.assertEqual(updated["telegram"]["bot_token"], "123456:TG-SECRET-TOKEN")
        self.assertEqual(updated["webhook"]["token"], "wh-tok-secret")

        # Explicit clear_* flags clear secrets
        cleared = wb_notify.save_config(self.tmp.name, {
            "smtp": {"clear_password": True},
            "astrbot": {"clear_token": True},
            "telegram": {"clear_bot_token": True},
            "webhook": {"clear_token": True},
        })
        self.assertEqual(cleared["smtp"]["password"], "")
        self.assertEqual(cleared["astrbot"]["token"], "")
        self.assertEqual(cleared["telegram"]["bot_token"], "")
        self.assertEqual(cleared["webhook"]["token"], "")

        pub_cleared = wb_notify.public_config(wb_notify.load_config(self.tmp.name))
        self.assertFalse(pub_cleared["smtp"]["has_password"])
        self.assertFalse(pub_cleared["astrbot"]["has_token"])
        self.assertFalse(pub_cleared["telegram"]["has_bot_token"])
        self.assertFalse(pub_cleared["webhook"]["has_token"])

        # Non-http/https schemes are rejected by normalize_config
        bad_urls = wb_notify.normalize_config({
            "astrbot": {"enabled": True, "webhook_url": "file:///etc/passwd"},
            "bark": {"enabled": True, "url": "javascript:alert(1)"},
            "webhook": {"enabled": True, "url": "ftp://example.com/hook"},
        })
        self.assertEqual(bad_urls["astrbot"]["webhook_url"], "")
        self.assertEqual(bad_urls["bark"]["url"], "")
        self.assertEqual(bad_urls["webhook"]["url"], "")


class TestWbNotifySendAlert(unittest.TestCase):
    def test_all_five_channels_success(self):
        smtp_log = []
        http_calls = []

        def fake_post(url, body, headers, timeout):
            http_calls.append((url, body, headers, timeout))
            return b'{"ok":true}'

        cfg = {
            "smtp": {
                "enabled": True,
                "host": "smtp.example.com",
                "port": 587,
                "use_ssl": False,
                "starttls": True,
                "username": "u@example.com",
                "password": "pw",
                "from_addr": "from@example.com",
                "to_addr": "to@example.com",
            },
            "astrbot": {
                "enabled": True,
                "webhook_url": "http://127.0.0.1:6185/notify",
                "token": "astr-tok",
                "target_id": "qq-12345",
            },
            "telegram": {
                "enabled": True,
                "bot_token": "999:BOTKEY",
                "chat_id": "chat-42",
            },
            "bark": {
                "enabled": True,
                "url": "https://api.day.app/barkKey",
            },
            "webhook": {
                "enabled": True,
                "url": "https://example.com/webhook",
                "token": "wh-bearer",
            },
        }

        res = wb_notify.send_alert(
            "风控告警",
            "critical",
            "检测到 2 个账号异常",
            cfg,
            smtp_factory=lambda c: _FakeSMTP(smtp_log),
            http_poster=fake_post,
        )

        self.assertEqual(set(res.keys()), {"smtp", "astrbot", "telegram", "bark", "webhook"})
        for ch, outcome in res.items():
            self.assertTrue(outcome["ok"], f"{ch} failed: {outcome}")

        # Verify SMTP calls
        self.assertEqual(smtp_log[0], ("starttls",))
        self.assertEqual(smtp_log[1], ("login", "u@example.com", "pw"))
        self.assertEqual(smtp_log[2][0], "send")
        self.assertIn("[CRITICAL]", smtp_log[2][1])
        self.assertIn("风控告警", smtp_log[2][1])

        # Verify HTTP calls by URL
        by_url = {url: (body, headers) for url, body, headers, _ in http_calls}

        # AstrBot
        astr_body, astr_hdr = by_url["http://127.0.0.1:6185/notify"]
        self.assertEqual(astr_hdr.get("Authorization"), "Bearer astr-tok")
        self.assertEqual(astr_body["target_id"], "qq-12345")
        self.assertEqual(astr_body["severity"], "critical")

        # Telegram
        tg_body, _ = by_url["https://api.telegram.org/bot999:BOTKEY/sendMessage"]
        self.assertEqual(tg_body["chat_id"], "chat-42")
        self.assertIn("风控告警", tg_body["text"])
        self.assertIn("检测到 2 个账号异常", tg_body["text"])

        # Bark
        bark_body, _ = by_url["https://api.day.app/barkKey"]
        self.assertEqual(bark_body["title"], "风控告警")
        self.assertEqual(bark_body["body"], "检测到 2 个账号异常")
        self.assertEqual(bark_body["group"], "wb-proxy")

        # Generic Webhook
        wh_body, wh_hdr = by_url["https://example.com/webhook"]
        self.assertEqual(wh_hdr.get("Authorization"), "Bearer wh-bearer")
        self.assertEqual(wh_body["source"], "wb-proxy")
        self.assertEqual(wh_body["severity"], "critical")
        self.assertEqual(wh_body["title"], "风控告警")
        self.assertEqual(wh_body["message"], "检测到 2 个账号异常")

    def test_channel_error_isolation_token_redaction_and_bad_scheme(self):
        http_calls = []

        def flaky_post(url, body, headers, timeout):
            http_calls.append(url)
            if "api.telegram.org" in url:
                raise RuntimeError("HTTP 502 at https://api.telegram.org/botSECRET_TG_TOK/sendMessage")
            return b"ok"

        cfg = {
            "smtp": {"enabled": True, "host": "smtp.local", "to_addr": "a@b.c"},
            "telegram": {"enabled": True, "bot_token": "SECRET_TG_TOK", "chat_id": "1"},
            "bark": {"enabled": True, "url": "file:///etc/passwd"},
            "webhook": {"enabled": True, "url": "https://ok.example.com/hook"},
        }

        res = wb_notify.send_alert(
            "Test", "warning", "Body", cfg,
            smtp_factory=lambda c: _FakeSMTP([], fail_on_send=True),
            http_poster=flaky_post,
        )

        self.assertFalse(res["smtp"]["ok"])
        self.assertIn("smtp send failed", res["smtp"]["error"])
        self.assertFalse(res["telegram"]["ok"])
        self.assertNotIn("SECRET_TG_TOK", res["telegram"]["error"])
        self.assertFalse(res["bark"]["ok"])
        self.assertIn("http/https", res["bark"]["error"])
        self.assertTrue(res["webhook"]["ok"])
        # file:// URL must never reach http_poster
        self.assertFalse(any(u.startswith("file://") for u in http_calls))


class TestWbNotifyDailyDigestAndScheduler(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.usage_dir = os.path.join(self.tmp.name, "usage")
        os.makedirs(self.usage_dir, exist_ok=True)
        self._old_tz = wb_time.enabled()
        wb_time.set_enabled(False)

    def tearDown(self):
        wb_time.set_enabled(self._old_tz)
        self.tmp.cleanup()

    def _build_sample_pool(self, now_ts):
        pool = wb_accounts.AccountPool(self.tmp.name, lambda *a, **k: None)

        a1 = _make_account(
            "uid-cn-ready-1",
            realm="cn",
            nickname="alice@private-email.com",
            accessToken="eyJ-super-secret-access-token-1",
            refreshToken="rt-super-secret-refresh-1",
        )
        a1.credits = {
            "remain": 150.5,
            "frozen": 25.0,
            "packages": [
                {"name": "Soon1", "remain": 30.0, "is_expired": False, "days_left": 1},
                {"name": "Soon2", "remain": 20.5, "is_expired": False, "days_left": 3},
                {"name": "Later", "remain": 100.0, "is_expired": False, "days_left": 15},
                {"name": "Old", "remain": 10.0, "is_expired": True, "days_left": 0},
            ],
        }

        a2 = _make_account(
            "uid-cn-banned-2",
            realm="cn",
            accessToken="eyJ-super-secret-access-token-2",
            refreshToken="rt-super-secret-refresh-2",
        )
        a2.account_banned = True
        a2.credits = {"remain": 40.0, "frozen": 5.0}

        a3 = _make_account(
            "uid-intl-relogin-3",
            realm="intl",
            accessToken="eyJ-super-secret-access-token-3",
            refreshToken="rt-super-secret-refresh-3",
        )
        a3.token_expired = True
        a3.credits = {
            "remain": 80.0,
            "frozen": 0.0,
            "need_relogin": True,
            "earliest_expiring": {"days_left": 2, "same_day_remain": 12.5, "remain": 12.5},
        }

        pool.accounts = [a1, a2, a3]

        # Write recent 24h + stale usage.jsonl rows
        usage_file = os.path.join(self.usage_dir, "usage.jsonl")
        rows = [
            {"at": now_ts - 100000, "outcome": "completed"},  # older than 24h -> excluded
            {"at": now_ts - 3600, "outcome": "completed"},
            {"at": now_ts - 1800, "outcome": "completed"},
            {"at": now_ts - 900, "outcome": "completed"},
            {"at": now_ts - 300, "outcome": "failed"},
        ]
        with open(usage_file, "w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")
            fh.write("{corrupt-json-line\n")
        return pool

    def test_build_daily_digest_metrics_and_redaction(self):
        now_ts = time.mktime((2026, 6, 15, 10, 0, 0, 0, 0, -1))
        pool = self._build_sample_pool(now_ts)

        digest = wb_notify.build_daily_digest(pool, self.tmp.name, self.usage_dir, now=now_ts)
        s = digest["summary"]

        self.assertEqual(s["date"], "2026-06-15")
        self.assertEqual(s["accounts_total"], 3)
        self.assertEqual(s["accounts_ready"], 1)
        self.assertEqual(s["by_realm"]["cn"]["total"], 2)
        self.assertEqual(s["by_realm"]["cn"]["ready"], 1)
        self.assertEqual(s["by_realm"]["intl"]["total"], 1)
        self.assertEqual(s["by_realm"]["intl"]["ready"], 0)
        self.assertAlmostEqual(s["credits_remain"], 270.5)
        self.assertAlmostEqual(s["credits_frozen"], 30.0)
        # a1: 30.0 + 20.5 = 50.5; a3 fallback: 12.5 -> total 63.0 across 2 accounts
        self.assertAlmostEqual(s["credits_expiring_3d"], 63.0)
        self.assertEqual(s["expiring_3d_accounts"], 2)
        self.assertEqual(s["need_relogin"], 1)
        self.assertEqual(s["banned"], 1)
        self.assertEqual(s["usage_24h"]["requests"], 4)
        self.assertEqual(s["usage_24h"]["success"], 3)
        self.assertEqual(s["usage_24h"]["failed"], 1)
        self.assertAlmostEqual(s["usage_24h"]["success_rate"], 75.0)

        # Zero secret/email/UID leakage
        combined = digest["title"] + "\n" + digest["message"] + "\n" + json.dumps(s, ensure_ascii=False)
        for forbidden in (
            "eyJ-super-secret-access-token",
            "rt-super-secret-refresh",
            "alice@private-email.com",
            "uid-cn-ready-1",
            "uid-cn-banned-2",
            "uid-intl-relogin-3",
        ):
            self.assertNotIn(forbidden, combined)

    def test_send_daily_digest_dedup_force_and_maybe_schedule(self):
        day1_before = time.mktime((2026, 6, 15, 9, 15, 0, 0, 0, -1))
        day1_after = time.mktime((2026, 6, 15, 9, 35, 0, 0, 0, -1))
        day2_after = time.mktime((2026, 6, 16, 9, 30, 0, 0, 0, -1))

        pool = self._build_sample_pool(day1_after)
        sent_calls = []

        def fake_post(url, body, headers, timeout):
            sent_calls.append((url, body))
            return b"ok"

        wb_notify.save_config(self.tmp.name, {
            "daily_digest": {"enabled": True, "hour": 9, "minute": 30},
            "webhook": {"enabled": True, "url": "https://hooks.example.com/digest", "token": "t1"},
        })

        # Before 09:30 -> skipped
        with mock.patch.object(wb_notify, "_post_json", side_effect=lambda u, b, h, t=15, http_poster=None: fake_post(u, b, h, t)):
            self.assertIsNone(wb_notify.maybe_send_daily_digest(pool, self.tmp.name, self.usage_dir, now=day1_before))
            self.assertEqual(len(sent_calls), 0)

            # At 09:35 -> sends once & persists notify_state.json
            r1 = wb_notify.maybe_send_daily_digest(pool, self.tmp.name, self.usage_dir, now=day1_after)
            self.assertIsNotNone(r1)
            self.assertTrue(r1["ok"])
            self.assertTrue(r1["sent"])
            self.assertEqual(r1["date"], "2026-06-15")
            self.assertEqual(len(sent_calls), 1)

            st = wb_notify.get_state(self.tmp.name)
            self.assertEqual(st["last_digest_date"], "2026-06-15")
            self.assertAlmostEqual(st["last_digest_at"], day1_after)

            # Second call same day -> skipped (dedup)
            self.assertIsNone(wb_notify.maybe_send_daily_digest(pool, self.tmp.name, self.usage_dir, now=day1_after + 60))
            r_dup = wb_notify.send_daily_digest(
                pool, self.tmp.name, self.usage_dir, force=False, now=day1_after + 120,
                http_poster=fake_post,
            )
            self.assertTrue(r_dup["ok"])
            self.assertFalse(r_dup["sent"])
            self.assertEqual(len(sent_calls), 1)

            # force=True sends again on same day
            r_force = wb_notify.send_daily_digest(
                pool, self.tmp.name, self.usage_dir, force=True, now=day1_after + 180,
                http_poster=fake_post,
            )
            self.assertTrue(r_force["ok"])
            self.assertTrue(r_force["sent"])
            self.assertEqual(len(sent_calls), 2)

            # Next day at 09:30 -> sends again
            r_day2 = wb_notify.maybe_send_daily_digest(pool, self.tmp.name, self.usage_dir, now=day2_after)
            self.assertIsNotNone(r_day2)
            self.assertTrue(r_day2["sent"])
            self.assertEqual(r_day2["date"], "2026-06-16")
            self.assertEqual(len(sent_calls), 3)

    def test_failed_digest_does_not_mark_sent(self):
        now_ts = time.mktime((2026, 6, 15, 10, 0, 0, 0, 0, -1))
        pool = self._build_sample_pool(now_ts)
        cfg = wb_notify.normalize_config({
            "webhook": {"enabled": True, "url": "https://hooks.example.com/fail"},
        })
        res = wb_notify.send_daily_digest(
            pool, self.tmp.name, self.usage_dir, config=cfg, force=False, now=now_ts,
            http_poster=lambda *a: (_ for _ in ()).throw(RuntimeError("network down")),
        )
        self.assertFalse(res["ok"])
        self.assertFalse(res["sent"])
        self.assertEqual(wb_notify.get_state(self.tmp.name)["last_digest_date"], "")

    def test_watchdog_supports_extra_channels_and_preserves_compat(self):
        http_calls = []
        smtp_log = []
        cfg = wb_watchdog.normalize_config({
            "enabled": True,
            "smtp": {"enabled": True, "host": "smtp.wd.local", "to_addr": "ops@wd.local"},
            "astrbot": {"enabled": True, "webhook_url": "http://127.0.0.1:6185/wd", "token": "a-tok"},
            "telegram": {"enabled": True, "bot_token": "tg-wd-tok", "chat_id": "99"},
            "bark": {"enabled": True, "url": "https://api.day.app/wdKey"},
            "webhook": {"enabled": True, "url": "https://wd.example.com/hook", "token": "w-tok"},
        })
        pub = wb_watchdog.public_config(cfg)
        self.assertEqual(pub["telegram"]["bot_token"], "***")
        self.assertTrue(pub["telegram"]["has_bot_token"])
        self.assertEqual(pub["webhook"]["token"], "***")
        self.assertTrue(pub["webhook"]["has_token"])

        res = wb_watchdog.send_notifications(
            "WD Alert", "warning", "diff detected", cfg,
            smtp_factory=lambda c: _FakeSMTP(smtp_log),
            http_poster=lambda url, body, headers, to: http_calls.append(url),
        )
        self.assertEqual(set(res.keys()), {"smtp", "astrbot", "telegram", "bark", "webhook"})
        self.assertTrue(all(v["ok"] for v in res.values()))
        self.assertEqual(len(http_calls), 4)

    def test_scheduler_calls_maybe_send_daily_digest_safely(self):
        pool = wb_accounts.AccountPool(self.tmp.name, lambda *a, **k: None)
        sched = wb_scheduler.Scheduler(pool)
        now_ts = time.mktime((2026, 6, 15, 10, 0, 0, 0, 0, -1))

        with mock.patch.object(
            wb_notify,
            "maybe_send_daily_digest",
            return_value={"ok": True, "sent": True, "date": "2026-06-15", "summary": {}, "notifications": {}},
        ) as m_digest:
            res = sched._maybe_send_daily_digest(now=now_ts)
            self.assertTrue(res["sent"])
            m_digest.assert_called_once()
            self.assertTrue(any("每日健康简报已发送" in entry for entry in sched.logs))

        # Errors must be swallowed gracefully without raising
        with mock.patch.object(wb_notify, "maybe_send_daily_digest", side_effect=RuntimeError("boom")):
            res_err = sched._maybe_send_daily_digest(now=now_ts)
            self.assertIsNone(res_err)
            self.assertTrue(any("每日健康简报检查异常" in entry for entry in sched.logs))


if __name__ == "__main__":
    unittest.main()
