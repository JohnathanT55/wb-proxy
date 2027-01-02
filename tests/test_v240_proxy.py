import io
import json
import os
import sys
import types
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = str(REPO_ROOT / "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import wb_accounts  # noqa: E402
import wb_identity  # noqa: E402
import wb_proxy     # noqa: E402
import wb_tasks     # noqa: E402


class _DummyResp:
    def __init__(self, payload, status=200):
        self._data = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _StubHandler(wb_proxy.Handler):
    def __init__(self, path="/", headers=None, body=b"", panel_ok=True):
        self.path = path
        self.command = "POST"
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

    def body_json(self):
        return json.loads(self.wfile.getvalue().decode("utf-8"))


class TestVersionBumpV240(unittest.TestCase):
    def test_base_version_and_dockerfile_are_240(self):
        self.assertEqual(wb_proxy.BASE_VERSION, "2.4.0")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WB_VERSION", None)
            self.assertEqual(wb_proxy._resolve_running_version(), "2.4.0")
        dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertRegex(dockerfile, r"(?m)^ARG\s+WB_VERSION=2\.4\.0\s*$")


class TestCatalogCandidateRotation(unittest.TestCase):
    def _sample_catalog(self, model_id="deepseek-v4.1-flash"):
        return {
            "data": {
                "agents": [{"name": "cli", "models": [model_id]}],
                "models": [{"id": model_id, "name": "DS"}],
            }
        }

    def _make_acc(self, uid, token="tok"):
        return types.SimpleNamespace(
            uid=uid,
            access_token=token,
            proxy="",
            is_api_key=False,
        )

    def _http_err(self, code, body_bytes):
        return urllib.error.HTTPError(
            "https://copilot.tencent.com/v3/config",
            code,
            "Unauthorized" if code == 401 else "Bad Request",
            {},
            io.BytesIO(body_bytes),
        )

    def test_transient_401_rotates_and_marks_non_revoked(self):
        acc1 = self._make_acc("u-transient-1", "tok-1")
        acc2 = self._make_acc("u-healthy-2", "tok-2")
        marked = []
        attempted_tokens = []

        class _Pool:
            def representative_candidates(self, realm, limit=5):
                self.seen_args = (realm, limit)
                return [acc1, acc2]

            def mark_catalog_auth_failure(self, acc, revoked=False, ttl=300):
                marked.append((acc.uid, revoked, ttl))

        pool = _Pool()

        def fake_urlopen(req, timeout=10, proxy=""):
            auth = req.get_header("Authorization")
            attempted_tokens.append(auth)
            if auth == "Bearer tok-1":
                raise self._http_err(401, b'{"code":401,"msg":"temporary unauthorized"}')
            return _DummyResp(self._sample_catalog())

        with mock.patch.object(wb_proxy, "POOL", pool), \
                mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen), \
                mock.patch.object(wb_proxy, "persist_remote_catalog"), \
                mock.patch.object(wb_proxy.wb_tiers, "ingest"), \
                mock.patch.object(wb_proxy, "log"):
            parsed = wb_proxy.fetch_remote_product_config("cn")

        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[0], ["deepseek-v4.1-flash"])
        self.assertEqual(pool.seen_args, ("cn", 5))
        # Candidate 1 stopped immediately on 401 instead of retrying extra UAs.
        self.assertEqual(attempted_tokens, ["Bearer tok-1", "Bearer tok-2"])
        self.assertEqual(marked, [("u-transient-1", False, 300)])

    def test_12153_revoked_and_invalid_grant_mark_revoked_true(self):
        for body in (
            b'{"code":12153,"msg":"session invalid"}',
            b'{"error":"token_revoked","msg":"revoked by server"}',
            b'{"error":"invalid_grant"}',
        ):
            acc1 = self._make_acc("u-revoked-1", "tok-bad")
            acc2 = self._make_acc("u-good-2", "tok-ok")
            marked = []

            class _Pool:
                def representative_candidates(self, realm, limit=5):
                    return [acc1, acc2]

                def mark_catalog_auth_failure(self, acc, revoked=False, ttl=300):
                    marked.append((acc.uid, revoked, ttl))

            def fake_urlopen(req, timeout=10, proxy="", _body=body):
                if req.get_header("Authorization") == "Bearer tok-bad":
                    raise self._http_err(401, _body)
                return _DummyResp(self._sample_catalog("glm-5.3-flash"))

            with mock.patch.object(wb_proxy, "POOL", _Pool()), \
                    mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen), \
                    mock.patch.object(wb_proxy, "persist_remote_catalog"), \
                    mock.patch.object(wb_proxy.wb_tiers, "ingest"), \
                    mock.patch.object(wb_proxy, "log"):
                parsed = wb_proxy.fetch_remote_product_config("cn")

            self.assertIsNotNone(parsed)
            self.assertEqual(parsed[0], ["glm-5.3-flash"])
            self.assertEqual(marked, [("u-revoked-1", True, 300)], body)

    def test_http_200_json_12153_envelope_rotates_and_marks_revoked(self):
        acc1 = self._make_acc("u-json-12153", "tok-bad")
        acc2 = self._make_acc("u-good-2", "tok-ok")
        marked = []

        class _Pool:
            def representative_candidates(self, realm, limit=5):
                return [acc1, acc2]

            def mark_catalog_auth_failure(self, acc, revoked=False, ttl=300):
                marked.append((acc.uid, revoked, ttl))

        def fake_urlopen(req, timeout=10, proxy=""):
            if req.get_header("Authorization") == "Bearer tok-bad":
                return _DummyResp({"code": 12153, "msg": "token revoked"})
            return _DummyResp(self._sample_catalog("kimi-k3-1"))

        with mock.patch.object(wb_proxy, "POOL", _Pool()), \
                mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen), \
                mock.patch.object(wb_proxy, "persist_remote_catalog"), \
                mock.patch.object(wb_proxy.wb_tiers, "ingest"), \
                mock.patch.object(wb_proxy, "log"):
            parsed = wb_proxy.fetch_remote_product_config("cn")

        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[0], ["kimi-k3-1"])
        self.assertEqual(marked, [("u-json-12153", True, 300)])

    def test_fallback_when_pool_lacks_rotation_methods(self):
        acc = self._make_acc("u-legacy", "tok-legacy")

        def fake_urlopen(req, timeout=10, proxy=""):
            return _DummyResp(self._sample_catalog())

        with mock.patch.object(wb_proxy, "POOL", object()), \
                mock.patch.object(wb_proxy, "representative_account", return_value=acc), \
                mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen), \
                mock.patch.object(wb_proxy, "persist_remote_catalog"), \
                mock.patch.object(wb_proxy.wb_tiers, "ingest"):
            parsed = wb_proxy.fetch_remote_product_config("intl")

        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[0], ["deepseek-v4.1-flash"])


