import io
import json
import os
import sys
import unittest
import urllib.error
from unittest import mock

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "app"))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import wb_identity  # noqa: E402
import wb_accounts  # noqa: E402
import wb_proxy     # noqa: E402


class TestDesktopVersionAndUA(unittest.TestCase):
    def tearDown(self):
        wb_identity.configure_versions({})

    def test_default_versions_are_5_11_3(self):
        self.assertEqual(wb_identity.DESKTOP_VERSION_INTL, "5.11.3")
        self.assertEqual(wb_identity.DESKTOP_VERSION_CN, "5.11.3")

    def test_desktop_ua_default_single_segment(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WB_UA_STYLE", None)
            self.assertEqual(wb_identity.ua_style(), "desktop")
            self.assertEqual(wb_identity.desktop_ua("cn"), "WorkBuddy/5.11.3")
            self.assertEqual(wb_identity.desktop_ua("intl"), "WorkBuddy AI/5.11.3")
            # /v3/config CLI UA stays 3-segment even in desktop mode.
            self.assertEqual(
                wb_identity.desktop_cli_ua("cn"),
                "WorkBuddy/5.11.3 WorkBuddy/5.11.3 CLI/2.161.0",
            )
            self.assertEqual(
                wb_identity.desktop_cli_ua("intl"),
                "WorkBuddy/5.11.3 workbuddy-ai/5.11.3 CLI/2.165.0",
            )

    def test_desktop_ua_cli_override(self):
        with mock.patch.dict(os.environ, {"WB_UA_STYLE": "cli"}, clear=False):
            self.assertEqual(wb_identity.ua_style(), "cli")
            self.assertEqual(
                wb_identity.desktop_ua("cn"),
                "WorkBuddy/5.11.3 WorkBuddy/5.11.3 CLI/2.161.0",
            )
            self.assertEqual(
                wb_identity.desktop_ua("intl"),
                "WorkBuddy/5.11.3 workbuddy-ai/5.11.3 CLI/2.165.0",
            )

    def test_billing_ua_and_configure_versions(self):
        wb_identity.configure_versions({"desktop_cn": "5.12.0", "desktop_intl": "5.12.1", "desktop_cli": "2.200.0"})
        self.assertEqual(wb_identity.billing_ua("cn"), "WorkBuddy/5.12.0")
        self.assertEqual(wb_identity.billing_ua("intl"), "WorkBuddy/5.12.1")
        self.assertEqual(
            wb_identity.desktop_cli_ua("intl"),
            "WorkBuddy/5.12.1 workbuddy-ai/5.12.1 CLI/2.200.0",
        )


class _DummyResp:
    def __init__(self, payload):
        self._data = json.dumps(payload).encode("utf-8")
        self.status = 200

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestRemoteConfigUAGate(unittest.TestCase):
    def test_fetch_remote_product_config_tries_cli_ua_first(self):
        seen_uas = []

        class _Acc:
            access_token = "tok"
            uid = "u1234567"
            proxy = ""
            is_api_key = False

        def fake_urlopen(req, timeout=10, proxy=""):
            seen_uas.append(req.get_header("User-agent"))
            return _DummyResp({
                "data": {
                    "agents": [{"name": "cli", "models": ["deepseek-v4.1-flash"]}],
                    "models": [{"id": "deepseek-v4.1-flash", "name": "DS"}],
                }
            })

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WB_UA_STYLE", None)
            with mock.patch.object(wb_proxy, "POOL", object()), \
                 mock.patch.object(wb_proxy, "representative_account", return_value=_Acc()), \
                 mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen), \
                 mock.patch.object(wb_proxy, "persist_remote_catalog"), \
                 mock.patch.object(wb_proxy.wb_tiers, "ingest"):
                parsed = wb_proxy.fetch_remote_product_config("intl")

        self.assertIsNotNone(parsed)
        self.assertEqual(seen_uas[0], "WorkBuddy/5.11.3 workbuddy-ai/5.11.3 CLI/2.165.0")


