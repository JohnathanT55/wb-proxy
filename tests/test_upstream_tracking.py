import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
import io
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
APP_DIR = os.path.join(REPO_ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import wb_accounts  # noqa: E402
import wb_proxy     # noqa: E402
import wb_watchdog  # noqa: E402


def _load_check_upstream():
    script_path = os.path.join(REPO_ROOT, "scripts", "check-upstream.py")
    spec = importlib.util.spec_from_file_location("check_upstream_mod", script_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestWatchdogGithubReleases(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_normalize_github_repos_config(self):
        cfg = wb_watchdog.normalize_config({
            "enabled": True,
            "github_releases": {
                "enabled": True,
                "repos": [
                    "https://github.com/ithtelab/workbuddy-manager.git",
                    "invalid repo!",
                    "https://evil.example.com/a/b",
                    "owner-one/repo_two",
                    "ithtelab/workbuddy-manager",
                ],
            },
        })
        self.assertTrue(cfg["github_releases"]["enabled"])
        self.assertEqual(
            cfg["github_releases"]["repos"],
            ["ithtelab/workbuddy-manager", "owner-one/repo_two"],
        )

    def test_github_release_baseline_alert_and_ack(self):
        cfg = wb_watchdog.normalize_config({
            "enabled": True,
            "targets": ["https://www.workbuddy.cn/"],
            "check_compensation": False,
            "github_releases": {
                "enabled": True,
                "repos": ["ithtelab/workbuddy-manager"],
            },
        })

        html_body = "<html><title>WB</title></html>"
        rel_v1 = json.dumps({
            "tag_name": "v2.12.8",
            "name": "v2.12.8",
            "published_at": "2026-12-18T00:00:00Z",
            "html_url": "https://github.com/ithtelab/workbuddy-manager/releases/tag/v2.12.8",
            "body": "Routine release",
        })
        rel_v2 = json.dumps({
            "tag_name": "v2.12.9",
            "name": "v2.12.9",
            "published_at": "2026-12-22T15:09:55Z",
            "html_url": "https://github.com/ithtelab/workbuddy-manager/releases/tag/v2.12.9",
            "body": "Fix 11-128 channel check and 401 refresh false positives",
        })

        current_rel = {"payload": rel_v1}
        notified = []

        def fake_fetch(url):
            if "api.github.com/repos/" in url:
                return {"url": url, "status": 200, "content_type": "application/json", "body": current_rel["payload"]}
            return {"url": url, "status": 200, "content_type": "text/html", "body": html_body}

        def fake_notify(title, sev, msg, config):
            notified.append((title, sev, msg))
            return {"smtp": {"ok": True}}

        # Run 1: establishes baseline silently
        r1 = wb_watchdog.run_check(self.tmp.name, cfg, fetcher=fake_fetch, notify_fn=fake_notify, now=1000.0)
        self.assertEqual(r1["changed_count"], 0)
        self.assertEqual(len(notified), 0)
        self.assertTrue(r1["github_releases"][0]["initialized"])

        # Run 2: same tag -> no alert
        r2 = wb_watchdog.run_check(self.tmp.name, cfg, fetcher=fake_fetch, notify_fn=fake_notify, now=2000.0)
        self.assertEqual(r2["changed_count"], 0)
        self.assertEqual(len(notified), 0)

        # Run 3: new tag with 11-128 -> critical alert & pending item
        current_rel["payload"] = rel_v2
        r3 = wb_watchdog.run_check(self.tmp.name, cfg, fetcher=fake_fetch, notify_fn=fake_notify, now=3000.0)
        self.assertEqual(r3["changed_count"], 1)
        self.assertEqual(len(notified), 1)
        self.assertEqual(notified[0][1], "critical")
        self.assertIn("v2.12.9", notified[0][2])

        st_before = wb_watchdog.status(self.tmp.name, cfg)
        self.assertIn("github:ithtelab/workbuddy-manager", st_before["pending"])

        # Ack promotes pending release to baseline
        ack = wb_watchdog.ack_baselines(self.tmp.name, now=3100.0)
        self.assertIn("github:ithtelab/workbuddy-manager", ack["acked"])
        st_after = wb_watchdog.status(self.tmp.name, cfg)
        self.assertEqual(st_after["pending"], {})
        self.assertEqual(st_after["github_releases"]["ithtelab/workbuddy-manager"]["tag"], "v2.12.9")


class TestUpstreamTrackerScript(unittest.TestCase):
    def setUp(self):
        self.mod = _load_check_upstream()

    def test_classify_change_priorities_and_targets(self):
        p0 = self.mod.classify_change("fix: handle 11-128 channel check and CapacityUnit point", ["upstream/proxy.go"])
        self.assertEqual(p0["priority"], "P0")
        self.assertIn("app/wb_proxy.py / app/wb_compat.py", p0["targets"])
        self.assertIn("app/wb_accounts.py / app/wb_scheduler.py / app/wb_account_risk.py", p0["targets"])

        p1_zh = self.mod.classify_change("fix(#481): 流式客户端断开记录明确原因并完成收尾")
        self.assertEqual(p1_zh["priority"], "P1")

        low = self.mod.classify_change("style: adjust button spacing", ["frontend/src/App.tsx"])
        self.assertEqual(low["priority"], "Low")

    def test_collect_diff_render_and_baseline_save(self):
        baseline = {
            "repo": "ithtelab/workbuddy-manager",
            "last_tag": "v2.12.8",
            "last_commit_sha": "1111111111111111",
        }

        def fake_get(path):
            if "/releases?" in path:
                return [
                    {
                        "tag_name": "v2.12.9",
                        "name": "v2.12.9",
                        "published_at": "2026-12-22T15:09:55Z",
                        "html_url": "https://github.com/ithtelab/workbuddy-manager/releases/tag/v2.12.9",
                        "body": "fix 401 refresh false positives",
                    },
                    {"tag_name": "v2.12.8", "name": "v2.12.8"},
                ]
            if "/compare/" in path:
                return {
                    "status": "ahead",
                    "ahead_by": 2,
                    "html_url": "https://github.com/ithtelab/workbuddy-manager/compare/1111...2222",
                    "files": [{"filename": "upstream/auth.go"}, {"filename": "frontend/page.tsx"}],
                    "commits": [
                        {
                            "sha": "aaaa1111bbbb2222",
                            "html_url": "https://github.com/ithtelab/workbuddy-manager/commit/aaaa1111",
                            "commit": {
                                "message": "fix: UI scrollbar",
                                "author": {"date": "2026-12-22T10:00:00Z"},
                            },
                        },
                        {
                            "sha": "2222333344445555",
                            "html_url": "https://github.com/ithtelab/workbuddy-manager/commit/22223333",
                            "commit": {
                                "message": "fix: 401 需重登误报",
                                "author": {"date": "2026-12-22T12:00:00Z"},
                            },
                        },
                    ],
                }
            raise AssertionError(f"Unexpected path: {path}")

        summary = self.mod.collect_upstream_diff(baseline, fetcher=fake_get)
        self.assertTrue(summary["has_updates"])
        self.assertTrue(summary["has_important_updates"])
        self.assertEqual(summary["latest_tag"], "v2.12.9")
        self.assertEqual(summary["p1_count"], 1)
        self.assertEqual(summary["low_count"], 1)

        md = self.mod.render_markdown(summary)
        self.assertIn("v2.12.9", md)
        self.assertIn("app/wb_accounts.py", md)

        with tempfile.TemporaryDirectory() as td:
            bpath = os.path.join(td, "baseline.json")
            saved = self.mod.save_baseline(bpath, baseline, summary)
            self.assertEqual(saved["last_tag"], "v2.12.9")
            self.assertEqual(saved["last_commit_sha"], "2222333344445555")

    def test_compare_404_falls_back_to_recent_commits(self):
        baseline = {
            "repo": "ithtelab/workbuddy-manager",
            "last_tag": "v2.12.8",
            "last_commit_sha": "deadbeef0000",
        }

        def fake_get(path):
            if "/releases?" in path:
                return [{"tag_name": "v2.12.8", "name": "v2.12.8"}]
            if "/compare/" in path:
                raise urllib.error.HTTPError(path, 404, "Not Found", {}, io.BytesIO(b""))
            if "/commits?" in path:
                return [
                    {
                        "sha": "cccc999900001111",
                        "html_url": "https://github.com/ithtelab/workbuddy-manager/commit/cccc9999",
                        "commit": {"message": "fix: 11-128 header tweak", "author": {"date": "2026-12-23T00:00:00Z"}},
                    }
                ]
            raise AssertionError(path)

        summary = self.mod.collect_upstream_diff(baseline, fetcher=fake_get)
        self.assertEqual(summary["compare_status"], "fallback_recent")
        self.assertEqual(summary["p0_count"], 1)
        self.assertTrue(summary["has_important_updates"])

    def test_multi_source_diff_error_isolation_render_and_save(self):
        multi_baseline = {
            "schema_version": 2,
            "sources": [
                {
                    "repo": "niyouqianma/workbuddy2api-hub",
                    "tier": "primary",
                    "role": "同源主线",
                    "last_tag": "v2.9.6",
                    "last_commit_sha": "1111aaaa",
                },
                {
                    "repo": "88lin/workbuddy-auto-signin",
                    "tier": "secondary",
                    "role": "成长任务",
                    "last_tag": "v1.9.0",
                    "last_commit_sha": "2222bbbb",
                },
                {
                    "repo": "broken/deleted-repo",
                    "tier": "secondary",
                    "role": "异常测试源",
                    "last_tag": "v1.0.0",
                    "last_commit_sha": "3333cccc",
                },
            ],
        }

        def fake_get(path):
            if "broken/deleted-repo" in path:
                raise urllib.error.HTTPError(path, 404, "Not Found", {}, io.BytesIO(b""))
            if "niyouqianma/workbuddy2api-hub/releases" in path:
                return [
                    {
                        "tag_name": "v2.9.7",
                        "name": "v2.9.7",
                        "published_at": "2026-12-31T10:00:00Z",
                        "html_url": "https://github.com/niyouqianma/workbuddy2api-hub/releases/tag/v2.9.7",
                        "body": "Add Turing X-Device-Token and 5.13 support (#302)",
                    },
                    {"tag_name": "v2.9.6", "name": "v2.9.6"},
                ]
            if "niyouqianma/workbuddy2api-hub/compare" in path:
                return {
                    "status": "ahead",
                    "ahead_by": 1,
                    "html_url": "https://github.com/niyouqianma/workbuddy2api-hub/compare/1111...9999",
                    "files": [{"filename": "backend/wb_identity.py"}],
                    "commits": [{
                        "sha": "9999eeee00001111",
                        "html_url": "https://github.com/niyouqianma/workbuddy2api-hub/commit/9999eeee",
                        "commit": {"message": "feat: support X-Device-Token (#302)", "author": {"date": "2026-12-31T09:00:00Z"}},
                    }],
                }
            if "88lin/workbuddy-auto-signin/releases" in path:
                return [{"tag_name": "v1.9.0", "name": "v1.9.0"}]
            if "88lin/workbuddy-auto-signin/compare" in path:
                return {"status": "identical", "ahead_by": 0, "files": [], "commits": []}
            raise AssertionError(path)

        agg = self.mod.collect_multi_source_diff(multi_baseline, fetcher=fake_get)
        self.assertEqual(agg["source_count"], 3)
        self.assertEqual(agg["changed_sources"], ["niyouqianma/workbuddy2api-hub"])
        self.assertEqual(agg["important_sources"], ["niyouqianma/workbuddy2api-hub"])
        self.assertEqual(agg["failed_sources"], ["broken/deleted-repo"])
        self.assertTrue(agg["has_important_updates"])
        self.assertEqual(agg["total_p0"], 1)
        self.assertNotEqual(agg["state_fingerprint"], "clean")

        md = self.mod.render_multi_markdown(agg)
        self.assertIn("多源参照仓库变更汇总", md)
        self.assertIn("niyouqianma/workbuddy2api-hub", md)
        self.assertIn("`#302`", md)
        self.assertIn("broken/deleted-repo", md)

        # Filtered run
        only_88 = self.mod.collect_multi_source_diff(multi_baseline, fetcher=fake_get, source_filter="88lin")
        self.assertEqual(only_88["source_count"], 1)
        self.assertFalse(only_88["has_updates"])

        # Save advances only updated healthy source
        with tempfile.TemporaryDirectory() as td:
            bpath = os.path.join(td, "baseline.json")
            saved = self.mod.save_multi_baseline(bpath, multi_baseline, agg)
            by_repo = {s["repo"]: s for s in saved["sources"]}
            self.assertEqual(by_repo["niyouqianma/workbuddy2api-hub"]["last_tag"], "v2.9.7")
            self.assertEqual(by_repo["niyouqianma/workbuddy2api-hub"]["last_commit_sha"], "9999eeee00001111")
            self.assertEqual(by_repo["88lin/workbuddy-auto-signin"]["last_tag"], "v1.9.0")
            self.assertEqual(by_repo["broken/deleted-repo"]["last_tag"], "v1.0.0")

        # Watchdog default repos includes both primary sources
        self.assertIn("niyouqianma/workbuddy2api-hub", wb_watchdog.DEFAULT_GITHUB_REPOS)
        self.assertIn("ithtelab/workbuddy-manager", wb_watchdog.DEFAULT_GITHUB_REPOS)


class TestUpstreamV2129SyncFixes(unittest.TestCase):
    def test_note_success_clears_need_relogin_and_streak(self):
        acc = wb_accounts.Account({
            "uid": "u-sync-546-a",
            "accessToken": "tok-valid",
            "refreshToken": "rt-valid",
            "realm": "cn",
        })
        acc.token_expired = True
        acc._credits_401_streak = 2
        acc.credits = {"remain": 120, "need_relogin": True}

        acc.note_success(model="deepseek-v4.1-flash")

        self.assertFalse(acc.token_expired)
        self.assertEqual(acc._credits_401_streak, 0)
        self.assertNotIn("need_relogin", acc.credits)

    def test_locally_expired_401_with_transient_refresh_failure_does_not_flag_need_relogin(self):
        acc = wb_accounts.Account({
            "uid": "u-sync-546-b",
            "accessToken": "expired-tok",
            "refreshToken": "rt-still-good",
            "realm": "cn",
        })
        acc.expires_at = time.time() - 3600
        acc.token_expired = False
        acc.credits = {"remain": 88}

        # Transient refresh failure (network/429) leaves token_expired=False
        with mock.patch.object(wb_accounts, "http_json", side_effect=RuntimeError("HTTP 401 Unauthorized")), \
                mock.patch.object(acc, "refresh", return_value=False):
            r1 = acc._fetch_credits_cn_detailed()
            r2 = acc._fetch_credits_cn_detailed()
        self.assertFalse(r1["ok"])
        self.assertFalse(r1["need_relogin"])
        self.assertTrue(r1.get("token_expired_local"))
        self.assertFalse(r2["need_relogin"])
        self.assertEqual(acc._credits_401_streak, 0)
        self.assertNotIn("need_relogin", acc.credits)

        # Upstream 401/12153 during refresh sets token_expired=True -> immediately flags need_relogin
        def fake_revoked_refresh():
            acc.token_expired = True
            return False

        with mock.patch.object(wb_accounts, "http_json", side_effect=RuntimeError("HTTP 401 Unauthorized")), \
                mock.patch.object(acc, "refresh", side_effect=fake_revoked_refresh):
            r3 = acc._fetch_credits_cn_detailed()
        self.assertFalse(r3["ok"])
        self.assertTrue(r3["need_relogin"])
        self.assertTrue(acc.credits.get("need_relogin"))

    def test_chat_stream_client_disconnect_logs_clear_reason(self):
        class _BrokenWFile:
            def write(self, data):
                raise BrokenPipeError("client closed")

            def flush(self):
                pass

        class _OneChunkUpstream:
            def __init__(self):
                self.closed = False
                self._sent = False

            def readline(self):
                if self._sent:
                    return b""
                self._sent = True
                return b'data: {"id":"c1","choices":[{"delta":{"content":"hi"}}]}\n\n'

            def __iter__(self):
                return self

            def __next__(self):
                line = self.readline()
                if not line:
                    raise StopIteration
                return line

            def close(self):
                self.closed = True

        h = wb_proxy.Handler.__new__(wb_proxy.Handler)
        h.path = "/v1/chat/completions"
        h.wfile = _BrokenWFile()
        h.headers = {}
        h.key_entry = None
        h._client_model = "deepseek-v4.1-flash"
        h.send_response = lambda *a, **k: None
        h.send_header = lambda *a, **k: None
        h.end_headers = lambda *a, **k: None
        h._key_id = lambda: ""
        h._tap_capture = lambda **k: None

        acc = wb_accounts.Account({"uid": "u-sync-481", "accessToken": "t", "realm": "cn"})
        up = _OneChunkUpstream()
        logs = []
        usage_calls = []

        with mock.patch.object(wb_proxy, "log", side_effect=lambda msg, **kw: logs.append((msg, kw))), \
                mock.patch.object(wb_proxy, "record_upstream_usage", side_effect=lambda *a, **kw: usage_calls.append(kw)):
            h._chat_stream_response(up, "deepseek-v4.1-flash", {}, acc, time.time(), realm="cn")

        self.assertTrue(up.closed)
        self.assertTrue(any("client disconnected" in m and kw.get("tag") == "stream" for m, kw in logs))
        self.assertEqual(usage_calls[-1].get("outcome"), "client_aborted")


if __name__ == "__main__":
    unittest.main()