class TestModelsCamelCaseLimits(unittest.TestCase):
    def test_model_entry_emits_camel_case_limits_and_preserves_existing_fields(self):
        with mock.patch.object(wb_proxy.wb_modelsdev, "lookup", return_value=(262144, 65536, "remote")), \
                mock.patch.object(wb_proxy.wb_probes, "clamp_for", return_value=None):
            entry = wb_proxy.model_entry("deepseek-v4.1-flash", {"name": "DeepSeek V4.1"}, realm="cn")

        self.assertEqual(entry["context_length"], 262144)
        self.assertEqual(entry["max_input_tokens"], 262144)
        self.assertEqual(entry["maxInputTokens"], 262144)
        self.assertEqual(entry["max_output_tokens"], 65536)
        self.assertEqual(entry["max_completion_tokens"], 65536)
        self.assertEqual(entry["maxOutputTokens"], 65536)

        # Anthropic /v1/models projection remains intact.
        anth = wb_proxy._as_anthropic_models({"object": "list", "data": [entry]})
        self.assertEqual(len(anth["data"]), 1)
        row = anth["data"][0]
        self.assertEqual(row["type"], "model")
        self.assertEqual(row["context_length"], 262144)
        self.assertEqual(row["max_input_tokens"], 262144)
        self.assertEqual(row["max_output_tokens"], 65536)
        self.assertEqual(row["max_tokens"], 65536)

    def test_model_entry_omits_maxOutputTokens_when_unknown(self):
        with mock.patch.object(wb_proxy.wb_modelsdev, "lookup", return_value=(128000, None, "default")), \
                mock.patch.object(wb_proxy.wb_probes, "clamp_for", return_value=None):
            entry = wb_proxy.model_entry("custom-model", {}, realm="intl")

        self.assertEqual(entry["maxInputTokens"], 128000)
        self.assertNotIn("max_output_tokens", entry)
        self.assertNotIn("maxOutputTokens", entry)