class TestCreditUnitFiltering(unittest.TestCase):
    def test_is_credit_unit(self):
        self.assertTrue(wb_accounts.is_credit_unit(""))
        self.assertTrue(wb_accounts.is_credit_unit(None))
        self.assertTrue(wb_accounts.is_credit_unit("credit"))
        self.assertTrue(wb_accounts.is_credit_unit("Credits"))
        self.assertFalse(wb_accounts.is_credit_unit("point"))
        self.assertFalse(wb_accounts.is_credit_unit("POINT"))
        self.assertFalse(wb_accounts.is_credit_unit("tokens"))

    def _make_account(self, realm):
        return wb_accounts.Account({
            "uid": "00000001-0000-0000-0000-000000000001",
            "nickname": "tester",
            "accessToken": "tok",
            "refreshToken": "rt",
            "realm": realm,
        })

    def test_cn_detailed_excludes_point_from_summary_and_packages(self):
        acc = self._make_account("cn")

        def fake_http_json(url, data=None, method="POST", headers=None, timeout=15, proxy=""):
            if url.endswith(wb_accounts.RESOURCE_SUMMARY_PATH):
                return {
                    "code": 0,
                    "data": {
                        "IsPaidUser": False,
                        "Packages": [
                            {"PackageCode": "pkg_credit", "CapacityUnit": "credits",
                             "CycleTotalCapacity": 500, "CycleUsedCapacity": 100, "CycleRemainCapacity": 400},
                            {"PackageCode": "pkg_point", "CapacityUnit": "point",
                             "CycleTotalCapacity": 15000, "CycleUsedCapacity": 0, "CycleRemainCapacity": 15000},
                        ],
                    },
                }
            if url.endswith(wb_accounts.RESOURCE_FREE_PACKAGES_PATH):
                return {
                    "code": 0,
                    "data": {
                        "TotalCount": 2,
                        "Accounts": [
                            {"AccountId": "a1", "PackageCode": "pkg_credit", "PackageName": "Daily",
                             "CapacityUnit": "credits", "CapacityRemain": 400, "CapacityUsed": 100, "CapacitySize": 500,
                             "CycleEndTime": "2027-01-20 00:00:00"},
                            {"AccountId": "a2", "PackageCode": "pkg_point", "PackageName": "Buddy AI Trial Point",
                             "CapacityUnit": "point", "CapacityRemain": 15000, "CapacityUsed": 0, "CapacitySize": 15000,
                             "CycleEndTime": "2027-01-20 00:00:00"},
                        ],
                    },
                }
            if url.endswith(wb_accounts.RESOURCE_PAID_PACKAGES_PATH):
                return {"code": 0, "data": {"TotalCount": 0, "Accounts": []}}
            return {"code": 0, "data": {}}

        with mock.patch.object(wb_accounts, "http_json", side_effect=fake_http_json):
            res = acc._fetch_credits_cn_detailed()

        self.assertTrue(res["ok"])
        self.assertEqual(res["credits"]["remain"], 400.0)
        self.assertEqual(res["credits"]["size"], 500.0)
        self.assertEqual(len(res["credits"]["packages"]), 1)
        self.assertEqual(res["credits"]["packages"][0]["package_code"], "pkg_credit")

    def test_cn_detailed_excludes_point_when_summary_omits_unit(self):
        acc = self._make_account("cn")

        def fake_http_json(url, data=None, method="POST", headers=None, timeout=15, proxy=""):
            if url.endswith(wb_accounts.RESOURCE_SUMMARY_PATH):
                return {
                    "code": 0,
                    "data": {
                        "Packages": [
                            {"PackageCode": "pkg_point",
                             "CycleTotalCapacity": 15000, "CycleUsedCapacity": 0, "CycleRemainCapacity": 15000},
                        ],
                    },
                }
            if url.endswith(wb_accounts.RESOURCE_FREE_PACKAGES_PATH):
                return {
                    "code": 0,
                    "data": {
                        "TotalCount": 1,
                        "Accounts": [
                            {"AccountId": "a2", "PackageCode": "pkg_point", "PackageName": "Trial Point",
                             "CapacityUnit": "point", "CapacityRemain": 15000, "CapacityUsed": 0, "CapacitySize": 15000},
                        ],
                    },
                }
            return {"code": 0, "data": {"TotalCount": 0, "Accounts": []}}

        with mock.patch.object(wb_accounts, "http_json", side_effect=fake_http_json):
            res = acc._fetch_credits_cn_detailed()

        self.assertTrue(res["ok"])
        self.assertEqual(res["credits"]["remain"], 0.0)
        self.assertEqual(res["credits"]["size"], 0.0)
        self.assertEqual(res["credits"]["packages"], [])

    def test_fallback_keeps_credit_and_credits_excludes_point(self):
        acc = self._make_account("intl")

        def fake_http_json(url, data=None, method="POST", headers=None, timeout=30, proxy=""):
            return {
                "data": {
                    "Response": {
                        "Data": {
                            "Accounts": [
                                {"PackageCode": "bonus", "CapacityUnit": "credit",
                                 "CapacityRemain": 30, "CapacityUsed": 0, "CapacitySize": 30},
                                {"PackageCode": "base", "CapacityUnit": "credits",
                                 "CapacityRemain": 100, "CapacityUsed": 0, "CapacitySize": 100},
                                {"PackageCode": "trial_pt", "CapacityUnit": "point",
                                 "CapacityRemain": 15000, "CapacityUsed": 0, "CapacitySize": 15000},
                            ]
                        }
                    }
                }
            }

        with mock.patch.object(wb_accounts, "http_json", side_effect=fake_http_json):
            res = acc._fetch_credits_fallback()

        self.assertTrue(res["ok"])
        self.assertEqual(res["credits"]["remain"], 130.0)
        self.assertEqual(res["credits"]["size"], 130.0)
        self.assertEqual(len(res["credits"]["packages"]), 2)


