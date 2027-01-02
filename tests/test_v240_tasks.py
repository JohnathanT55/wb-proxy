import io
import json
import os
import sys
import unittest
import urllib.error
import urllib.parse
import uuid
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
APP_DIR = os.path.join(REPO_ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import wb_accounts  # noqa: E402
import wb_tasks     # noqa: E402


class _FakeHTTPResp:
    def __init__(self, payload, status=200):
        self.status = status
        if isinstance(payload, (dict, list)):
            self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        elif isinstance(payload, bytes):
            self._raw = payload
        else:
            self._raw = str(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self._raw


def _http_error(url, code, payload):
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8") if isinstance(payload, dict) else str(payload).encode("utf-8")
    return urllib.error.HTTPError(url, code, f"HTTP {code}", {}, io.BytesIO(raw))


def _make_cn_account(uid="u-cn-test-01", enterprise_id="", api_key=False, realm="cn"):
    data = {
        "uid": uid,
        "accessToken": "sk-api-key-test-token" if api_key else "tok-cn-secret-value-12345",
        "refreshToken": "rt-cn-secret-value-67890",
        "realm": realm,
        "nickname": "tester",
    }
    if enterprise_id:
        data["enterpriseId"] = enterprise_id
    acc = wb_accounts.Account(data)
    if api_key:
        acc.is_api_key = True
    if enterprise_id:
        acc.enterprise_id = enterprise_id
    return acc


class _MockTransport:
    """Records all urllib requests, validates timeout <= 15s, and replays responses."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __call__(self, req, timeout=None, proxy=None):
        if timeout is not None and timeout > 15:
            raise AssertionError(f"timeout {timeout}s exceeds 15s guardrail for {req.full_url}")
        raw_body = req.data.decode("utf-8") if isinstance(req.data, (bytes, bytearray)) else None
        json_body = json.loads(raw_body) if raw_body else None
        headers = {k.lower(): v for k, v in req.header_items()}
        rec = {
            "method": req.get_method(),
            "url": req.full_url,
            "path": urllib.parse.urlparse(req.full_url).path,
            "query": urllib.parse.parse_qs(urllib.parse.urlparse(req.full_url).query),
            "headers": headers,
            "json": json_body,
            "timeout": timeout,
        }
        self.calls.append(rec)
        return self.handler(rec)


class TestActivityCampaignDiscovery(unittest.TestCase):
    def test_discover_merges_defaults_env_banner_and_dedups(self):
        def handle(rec):
            self.assertEqual(rec["path"], "/v2/activity/workbuddy/banner")
            self.assertEqual(rec["headers"].get("x-client-platform"), "miniprogram")
            return _FakeHTTPResp({
                "code": 0,
                "data": {
                    "activity_id": "campaign_banner_1",
                    "action": {
                        "url": "https://www.workbuddy.cn/activity?activity_code=campaign_202612&foo=1",
                        "fallback_url": "https://www.workbuddy.cn/h5?activity_code=campaign_banner_2",
                    },
                },
            })

        transport = _MockTransport(handle)
        acc = _make_cn_account()
        env = {"WORKBUDDY_CAMPAIGN_CODES": "campaign_env_1, campaign_annual_2026 invalid!code campaign_env_2"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(wb_accounts, "urlopen", side_effect=transport):
            codes = wb_tasks.discover_activity_campaigns(acc)

        self.assertEqual(
            codes,
            [
                "campaign_annual_2026",
                "campaign_202612",
                "campaign_env_1",
                "campaign_env_2",
                "campaign_banner_1",
                "campaign_banner_2",
            ],
        )

    def test_discover_tolerates_banner_offline_and_404(self):
        for outcome in (
            lambda _rec: _FakeHTTPResp({"code": 12302, "msg": "activity is offline"}),
            lambda rec: (_ for _ in ()).throw(_http_error(rec["url"], 404, {"msg": "not found"})),
        ):
            transport = _MockTransport(outcome)
            acc = _make_cn_account()
            with mock.patch.dict(os.environ, {"WORKBUDDY_CAMPAIGN_CODES": ""}), \
                    mock.patch.object(wb_accounts, "urlopen", side_effect=transport):
                codes = wb_tasks.discover_activity_campaigns(acc)
            self.assertEqual(codes, ["campaign_annual_2026", "campaign_202612"])


class TestAnnualReportCampaign(unittest.TestCase):
    def setUp(self):
        self._gap_patch = mock.patch.object(wb_tasks, "ANNUAL_REPORT_RETRY_GAP", 0)
        self._gap_patch.start()

    def tearDown(self):
        self._gap_patch.stop()

    def test_normal_flow_reports_and_draws_once_with_required_headers(self):
        seq = iter([
            _FakeHTTPResp({"code": 0, "data": {"tasks": [], "progress": []}}),
            _FakeHTTPResp({"code": 0, "data": {"agreed": True}}),
            _FakeHTTPResp({"code": 0, "data": {"tasks": [{"task_code": "annual_report", "completed": True}]}}),
            _FakeHTTPResp({"code": 0, "data": {"chances": {"balance": 1}}}),
            _FakeHTTPResp({"code": 0, "data": {"prize_name": "88 积分", "credit_amount": 88, "balance_after": 0}}),
        ])
        transport = _MockTransport(lambda _rec: next(seq))
        acc = _make_cn_account()

        with mock.patch.object(wb_accounts, "urlopen", side_effect=transport):
            res = wb_tasks.run_annual_report_campaign(acc)

        self.assertTrue(res["ok"])
        self.assertTrue(res["reported"])
        self.assertTrue(res["completed"])
        self.assertEqual(res["prize"], "88 积分")
        self.assertEqual(res["credit"], 88)
        self.assertEqual(res["drawn"], 1)
        self.assertEqual(res["claimed"], 2)

        self.assertEqual(
            [(c["method"], c["path"]) for c in transport.calls],
            [
                ("GET", "/portal/activity/tasks"),
                ("GET", "/portal/activity/agreement/status"),
                ("POST", "/portal/activity/tasks/report"),
                ("GET", "/portal/activity/lottery/profile"),
                ("POST", "/portal/activity/lottery/wheel/draw"),
            ],
        )
        for c in transport.calls:
            self.assertEqual(c["headers"].get("x-domain"), "www.workbuddy.cn")
            self.assertEqual(c["headers"].get("x-product"), "WorkBuddy")
            self.assertEqual(c["headers"].get("x-client-platform"), "mobile")
            if c["method"] == "GET":
                self.assertEqual(c["query"].get("activity_code"), ["campaign_annual_2026"])

        report_body = transport.calls[2]["json"]
        self.assertEqual(report_body["event_code"], "annual_report_completed")
        self.assertEqual(report_body["activity_code"], "campaign_annual_2026")
        self.assertEqual(report_body["data"], {})
        uuid.UUID(report_body["event_id"])

        draw_body = transport.calls[4]["json"]
        self.assertEqual(draw_body["activity_code"], "campaign_annual_2026")
        uuid.UUID(draw_body["client_token"])

    def test_completed_task_skips_report_and_draws_nothing_when_empty(self):
        seq = iter([
            _FakeHTTPResp({
                "code": 0,
                "data": {
                    "tasks": [],
                    "progress": [{
                        "task_code": "annual_report",
                        "progress": 1,
                        "completed_at": "2026-12-29T12:43:53+08:00",
                        "claimed_at": "2026-12-29T12:43:53+08:00",
                    }],
                },
            }),
            _FakeHTTPResp({"code": 0, "data": {"chances": {"balance": 0}}}),
        ])
        transport = _MockTransport(lambda _rec: next(seq))
        acc = _make_cn_account()

        with mock.patch.object(wb_accounts, "urlopen", side_effect=transport):
            res = wb_tasks.run_annual_report_campaign(acc)

        self.assertTrue(res["ok"])
        self.assertFalse(res["reported"])
        self.assertTrue(res["completed"])
        self.assertEqual(res["claimed"], 0)
        self.assertIsNone(res["prize"])
        self.assertEqual([c["path"] for c in transport.calls], [
            "/portal/activity/tasks",
            "/portal/activity/lottery/profile",
        ])

    def test_not_agreed_and_12330_auto_agrees_and_draw_12337_reuses_token(self):
        seq = iter([
            _FakeHTTPResp({"code": 0, "data": {"tasks": [], "progress": []}}),
            _FakeHTTPResp({"code": 0, "data": {"agreed": False}}),
            _FakeHTTPResp({"code": 0, "data": {"ok": True}}),
            _FakeHTTPResp({"code": 12330, "msg": "not agreed"}),
            _FakeHTTPResp({"code": 0, "data": {"ok": True}}),
            _FakeHTTPResp({"code": 0, "data": {"tasks": [{"task_code": "annual_report", "completed": True}]}}),
            _FakeHTTPResp({"code": 0, "data": {"chances": {"balance": 1}}}),
            _FakeHTTPResp({"code": 12337, "msg": "busy"}),
            _FakeHTTPResp({"code": 0, "data": {"prize_name": "66 积分", "credit_amount": 66, "balance_after": 0}}),
        ])
        transport = _MockTransport(lambda _rec: next(seq))
        acc = _make_cn_account()

        with mock.patch.object(wb_accounts, "urlopen", side_effect=transport):
            res = wb_tasks.run_annual_report_campaign(acc)

        self.assertTrue(res["ok"])
        self.assertEqual(res["prize"], "66 积分")
        draw_calls = [c for c in transport.calls if c["path"] == "/portal/activity/lottery/wheel/draw"]
        self.assertEqual(len(draw_calls), 2)
        self.assertEqual(draw_calls[0]["json"]["client_token"], draw_calls[1]["json"]["client_token"])


class TestCampaignPoolsDedupAndActivityCenter(unittest.TestCase):
    def setUp(self):
        self._gap_patch = mock.patch.object(wb_tasks, "ANNUAL_REPORT_RETRY_GAP", 0)
        self._gap_patch.start()

    def tearDown(self):
        self._gap_patch.stop()

    def test_pool_codes_year_then_month_and_invalid_pool_400_degrades_cleanly(self):
        def handle(rec):
            code = (rec["query"].get("activity_code") or [""])[0]
            if rec["path"] == "/portal/activity/lottery/profile":
                if code == "campaign_202612_year":
                    return _FakeHTTPResp({"code": 0, "data": {"chances": {"balance": 0}}})
                if code == "campaign_202612_month":
                    return _FakeHTTPResp({"code": 0, "data": {"chances": {"balance": 1}}})
                if code == "campaign_bad":
                    raise _http_error(rec["url"], 400, {"code": 1, "message": "unknown activity_code"})
            if rec["path"] == "/portal/activity/lottery/wheel/draw":
                self.assertEqual(rec["json"]["activity_code"], "campaign_202612_month")
                return _FakeHTTPResp({"code": 0, "data": {"prize_name": "月付奖品", "credit_amount": 66, "balance_after": 0}})
            raise AssertionError(f"unexpected call: {rec['method']} {rec['url']}")

        transport = _MockTransport(handle)
        acc = _make_cn_account()
        drawn_pools = set()

        with mock.patch.object(wb_accounts, "urlopen", side_effect=transport):
            res1 = wb_tasks.run_campaign_lottery(acc, "campaign_202612", drawn_pools=drawn_pools)
            # Re-running with the same drawn_pools deduplicates and performs 0 calls
            res_dup = wb_tasks.run_campaign_lottery(acc, "campaign_202612", drawn_pools=drawn_pools)
            res_bad = wb_tasks.run_campaign_lottery(acc, "campaign_bad")

        self.assertTrue(res1["ok"])
        self.assertEqual(res1["drawn"], 1)
        self.assertEqual(res1["prizes"][0]["prize"], "月付奖品")
        self.assertEqual(res1["pools_checked"], ["campaign_202612_year", "campaign_202612_month"])
        self.assertEqual(res_dup["pools_checked"], [])
        self.assertEqual(res_dup["drawn"], 0)
        self.assertTrue(res_bad["ok"])
        self.assertEqual(res_bad["drawn"], 0)

        profile_codes = [
            c["query"]["activity_code"][0]
            for c in transport.calls
            if c["path"] == "/portal/activity/lottery/profile"
        ]
        self.assertNotIn("campaign_202612", profile_codes)
        self.assertEqual(profile_codes, ["campaign_202612_year", "campaign_202612_month", "campaign_bad"])

    def test_activity_campaigns_claims_safe_skips_paid_and_dedups_annual_report(self):
        tasks_202612 = [
            {"task_code": "done_task", "title": "完成对话", "target_count": 1, "need_view": False, "enabled": 1, "reward_credit": 100},
            {"task_code": "view_task", "title": "看看任务", "target_count": 1, "need_view": True, "enabled": 1, "reward_credit": 0},
            {"task_code": "paid_auto", "title": "开通标准版·月付", "target_count": 1, "need_view": False, "enabled": 1, "claim_mode": "auto", "reward_credit": 100},
            {"task_code": "paid_title", "title": "升级旗舰版·年付", "target_count": 1, "need_view": True, "enabled": 1, "reward_credit": 200},
            {"task_code": "disabled_task", "title": "停用任务", "target_count": 1, "need_view": False, "enabled": 0, "reward_credit": 50},
        ]
        prog_202612 = [
            {"task_code": "done_task", "progress": 1, "completed_at": "2026-12-29T10:00:00", "claimed_at": None, "viewed_at": None},
            {"task_code": "view_task", "progress": 0, "completed_at": None, "claimed_at": None, "viewed_at": None},
            {"task_code": "paid_auto", "progress": 1, "completed_at": "2026-12-29T10:00:00", "claimed_at": None},
            {"task_code": "paid_title", "progress": 1, "completed_at": "2026-12-29T10:00:00", "claimed_at": None},
            {"task_code": "disabled_task", "progress": 1, "completed_at": "2026-12-29T10:00:00", "claimed_at": None},
        ]

        def handle(rec):
            path = rec["path"]
            code = (rec["query"].get("activity_code") or [""])[0]
            if path == "/v2/activity/workbuddy/banner":
                return _FakeHTTPResp({
                    "code": 0,
                    "data": {"activity_id": "campaign_annual_2026"},
                })
            if path == "/portal/activity/config":
                return _FakeHTTPResp({"code": 0, "data": {"config": {"in_period": True}}})
            if path == "/portal/activity/tasks":
                if code == "campaign_annual_2026":
                    return _FakeHTTPResp({"code": 0, "data": {"tasks": [], "progress": []}})
                if code == "campaign_202612":
                    return _FakeHTTPResp({"code": 0, "data": {"tasks": tasks_202612, "progress": prog_202612}})
            if path == "/portal/activity/agreement/status":
                return _FakeHTTPResp({"code": 0, "data": {"agreed": True}})
            if path == "/portal/activity/tasks/report":
                return _FakeHTTPResp({"code": 0, "data": {"tasks": [{"task_code": "annual_report", "completed": True}]}})
            if path == "/portal/activity/tasks/done_task/claim":
                return _FakeHTTPResp({"code": 0})
            if path == "/portal/activity/tasks/view_task/viewed":
                return _FakeHTTPResp({"code": 0})
            if path == "/portal/activity/lottery/profile":
                if code == "campaign_annual_2026":
                    return _FakeHTTPResp({"code": 0, "data": {"chances": {"balance": 1}}})
                if code == "campaign_202612_year":
                    return _FakeHTTPResp({"code": 0, "data": {"chances": {"balance": 0}}})
                if code == "campaign_202612_month":
                    return _FakeHTTPResp({"code": 0, "data": {"chances": {"balance": 1}}})
            if path == "/portal/activity/lottery/wheel/draw":
                pool = rec["json"]["activity_code"]
                return _FakeHTTPResp({"code": 0, "data": {"prize_name": f"奖品-{pool}", "credit_amount": 50, "balance_after": 0}})
            raise AssertionError(f"unexpected call: {rec['method']} {rec['url']}")

        transport = _MockTransport(handle)
        acc = _make_cn_account()

        with mock.patch.dict(os.environ, {"WORKBUDDY_CAMPAIGN_CODES": ""}), \
                mock.patch.object(wb_accounts, "urlopen", side_effect=transport), \
                mock.patch.object(acc, "fetch_credits", return_value=True):
            res = wb_tasks.run_activity_campaigns(acc)

        # Shared contract keys
        self.assertEqual(set(res.keys()), {"ok", "campaigns", "claimed", "msg"})
        self.assertTrue(res["ok"])
        self.assertIsInstance(res["campaigns"], list)
        # annual_report report (+1) + annual_report draw (+1) + done_task claim (+1) + month draw (+1) = 4
        self.assertEqual(res["claimed"], 4)

        # Verify paid & disabled tasks were never claimed/viewed
        all_paths = [c["path"] for c in transport.calls]
        self.assertIn("/portal/activity/tasks/done_task/claim", all_paths)
        self.assertIn("/portal/activity/tasks/view_task/viewed", all_paths)
        self.assertFalse(any("paid_auto" in p or "paid_title" in p or "disabled_task" in p for p in all_paths))

        # Verify annual_report lottery was queried & drawn EXACTLY ONCE (dedup!)
        ar_profiles = [
            c for c in transport.calls
            if c["path"] == "/portal/activity/lottery/profile"
            and c["query"].get("activity_code") == ["campaign_annual_2026"]
        ]
        ar_draws = [
            c for c in transport.calls
            if c["path"] == "/portal/activity/lottery/wheel/draw"
            and c["json"].get("activity_code") == "campaign_annual_2026"
        ]
        self.assertEqual(len(ar_profiles), 1)
        self.assertEqual(len(ar_draws), 1)

    def test_ended_404_and_inactive_campaigns_gracefully_skipped(self):
        def handle(rec):
            path = rec["path"]
            code = (rec["query"].get("activity_code") or [""])[0]
            if path == "/v2/activity/workbuddy/banner":
                return _FakeHTTPResp({"code": 12302, "msg": "offline"})
            if path == "/portal/activity/config":
                if code == "campaign_annual_2026":
                    raise _http_error(rec["url"], 404, {"msg": "not found"})
                if code == "campaign_202612":
                    return _FakeHTTPResp({"code": 0, "data": {"config": {"in_period": False}}})
                if code == "campaign_ended_code":
                    return _FakeHTTPResp({"code": 12331, "msg": "activity ended"})
            raise AssertionError(f"should not call downstream endpoint: {rec['method']} {rec['url']}")

        transport = _MockTransport(handle)
        acc = _make_cn_account()
        with mock.patch.dict(os.environ, {"WORKBUDDY_CAMPAIGN_CODES": "campaign_ended_code"}), \
                mock.patch.object(wb_accounts, "urlopen", side_effect=transport):
            res = wb_tasks.run_activity_campaigns(acc)

        self.assertTrue(res["ok"])
        self.assertEqual(res["claimed"], 0)
        statuses = {c["code"]: c["status"] for c in res["campaigns"]}
        self.assertEqual(statuses["campaign_annual_2026"], "ended")
        self.assertEqual(statuses["campaign_202612"], "skipped")
        self.assertEqual(statuses["campaign_ended_code"], "ended")


class TestAccountGuardrailsAndPrivacy(unittest.TestCase):
    def test_non_cn_personal_accounts_immediately_skipped_without_http(self):
        expected = {
            "ok": True,
            "campaigns": [],
            "claimed": 0,
            "msg": "仅国内版个人账号适用，已跳过",
        }
        intl_acc = _make_cn_account(uid="u-intl-1", realm="intl")
        ent_acc = _make_cn_account(uid="u-ent-1", enterprise_id="ent-999")
        key_acc = _make_cn_account(uid="u-key-1", api_key=True)

        with mock.patch.object(wb_accounts, "urlopen", side_effect=AssertionError("MUST NOT call HTTP")):
            for acc in (intl_acc, ent_acc, key_acc):
                self.assertEqual(wb_tasks.run_activity_campaigns(acc), expected)
                self.assertEqual(wb_tasks.discover_activity_campaigns(acc), [])
                self.assertTrue(wb_tasks.run_annual_report_campaign(acc)["skipped"])
                self.assertTrue(wb_tasks.run_campaign_lottery(acc, "campaign_202612")["skipped"])

    def test_logs_and_messages_never_leak_tokens_or_emails(self):
        leaked_err = (
            "auth fail for user.demo@example.com with "
            "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1MSJ9.sig12345"
        )
        captured_logs = []
        wb_tasks.set_logger(captured_logs.append)
        try:
            acc = _make_cn_account()
            with mock.patch.object(wb_accounts, "urlopen", side_effect=RuntimeError(leaked_err)):
                res = wb_tasks.run_activity_campaigns(acc)
        finally:
            wb_tasks.set_logger(None)

        joined = "\n".join(captured_logs + [res["msg"]] + [c.get("msg", "") for c in res["campaigns"]])
        self.assertNotIn("user.demo@example.com", joined)
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", joined)
        self.assertNotIn(acc.access_token, joined)
        self.assertNotIn(acc.refresh_token, joined)


class TestBuddyVisibleNonFalseNegative(unittest.TestCase):
    def test_has_buddy_from_status_matrix(self):
        # #76 core regression: buddy_visible=False with has_buddy=True MUST be True
        self.assertTrue(wb_tasks.has_buddy_from_status({"has_buddy": True, "buddy_visible": False}))
        # Genuine no_buddy
        self.assertFalse(wb_tasks.has_buddy_from_status({"has_buddy": False, "buddy_visible": False}))
        self.assertFalse(wb_tasks.has_buddy_from_status({"has_buddy": False}))
        # Missing has_buddy with buddy_visible=False must NOT falsely treat as no Buddy
        self.assertTrue(wb_tasks.has_buddy_from_status({"buddy_visible": False}))
        self.assertTrue(wb_tasks.has_buddy_from_status({"buddy_visible": True}))
        # Alternate positive fields
        self.assertTrue(wb_tasks.has_buddy_from_status({"has_buddy": False, "buddy_visible": True}))
        self.assertTrue(wb_tasks.has_buddy_from_status({"has_buddy": False, "buddy_id": "buddy-42"}))
        self.assertTrue(wb_tasks.has_buddy_from_status({"has_buddy": False, "buddy": {"id": 1}}))
        self.assertTrue(wb_tasks.has_buddy_from_status({"has_buddy": False, "buddies": [{"id": 1}]}))

    def test_do_cat_travel_not_skipped_when_buddy_hidden_on_pc(self):
        def handle(rec):
            if rec["path"] == "/v2/activity/growth/buddy/visible":
                return _FakeHTTPResp({"code": 0, "data": {"has_buddy": True, "buddy_visible": False}})
            if rec["path"] == "/activity/growth/buddy/travel/status":
                return _FakeHTTPResp({"code": 0, "data": {"state": "arrived", "has_buddy": True, "buddy_visible": False}})
            if rec["path"] == "/activity/growth/buddy/travel/claim":
                return _FakeHTTPResp({"code": 0, "data": {"reward_credit": 40}})
            raise AssertionError(f"unexpected call: {rec['url']}")

        transport = _MockTransport(handle)
        acc = _make_cn_account()
        with mock.patch.object(wb_accounts, "urlopen", side_effect=transport), \
                mock.patch.object(acc, "fetch_credits", return_value=True):
            res = wb_tasks.do_cat_travel(acc, check_visible=True)

        self.assertTrue(res["ok"])
        self.assertEqual(res["action"], "claim")
        self.assertEqual(res["credit"], 40)

    def test_do_cat_travel_skips_cleanly_when_has_buddy_false(self):
        def handle(rec):
            if rec["path"] == "/v2/activity/growth/buddy/visible":
                return _FakeHTTPResp({"code": 0, "data": {"has_buddy": False, "buddy_visible": False}})
            raise AssertionError(f"should not query travel status when no buddy: {rec['url']}")

        transport = _MockTransport(handle)
        acc = _make_cn_account()
        with mock.patch.object(wb_accounts, "urlopen", side_effect=transport):
            res = wb_tasks.do_cat_travel(acc, check_visible=True)

        self.assertTrue(res["ok"])
        self.assertEqual(res["action"], "no_buddy")


class TestGrowthRunnerIsolation(unittest.TestCase):
    def test_campaign_exception_never_disrupts_growth_or_streak_runners(self):
        acc = _make_cn_account()
        acc.credits = {"remain": 500}

        with mock.patch.object(wb_tasks, "fetch_growth_tasks", return_value=[{"task_code": "first_buddy", "task_type": "auto", "status": "claimed"}]), \
                mock.patch.object(wb_tasks, "run_miniprogram_tasks", return_value={"ok": True, "logs": [], "earned_credit": 0}), \
                mock.patch.object(wb_tasks, "run_campaign_tasks", return_value={"ok": True, "logs": [], "earned_credit": 0, "available": 0}), \
                mock.patch.object(wb_tasks, "run_activity_campaigns", side_effect=RuntimeError("boom")), \
                mock.patch.object(acc, "fetch_credits", return_value=True):
            gres = wb_tasks.run_growth_tasks(acc, gap=0, claim=True)

        self.assertTrue(gres["ok"])
        self.assertTrue(any("活动中心任务执行异常" in line for line in gres["logs"]))

        # Streak runner also survives activity campaign errors cleanly
        with mock.patch.object(wb_accounts, "urlopen", return_value=_FakeHTTPResp({"code": 0, "data": {}})), \
                mock.patch.object(wb_tasks, "run_activity_campaigns", side_effect=RuntimeError("boom")):
            sres = wb_tasks.run_streak_bonus(acc)
        self.assertTrue(sres["ok"])


if __name__ == "__main__":
    unittest.main()