class TestCnLinuxModeIdentity(unittest.TestCase):
    def tearDown(self):
        wb_identity.configure_cn_linux_mode(None)
        wb_identity.configure_versions({})

    def test_default_is_false_and_preserves_5_11_3(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WB_CN_LINUX_MODE", None)
            os.environ.pop("WB_UA_STYLE", None)
            self.assertFalse(wb_identity.cn_linux_mode())
            self.assertEqual(wb_identity.desktop_version("cn"), "5.11.3")
            self.assertEqual(wb_identity.desktop_ua("cn"), "WorkBuddy/5.11.3")
            self.assertFalse(wb_identity.omit_device_token_for_realm("cn"))
            self.assertEqual(wb_identity.desktop_client_headers("cn"), {})

    def test_env_var_enables_and_disables_cn_linux_mode(self):
        for val in ("1", "true", "TRUE", "on", "On"):
            with mock.patch.dict(os.environ, {"WB_CN_LINUX_MODE": val}, clear=False):
                os.environ.pop("WB_UA_STYLE", None)
                self.assertTrue(wb_identity.cn_linux_mode(), val)
                self.assertEqual(wb_identity.desktop_version("cn"), "5.11.8")
                self.assertIn("5.11.8", wb_identity.desktop_ua("cn"))
                self.assertIn("Linux", wb_identity.desktop_ua("cn"))
                self.assertTrue(wb_identity.omit_device_token_for_realm("cn"))
                # Intl must stay untouched
                self.assertEqual(wb_identity.desktop_version("intl"), "5.11.3")
                self.assertEqual(wb_identity.desktop_ua("intl"), "WorkBuddy AI/5.11.3")

        for val in ("0", "false", "off", ""):
            with mock.patch.dict(os.environ, {"WB_CN_LINUX_MODE": val}, clear=False):
                self.assertFalse(wb_identity.cn_linux_mode(), val)
                self.assertEqual(wb_identity.desktop_version("cn"), "5.11.3")
                self.assertFalse(wb_identity.omit_device_token_for_realm("cn"))

    def test_runtime_toggle_headers_and_version_override(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WB_CN_LINUX_MODE", None)
            os.environ.pop("WB_UA_STYLE", None)
            self.assertTrue(wb_identity.configure_cn_linux_mode(True))
            self.assertTrue(wb_identity.cn_linux_mode())
            self.assertTrue(wb_identity.omit_device_token_for_realm("cn"))

            cn_headers = wb_identity.build_identity_headers(
                "workbuddy", "cn", "u-1", "tok-1"
            )
            self.assertEqual(cn_headers["X-IDE-Version"], "5.11.8")
            self.assertIn("5.11.8", cn_headers["User-Agent"])
            self.assertIn("Linux", cn_headers["User-Agent"])
            self.assertEqual(cn_headers["X-Client-Platform"], "linux")
            self.assertEqual(cn_headers["X-OS"], "Linux")

            # Intl headers stay non-Linux 5.11.3
            intl_headers = wb_identity.build_identity_headers(
                "workbuddy", "intl", "u-2", "tok-2"
            )
            self.assertEqual(intl_headers["X-IDE-Version"], "5.11.3")
            self.assertEqual(intl_headers["User-Agent"], "WorkBuddy AI/5.11.3")
            self.assertNotIn("X-Client-Platform", intl_headers)

            # Explicit identity_versions override wins over 5.11.8
            wb_identity.configure_versions({"desktop_cn": "5.12.9"})
            self.assertEqual(wb_identity.desktop_version("cn"), "5.12.9")
            self.assertIn("5.12.9", wb_identity.desktop_ua("cn"))

            # Turning off restores 5.11.3 (once version override cleared)
            wb_identity.configure_versions({})
            self.assertFalse(wb_identity.configure_cn_linux_mode(False))
            self.assertEqual(wb_identity.desktop_version("cn"), "5.11.3")
            self.assertFalse(wb_identity.omit_device_token_for_realm("cn"))


class TestTasksCampaignsEndpoint(unittest.TestCase):
    def _make_pool(self):
        a_cn_ok_1 = wb_accounts.Account({
            "uid": "cn-ok-1", "nickname": "CN One", "accessToken": "t1",
            "realm": "cn", "enabled": True, "tasksEnabled": True,
        })
        a_cn_ok_2 = wb_accounts.Account({
            "uid": "cn-ok-2", "nickname": "CN Two", "accessToken": "t2",
            "realm": "cn", "enabled": True, "tasksEnabled": True,
        })
        a_cn_disabled = wb_accounts.Account({
            "uid": "cn-disabled", "nickname": "Disabled", "accessToken": "t3",
            "realm": "cn", "enabled": False, "tasksEnabled": True,
        })
        a_cn_no_tasks = wb_accounts.Account({
            "uid": "cn-notask", "nickname": "NoTasks", "accessToken": "t4",
            "realm": "cn", "enabled": True, "tasksEnabled": False,
        })
        a_cn_ent = wb_accounts.Account({
            "uid": "cn-ent", "nickname": "Enterprise", "accessToken": "t5",
            "realm": "cn", "enabled": True, "tasksEnabled": True,
            "enterpriseId": "ent-1",
        })
        a_cn_apikey = wb_accounts.Account({
            "uid": "cn-apikey", "nickname": "ApiKey", "accessToken": "ck_12345",
            "realm": "cn", "enabled": True, "tasksEnabled": True,
            "isApiKey": True,
        })
        a_intl = wb_accounts.Account({
            "uid": "intl-1", "nickname": "Intl", "accessToken": "t7",
            "realm": "intl", "enabled": True, "tasksEnabled": True,
        })
        accounts = [a_cn_ok_1, a_cn_ok_2, a_cn_disabled, a_cn_no_tasks,
                    a_cn_ent, a_cn_apikey, a_intl]

        class _Pool:
            def __init__(self, items):
                self.accounts = items

            def get(self, uid):
                for a in self.accounts:
                    if a.uid == uid:
                        return a
                return None

            def task_accounts(self, realm=None):
                return [a for a in self.accounts
                        if (not realm or a.realm == realm) and a.task_active()]

        return _Pool(accounts)

    def test_requires_panel_auth(self):
        self.assertTrue(wb_proxy.Handler._is_panel_route("/tasks/campaigns"))
        h = _StubHandler("/tasks/campaigns", body=b"{}", panel_ok=False)
        h.do_POST()
        self.assertEqual(h.status_code, 401)

    def test_batch_bodyless_and_empty_json_filters_cn_personal_active_only(self):
        pool = self._make_pool()
        called_uids = []

        def fake_campaigns(acc):
            called_uids.append(acc.uid)
            return {
                "ok": True,
                "campaigns": [{"code": "annual_report", "claimed": True}],
                "claimed": 2 if acc.uid == "cn-ok-1" else 1,
                "msg": "claimed ok",
            }

        for body in (b"", b"{}"):
            called_uids.clear()
            with mock.patch.object(wb_proxy, "POOL", pool), \
                    mock.patch.object(wb_tasks, "run_activity_campaigns", fake_campaigns, create=True), \
                    mock.patch.object(wb_proxy, "add_log_entry"), \
                    mock.patch.object(wb_proxy, "invalidate_tasks_cache"), \
                    mock.patch.object(wb_proxy.time, "sleep"):
                h = _StubHandler("/tasks/campaigns", body=body, panel_ok=True)
                h.do_POST()

            self.assertEqual(h.status_code, 200)
            data = h.body_json()
            self.assertTrue(data["ok"])
            self.assertEqual(called_uids, ["cn-ok-1", "cn-ok-2"])
            self.assertEqual(data["total_claimed"], 3)
            self.assertEqual(len(data["results"]), 2)
            self.assertIn("msg", data)

    def test_single_uid_and_ineligible_uid(self):
        pool = self._make_pool()
        called = []

        def fake_campaigns(acc):
            called.append(acc.uid)
            return {"ok": True, "campaigns": ["c1"], "claimed": 4, "msg": "领取 4 项"}

        with mock.patch.object(wb_proxy, "POOL", pool), \
                mock.patch.object(wb_tasks, "run_activity_campaigns", fake_campaigns, create=True), \
                mock.patch.object(wb_proxy, "add_log_entry"), \
                mock.patch.object(wb_proxy, "invalidate_tasks_cache"):
            h = _StubHandler("/tasks/campaigns", body=b'{"uid":"cn-ok-2"}', panel_ok=True)
            h.do_POST()

            h_bad = _StubHandler("/tasks/campaigns", body=b'{"uid":"intl-1"}', panel_ok=True)
            h_bad.do_POST()

            h_ent = _StubHandler("/tasks/campaigns", body=b'{"uid":"cn-ent"}', panel_ok=True)
            h_ent.do_POST()

            h_key = _StubHandler("/tasks/campaigns", body=b'{"uid":"cn-apikey"}', panel_ok=True)
            h_key.do_POST()

        self.assertEqual(h.status_code, 200)
        d = h.body_json()
        self.assertTrue(d["ok"])
        self.assertEqual(called, ["cn-ok-2"])
        self.assertEqual(d["total_claimed"], 4)
        self.assertEqual(len(d["results"]), 1)

        for bad in (h_bad, h_ent, h_key):
            self.assertEqual(bad.status_code, 200)
            self.assertFalse(bad.body_json()["ok"])
            self.assertEqual(bad.body_json()["total_claimed"], 0)

    def test_returns_501_when_runner_absent(self):
        pool = self._make_pool()
        with mock.patch.object(wb_proxy, "POOL", pool):
            had_attr = hasattr(wb_tasks, "run_activity_campaigns")
            orig = getattr(wb_tasks, "run_activity_campaigns", None)
            if had_attr:
                delattr(wb_tasks, "run_activity_campaigns")
            try:
                h = _StubHandler("/tasks/campaigns", body=b"{}", panel_ok=True)
                h.do_POST()
            finally:
                if had_attr:
                    setattr(wb_tasks, "run_activity_campaigns", orig)

        self.assertEqual(h.status_code, 501)
        self.assertFalse(h.body_json()["ok"])


if __name__ == "__main__":
    unittest.main()