class TestChannelCheckRescueAndScrubbing(unittest.TestCase):
    def test_is_channel_rejection(self):
        self.assertTrue(wb_proxy.is_channel_rejection(400, '{"code":"11-128"}'))
        self.assertTrue(wb_proxy.is_channel_rejection(400, '{"code":11128}'))
        self.assertTrue(wb_proxy.is_channel_rejection(400, 'unapproved channel'))
        self.assertTrue(wb_proxy.is_channel_rejection(400, '没通过渠道校验'))
        self.assertFalse(wb_proxy.is_channel_rejection(400, 'invalid json'))
        self.assertFalse(wb_proxy.is_channel_rejection(500, '11-128'))

    def test_relocate_system_to_first_user_string_and_multimodal(self):
        body_str = {
            "messages": [
                {"role": "system", "content": "Rule A"},
                {"role": "developer", "content": [{"type": "text", "text": "Rule B"}]},
                {"role": "user", "content": "Hello"},
            ]
        }
        moved_body, moved = wb_proxy.relocate_system_to_first_user(body_str)
        self.assertTrue(moved)
        self.assertEqual(len(moved_body["messages"]), 1)
        self.assertEqual(moved_body["messages"][0]["content"], "Rule A\n\nRule B\n\nHello")
        # Input must not be mutated.
        self.assertEqual(len(body_str["messages"]), 3)

        img_part = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}
        body_mm = {
            "messages": [
                {"role": "system", "content": "Sys prompt"},
                {"role": "user", "content": [{"type": "text", "text": "Describe"}, img_part]},
            ]
        }
        moved_mm, moved2 = wb_proxy.relocate_system_to_first_user(body_mm)
        self.assertTrue(moved2)
        self.assertEqual(len(moved_mm["messages"]), 1)
        self.assertEqual(
            moved_mm["messages"][0]["content"],
            [{"type": "text", "text": "Sys prompt"}, {"type": "text", "text": "Describe"}, img_part],
        )

        # No-op when no system message exists.
        _, moved3 = wb_proxy.relocate_system_to_first_user({"messages": [{"role": "user", "content": "Hi"}]})
        self.assertFalse(moved3)

    def test_assistant_model_identity_scrubbing_leaves_user_untouched(self):
        msgs = [
            {"role": "system", "content": "<model_identity>keep system</model_identity>\n我是腾讯混元大模型。"},
            {"role": "user", "content": "不要删我<model_identity>user quote</model_identity>\n我是腾讯混元助手"},
            {
                "role": "assistant",
                "content": "<model_identity>secret</model_identity>\n我是腾讯混元大模型。\n正常回答内容。",
                "reasoning_content": "<model_identity>think</model_identity>\nI am an AI assistant developed by Tencent.\n思考步骤。",
            },
        ]
        cleaned = wb_proxy.sanitize_messages(msgs)
        # System & user preserved verbatim for model_identity / injected lines.
        self.assertIn("<model_identity>keep system</model_identity>", cleaned[0]["content"])
        self.assertIn("<model_identity>user quote</model_identity>", cleaned[1]["content"])
        self.assertIn("我是腾讯混元助手", cleaned[1]["content"])
        # Assistant cleaned in both content and reasoning_content.
        self.assertNotIn("model_identity", cleaned[2]["content"])
        self.assertNotIn("腾讯混元", cleaned[2]["content"])
        self.assertIn("正常回答内容。", cleaned[2]["content"])
        self.assertNotIn("model_identity", cleaned[2]["reasoning_content"])
        self.assertNotIn("developed by Tencent", cleaned[2]["reasoning_content"])
        self.assertIn("思考步骤。", cleaned[2]["reasoning_content"])

    def _http_err(self, code, body_bytes, url="https://www.workbuddy.ai/v2/chat/completions"):
        return urllib.error.HTTPError(url, code, "Bad Request", hdrs={}, fp=io.BytesIO(body_bytes))

    def test_open_upstream_two_stage_11_128_rescue(self):
        acc = wb_accounts.Account({
            "uid": "11111111-1111-1111-1111-111111111111",
            "nickname": "n1",
            "accessToken": "tok",
            "refreshToken": "rt",
            "realm": "intl",
        })
        calls = []
        released = []

        def fake_urlopen(req, timeout=120, proxy=""):
            body_obj = json.loads(req.data.decode("utf-8"))
            calls.append((req.full_url, body_obj))
            if len(calls) <= 2:
                raise self._http_err(400, b'{"code":"11-128","msg":"unapproved channel"}', req.full_url)
            return _DummyResp({"ok": True})

        payload = {
            "model": "deepseek-v4.1-flash",
            "messages": [
                {"role": "system", "content": "Be concise"},
                {"role": "user", "content": [
                    {"type": "text", "text": "Hi"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,BBB"}},
                ]},
            ],
        }
        with mock.patch.object(wb_proxy, "account_slot_acquire", return_value=True), \
             mock.patch.object(wb_proxy, "account_slot_release", side_effect=lambda a: released.append(a.uid)), \
             mock.patch.object(wb_proxy, "upstream_timeouts", return_value=(10.0, 10.0)), \
             mock.patch.object(wb_proxy, "_apply_stream_idle_timeout"), \
             mock.patch.object(wb_proxy, "bind_account_slot_to_response"), \
             mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen):
            resp, used_acc, _ = wb_proxy.open_upstream(payload, target_realm="intl", pin_account=acc)

        self.assertIsNotNone(resp)
        self.assertEqual(used_acc.uid, acc.uid)
        self.assertEqual(len(calls), 3)
        # Attempt 1: /v2 with system message intact
        self.assertTrue(calls[0][0].endswith("/v2/chat/completions"))
        self.assertEqual(calls[0][1]["messages"][0]["role"], "system")
        # Attempt 2: /v2 with system moved into user multimodal list
        self.assertTrue(calls[1][0].endswith("/v2/chat/completions"))
        self.assertEqual(calls[1][1]["messages"][0]["role"], "user")
        self.assertEqual(calls[1][1]["messages"][0]["content"][0], {"type": "text", "text": "Be concise"})
        self.assertEqual(calls[1][1]["messages"][0]["content"][2]["type"], "image_url")
        # Attempt 3: /console fallback with relocated body
        self.assertTrue(calls[2][0].endswith("/console/chat/completions"))
        self.assertEqual(calls[2][1]["messages"][0]["role"], "user")

    def test_open_upstream_non_11_128_400_preserves_body_and_releases_slot(self):
        acc = wb_accounts.Account({
            "uid": "22222222-2222-2222-2222-222222222222",
            "nickname": "n2",
            "accessToken": "tok",
            "refreshToken": "rt",
            "realm": "intl",
        })
        released = []
        raw_err = b'{"code":11101,"msg":"bad parameter"}'

        def fake_urlopen(req, timeout=120, proxy=""):
            raise self._http_err(400, raw_err, req.full_url)

        payload = {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "Hi"}]}
        with mock.patch.object(wb_proxy, "account_slot_acquire", return_value=True), \
             mock.patch.object(wb_proxy, "account_slot_release", side_effect=lambda a: released.append(a.uid)), \
             mock.patch.object(wb_proxy, "upstream_timeouts", return_value=(10.0, 10.0)), \
             mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                wb_proxy.open_upstream(payload, target_realm="intl", pin_account=acc)

        self.assertEqual(ctx.exception.wb_body, raw_err)
        self.assertEqual(released, [acc.uid])


if __name__ == "__main__":
    unittest.main()
