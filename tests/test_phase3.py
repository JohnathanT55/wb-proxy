import base64
import gzip
import hashlib
import http.client
import http.server
import io
import json
import os
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "app"))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import wb_accounts       # noqa: E402
import wb_activity       # noqa: E402
import wb_cost_ledger    # noqa: E402
import wb_pool_text      # noqa: E402
import wb_proxy          # noqa: E402
import wb_region         # noqa: E402
import wb_scheduler      # noqa: E402
import wb_settings       # noqa: E402
import wb_tap            # noqa: E402
import wb_tasks          # noqa: E402
import wb_upstream_pool  # noqa: E402
import wb_usage_gov      # noqa: E402
import wb_usage_io       # noqa: E402


def _fake_jwt(uid="u-1", iss="https://www.workbuddy.ai", exp=None):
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


class _DummyResp:
    def __init__(self, payload, status=200):
        if isinstance(payload, dict) and "choices" in payload:
            msg = (payload["choices"][0] or {}).get("message") or {}
            finish = (payload["choices"][0] or {}).get("finish_reason") or "stop"
            chunk = {
                "id": payload.get("id") or "c1",
                "choices": [{"delta": {"role": "assistant", "content": msg.get("content", "")}, "finish_reason": finish}],
            }
            if "usage" in payload:
                chunk["usage"] = payload["usage"]
            lines = [
                ("data: " + json.dumps(chunk) + "\n\n").encode("utf-8"),
                b"data: [DONE]\n\n",
            ]
            self._lines = lines
            self._data = b"".join(lines)
        elif isinstance(payload, (dict, list)):
            self._data = json.dumps(payload).encode("utf-8")
            self._lines = [self._data]
        elif isinstance(payload, str):
            self._data = payload.encode("utf-8")
            self._lines = [self._data]
        else:
            self._data = payload
            self._lines = [self._data]
        self._pos = 0
        self.status = status
        self.headers = {"Content-Type": "text/event-stream"}

    def read1(self, n=-1):
        if self._pos >= len(self._data):
            return b""
        if n is None or n < 0:
            chunk = self._data[self._pos:]
        else:
            chunk = self._data[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk

    def read(self, n=-1):
        return self.read1(n)

    def __iter__(self):
        return iter(self._lines)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _StreamBytesResp:
    def __init__(self, chunks, fail_after=None):
        self._chunks = list(chunks)
        self._idx = 0
        self._fail_after = fail_after
        self.status = 200
        self.headers = {"Content-Type": "text/event-stream"}

    def __iter__(self):
        return self

    def __next__(self):
        if self._fail_after is not None and self._idx >= self._fail_after:
            raise http.client.IncompleteRead(b"", 10)
        if self._idx >= len(self._chunks):
            raise StopIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk

    def readline(self):
        try:
            return next(self)
        except StopIteration:
            return b""

    def read(self, _n=-1):
        return b""

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _GatewayTestMixin:
    """Mixin starting an isolated in-process wb_proxy HTTP server on 127.0.0.1:0."""

    def start_gateway(self, accounts=None, realm="intl", api_key=""):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.acc_dir = os.path.join(self._tmp.name, "accounts")
        self.usage_dir = os.path.join(self._tmp.name, "usage")
        os.makedirs(self.acc_dir, exist_ok=True)
        os.makedirs(self.usage_dir, exist_ok=True)
        self.usage_log = os.path.join(self.usage_dir, "usage.jsonl")

        pool = wb_accounts.AccountPool(self.acc_dir)
        for acc in (accounts or []):
            pool.add(acc)
        texts = wb_pool_text.TextPool(pool, log=lambda _m: None)
        panel = wb_settings.PanelSessions()
        panel_tok = panel.create()

        patches = [
            mock.patch.object(wb_proxy, "ACCOUNTS_DIR", self.acc_dir),
            mock.patch.object(wb_proxy, "USAGE_DIR", self.usage_dir),
            mock.patch.object(wb_proxy, "USAGE_LOG", self.usage_log),
            mock.patch.object(wb_proxy, "POOL", pool),
            mock.patch.object(wb_proxy, "TEXTS", texts),
            mock.patch.object(wb_proxy, "CURRENT_REALM", realm),
            mock.patch.object(wb_proxy, "API_KEY", api_key),
            mock.patch.object(wb_proxy, "PANEL", panel),
            mock.patch.object(wb_proxy, "log", lambda *a, **kw: None),
            mock.patch.object(wb_proxy, "add_log_entry", lambda *a, **kw: None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        wb_settings._load_cache["key"] = None
        wb_activity.set_data_dir(self.usage_dir)
        self.addCleanup(lambda: wb_activity.set_data_dir(None))
        wb_tap.configure(accounts_dir=self.acc_dir, usage_dir=self.usage_dir)
        self.addCleanup(lambda: wb_tap.configure(accounts_dir=None, usage_dir=None))
        self.addCleanup(lambda: wb_settings._load_cache.update({"key": None, "value": {}}))

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), wb_proxy.Handler)
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        self.pool = pool
        self.texts = texts
        self.panel_token = panel_tok
        self.port = port
        return port

    def http_call(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            if isinstance(body, (dict, list)):
                raw = json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
            elif isinstance(body, str):
                raw = body.encode("utf-8")
            else:
                raw = body
        try:
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()


# ===========================================================================
# R1: Bare-Model-Name Cross-Realm Load Balancing
# ===========================================================================

class TestPhase3CrossRealmLB(_GatewayTestMixin, unittest.TestCase):
    def test_settings_precedence_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            wb_settings._load_cache["key"] = None
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("WB_CROSS_REALM", None)
                self.assertEqual(wb_settings.cross_realm_mode(tmp), "off")
            with mock.patch.dict(os.environ, {"WB_CROSS_REALM": "MERGE"}, clear=False):
                self.assertEqual(wb_settings.cross_realm_mode(tmp), "merge")
                wb_settings.set_cross_realm_mode(tmp, "cn_first")
                self.assertEqual(wb_settings.cross_realm_mode(tmp), "cn_first")
            with self.assertRaises(ValueError):
                wb_settings.set_cross_realm_mode(tmp, "invalid")
            with self.assertRaises(ValueError):
                wb_settings.set_cross_realm_mode(tmp, 123)

        self.start_gateway(realm="intl")
        st, _, raw = self.http_call(
            "POST", "/settings/save",
            body={"cross_realm_mode": "bogus"},
            headers={"X-Panel-Token": self.panel_token},
        )
        self.assertEqual(st, 400)
        st2, _, raw2 = self.http_call(
            "POST", "/settings/save",
            body={"cross_realm_mode": "merge"},
            headers={"X-Panel-Token": self.panel_token},
        )
        self.assertEqual(st2, 200)
        self.assertEqual(json.loads(raw2)["cross_realm_mode"], "merge")

    def test_off_preserves_current_realm_and_one_way_fallback(self):
        cn_acc = _make_account("cn-1", "cn")
        intl_acc = _make_account("intl-1", "intl")
        self.start_gateway(accounts=[cn_acc, intl_acc], realm="intl")
        wb_settings.set_cross_realm_mode(self.acc_dir, "off")
        wb_settings.set_realm_fallback_enabled(self.acc_dir, True)

        seen_urls = []

        def fake_urlopen(req, timeout=120, proxy=""):
            seen_urls.append(req.full_url)
            if "workbuddy.ai" in req.full_url:
                raise urllib.error.HTTPError(
                    req.full_url, 429, "Too Many Requests", hdrs={},
                    fp=io.BytesIO(b'{"code":6004,"msg":"limit"}'),
                )
            return _DummyResp({
                "id": "c1",
                "choices": [{"message": {"role": "assistant", "content": "from cn"}, "finish_reason": "stop"}],
            })

        with mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen):
            st, _, raw = self.http_call(
                "POST", "/v1/chat/completions",
                body={"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
            )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["choices"][0]["message"]["content"], "from cn")
        self.assertEqual(len(seen_urls), 2)
        self.assertIn("workbuddy.ai", seen_urls[0])
        self.assertIn("copilot.tencent.com", seen_urls[1])

    def test_merge_pools_realms_applies_alias_effort_hold_and_exclusive(self):
        cn_acc = _make_account("cn-merge-1", "cn")
        intl_acc = _make_account("intl-merge-1", "intl")
        self.start_gateway(accounts=[cn_acc, intl_acc], realm="intl")
        wb_settings.set_cross_realm_mode(self.acc_dir, "merge")

        seen = []

        def fake_urlopen(req, timeout=120, proxy=""):
            body = json.loads(req.data.decode("utf-8"))
            seen.append((req.full_url, body))
            return _DummyResp({
                "id": "c1",
                "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            })

        with mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen), \
             mock.patch.object(wb_proxy, "restriction_hold_remaining", return_value=0.0):
            # 1) Two bare shared requests (distinct prompts -> distinct session affinity) rotate across CN and Intl
            for idx in range(2):
                st, _, _ = self.http_call(
                    "POST", "/v1/chat/completions",
                    body={
                        "model": "deepseek-v4.1-flash",
                        "reasoning_effort": "high",
                        "messages": [{"role": "user", "content": f"hi {idx}"}],
                    },
                )
                self.assertEqual(st, 200)

            realms_hit = [
                ("cn" if "copilot.tencent.com" in u else "intl", b["model"])
                for u, b in seen
            ]
            self.assertEqual(sorted(realms_hit), [
                ("cn", "deepseek-v4.1-flash"),
                ("intl", "deepseek-v4.1-flash-sg"),
            ])

            # Usage rows record actual account.realm
            with open(self.usage_log, encoding="utf-8") as fh:
                rows = [json.loads(line) for line in fh if line.strip()]
            self.assertEqual(sorted(r["realm"] for r in rows), ["cn", "intl"])

        # 2) Restriction hold on CN skips CN and routes exclusively to Intl
        seen.clear()
        with mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen), \
             mock.patch.object(wb_proxy, "restriction_hold_remaining",
                               side_effect=lambda r: 60.0 if r == "cn" else 0.0):
            for _ in range(2):
                st, _, _ = self.http_call(
                    "POST", "/v1/chat/completions",
                    body={"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                )
                self.assertEqual(st, 200)
        self.assertTrue(all("workbuddy.ai" in u for u, _ in seen))

        # 3) Bare exclusive models route directly to their exclusive_realm
        seen.clear()
        with mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen), \
             mock.patch.object(wb_proxy, "restriction_hold_remaining", return_value=0.0):
            st1, _, _ = self.http_call(
                "POST", "/v1/chat/completions",
                body={"model": "gpt-6-astra", "messages": [{"role": "user", "content": "hi"}]},
            )
            st2, _, _ = self.http_call(
                "POST", "/v1/chat/completions",
                body={"model": "deepseek-v4-pro", "messages": [{"role": "user", "content": "hi"}]},
            )
        self.assertEqual(st1, 200)
        self.assertEqual(st2, 200)
        self.assertIn("workbuddy.ai", seen[0][0])
        self.assertIn("copilot.tencent.com", seen[1][0])

    def test_cn_first_overflow_and_non_overflow_boundaries(self):
        cn_acc = _make_account("cn-first-1", "cn")
        intl_acc = _make_account("intl-first-1", "intl")
        self.start_gateway(accounts=[cn_acc, intl_acc], realm="intl")
        wb_settings.set_cross_realm_mode(self.acc_dir, "cn_first")

        # 1) CN returns 429 -> overflows to Intl (and rewrites model -sg)
        seen = []

        def overflow_on_429(req, timeout=120, proxy=""):
            seen.append((req.full_url, json.loads(req.data.decode("utf-8"))["model"]))
            if "copilot.tencent.com" in req.full_url:
                raise urllib.error.HTTPError(
                    req.full_url, 429, "Too Many Requests", hdrs={},
                    fp=io.BytesIO(b'{"code":6004,"msg":"limit"}'),
                )
            return _DummyResp({
                "id": "c1",
                "choices": [{"message": {"role": "assistant", "content": "from intl"}, "finish_reason": "stop"}],
            })

        with mock.patch.object(wb_accounts, "urlopen", side_effect=overflow_on_429):
            st, _, raw = self.http_call(
                "POST", "/v1/chat/completions",
                body={"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
            )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["choices"][0]["message"]["content"], "from intl")
        self.assertEqual(seen[0][1], "deepseek-v4.1-flash")
        self.assertEqual(seen[1][1], "deepseek-v4.1-flash-sg")

        # 2) CN has 0 ready accounts (e.g. disabled) -> "no usable account" overflows to Intl
        cn_acc.enabled = False
        intl_acc.clear_error()
        seen.clear()
        with mock.patch.object(wb_accounts, "urlopen", side_effect=overflow_on_429):
            st, _, _ = self.http_call(
                "POST", "/v1/chat/completions",
                body={"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
            )
        self.assertEqual(st, 200)
        self.assertEqual(len(seen), 1)
        self.assertIn("workbuddy.ai", seen[0][0])

        # 3) CN 403 / 11140 must NOT overflow to Intl
        cn_acc.enabled = True
        cn_acc.clear_account_ban()
        cn_acc.clear_error()
        seen.clear()

        def fail_403_11140(req, timeout=120, proxy=""):
            seen.append(req.full_url)
            raise urllib.error.HTTPError(
                req.full_url, 403, "Forbidden", hdrs={},
                fp=io.BytesIO(b'{"code":11140,"msg":"restricted"}'),
            )

        with mock.patch.object(wb_accounts, "urlopen", side_effect=fail_403_11140), \
             mock.patch.object(wb_proxy, "note_account_restriction"):
            st, _, _ = self.http_call(
                "POST", "/v1/chat/completions",
                body={"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
            )
        self.assertEqual(st, 403)
        self.assertEqual(len(seen), 1)
        self.assertIn("copilot.tencent.com", seen[0])

        # 4) CN 400 / 11101 model-scoped error must NOT overflow to Intl
        cn_acc.clear_account_ban()
        cn_acc.enabled = True
        cn_acc.clear_error()
        seen.clear()

        def fail_11101(req, timeout=120, proxy=""):
            seen.append(req.full_url)
            raise urllib.error.HTTPError(
                req.full_url, 400, "Bad Request", hdrs={},
                fp=io.BytesIO(b'{"code":11101,"msg":"bad model"}'),
            )

        with mock.patch.object(wb_accounts, "urlopen", side_effect=fail_11101):
            st, _, _ = self.http_call(
                "POST", "/v1/chat/completions",
                body={"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
            )
        self.assertEqual(st, 400)
        self.assertEqual(len(seen), 1)
        self.assertIn("copilot.tencent.com", seen[0])

        # 5) Intl failure in cn_first must NOT bounce back to CN
        cn_acc.enabled = False
        intl_acc.clear_error()
        seen.clear()

        def fail_intl_429(req, timeout=120, proxy=""):
            seen.append(req.full_url)
            raise urllib.error.HTTPError(
                req.full_url, 429, "Too Many Requests", hdrs={},
                fp=io.BytesIO(b'{"code":6004,"msg":"limit"}'),
            )

        with mock.patch.object(wb_accounts, "urlopen", side_effect=fail_intl_429):
            st, _, _ = self.http_call(
                "POST", "/v1/chat/completions",
                body={"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
            )
        self.assertEqual(st, 429)
        self.assertEqual(len(seen), 1)
        self.assertIn("workbuddy.ai", seen[0])

        # 6) PinnedAccountError in cn_first must NOT overflow to Intl
        intl_acc.clear_error()
        with mock.patch.object(wb_proxy, "open_upstream",
                               side_effect=wb_proxy.PinnedAccountError(409, "pinned mismatch", cn_acc.uid)) as mock_open:
            with self.assertRaises(wb_proxy.PinnedAccountError):
                wb_proxy.open_upstream_with_fallback(
                    {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                    cross_realm_mode="cn_first",
                )
        self.assertEqual(mock_open.call_count, 1)

    def test_precedence_pinned_key_query_and_header_override_lb(self):
        cn_acc = _make_account("cn-pin-1", "cn")
        intl_acc = _make_account("intl-pin-1", "intl")
        self.start_gateway(accounts=[cn_acc, intl_acc], realm="intl", api_key="master-secret")

        wb_settings.set_api_keys(self.acc_dir, [
            {"id": "k_cn", "name": "CN Key", "key": "sk-key-cn", "realm": "cn", "enabled": True},
            {"id": "k_free", "name": "Free Key", "key": "sk-key-free", "realm": "", "enabled": True},
        ])

        seen = []

        def ok_open(req, timeout=120, proxy=""):
            seen.append(req.full_url)
            return _DummyResp({
                "id": "c1",
                "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            })

        with mock.patch.object(wb_accounts, "urlopen", side_effect=ok_open):
            # Pinned bare /u/cn-pin-1/ under cross_realm_mode="off" with CURRENT_REALM="intl" -> 409
            wb_settings.set_cross_realm_mode(self.acc_dir, "off")
            st, _, _ = self.http_call(
                "POST", f"/u/{cn_acc.uid}/v1/chat/completions",
                body={"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer sk-key-free"},
            )
            self.assertEqual(st, 409)

            # Pinned bare /u/cn-pin-1/ under merge -> succeeds on CN
            wb_settings.set_cross_realm_mode(self.acc_dir, "merge")
            seen.clear()
            st, _, _ = self.http_call(
                "POST", f"/u/{cn_acc.uid}/v1/chat/completions",
                body={"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer sk-key-free"},
            )
            self.assertEqual(st, 200)
            self.assertIn("copilot.tencent.com", seen[0])

            # Pinned explicit mismatch /u/cn-pin-1/...?realm=intl under merge -> 409
            st, _, _ = self.http_call(
                "POST", f"/u/{cn_acc.uid}/v1/chat/completions?realm=intl",
                body={"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer sk-key-free"},
            )
            self.assertEqual(st, 409)

            # Key-bound realm overrides merge
            seen.clear()
            st, _, _ = self.http_call(
                "POST", "/v1/chat/completions",
                body={"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer sk-key-cn"},
            )
            self.assertEqual(st, 200)
            self.assertIn("copilot.tencent.com", seen[0])

            # Explicit ?realm=intl overrides cn_first
            wb_settings.set_cross_realm_mode(self.acc_dir, "cn_first")
            seen.clear()
            st, _, _ = self.http_call(
                "POST", "/v1/chat/completions?realm=intl",
                body={"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer sk-key-free"},
            )
            self.assertEqual(st, 200)
            self.assertIn("workbuddy.ai", seen[0])

            # X-Realm: intl overrides cn_first
            seen.clear()
            st, _, _ = self.http_call(
                "POST", "/v1/chat/completions",
                body={"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer sk-key-free", "X-Realm": "intl"},
            )
            self.assertEqual(st, 200)
            self.assertIn("workbuddy.ai", seen[0])

    def test_reopen_stream_uses_account_realm_without_409(self):
        cn_acc = _make_account("cn-reopen-1", "cn")
        self.start_gateway(accounts=[cn_acc], realm="intl")
        wb_settings.set_cross_realm_mode(self.acc_dir, "merge")

        calls = []

        def fake_urlopen(req, timeout=120, proxy=""):
            calls.append(req.full_url)
            if len(calls) == 1:
                # Drops immediately before emitting any chunk -> triggers reopen_stream()
                return _StreamBytesResp([], fail_after=0)
            return _StreamBytesResp([
                b'data: {"id":"c1","choices":[{"delta":{"content":"reconnected"},"finish_reason":"stop"}]}\n',
                b'data: [DONE]\n',
            ])

        with mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen):
            st, _, raw = self.http_call(
                "POST", "/v1/chat/completions",
                body={"model": "deepseek-v4.1-flash", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
            )
        self.assertEqual(st, 200)
        self.assertEqual(len(calls), 2)
        self.assertIn("reconnected", raw.decode("utf-8"))

    def test_v1_models_merges_only_when_lb_active_and_realm_unbound(self):
        cn_acc = _make_account("cn-mod-1", "cn")
        intl_acc = _make_account("intl-mod-1", "intl")
        self.start_gateway(accounts=[cn_acc, intl_acc], realm="intl", api_key="k-master")
        wb_settings.set_api_keys(self.acc_dir, [
            {"id": "k_cn", "name": "CN Key", "key": "sk-cn-only", "realm": "cn", "enabled": True},
            {"id": "k_free", "name": "Free Key", "key": "sk-unbound", "realm": "", "enabled": True},
        ])

        def fake_fetch_models(realm=None):
            if realm == "cn":
                return [("deepseek-v4-pro", {"name": "DS Pro CN"}), ("shared-m", {"name": "Shared CN"})]
            return [("gpt-6-astra", {"name": "GPT 6"}), ("shared-m", {"name": "Shared Intl"})]

        with mock.patch.object(wb_proxy, "fetch_models", side_effect=fake_fetch_models), \
             mock.patch.object(wb_proxy.wb_modelsdev, "refresh_async"):
            # 1) off -> only CURRENT_REALM ("intl")
            wb_settings.set_cross_realm_mode(self.acc_dir, "off")
            st, _, raw = self.http_call("GET", "/v1/models", headers={"Authorization": "Bearer sk-unbound"})
            self.assertEqual(st, 200)
            ids_off = [m["id"] for m in json.loads(raw)["data"]]
            self.assertEqual(ids_off, ["gpt-6-astra", "shared-m"])

            # 2) merge + unbound -> merged and deduplicated
            wb_settings.set_cross_realm_mode(self.acc_dir, "merge")
            st, _, raw = self.http_call("GET", "/v1/models", headers={"Authorization": "Bearer sk-unbound"})
            self.assertEqual(st, 200)
            body = json.loads(raw)
            ids_merge = [m["id"] for m in body["data"]]
            self.assertEqual(set(ids_merge), {"gpt-6-astra", "deepseek-v4-pro", "shared-m"})
            self.assertEqual(len(ids_merge), 3)
            # In merge with CURRENT_REALM=intl, intl metadata wins for shared-m
            shared = next(m for m in body["data"] if m["id"] == "shared-m")
            self.assertEqual(shared["name"], "Shared Intl")

            # 3) cn_first + unbound -> cn metadata wins for shared-m
            wb_settings.set_cross_realm_mode(self.acc_dir, "cn_first")
            st, _, raw = self.http_call("GET", "/v1/models", headers={"Authorization": "Bearer sk-unbound"})
            shared_cn = next(m for m in json.loads(raw)["data"] if m["id"] == "shared-m")
            self.assertEqual(shared_cn["name"], "Shared CN")

            # 4) Key-bound realm or ?realm= or X-Realm -> single realm only
            st, _, raw = self.http_call("GET", "/v1/models", headers={"Authorization": "Bearer sk-cn-only"})
            self.assertEqual([m["id"] for m in json.loads(raw)["data"]], ["deepseek-v4-pro", "shared-m"])

            st, _, raw = self.http_call("GET", "/v1/models?realm=intl", headers={"Authorization": "Bearer sk-unbound"})
            self.assertEqual([m["id"] for m in json.loads(raw)["data"]], ["gpt-6-astra", "shared-m"])

            st, _, raw = self.http_call("GET", "/v1/models", headers={"Authorization": "Bearer sk-unbound", "X-Realm": "intl"})
            self.assertEqual([m["id"] for m in json.loads(raw)["data"]], ["gpt-6-astra", "shared-m"])

    def test_realm_fallback_locked_when_explicit_or_key_bound_realm(self):
        cn_acc = _make_account("cn-lock-1", "cn")
        intl_acc = _make_account("intl-lock-1", "intl")
        self.start_gateway(accounts=[cn_acc, intl_acc], realm="intl", api_key="master-secret")
        wb_settings.set_cross_realm_mode(self.acc_dir, "off")
        wb_settings.set_realm_fallback_enabled(self.acc_dir, True)
        wb_settings.set_api_keys(self.acc_dir, [
            {"id": "k_intl", "name": "Intl Locked", "key": "sk-intl-locked", "realm": "intl", "enabled": True},
            {"id": "k_free", "name": "Free Key", "key": "sk-free-key", "realm": "", "enabled": True},
        ])

        seen_urls = []

        def fake_urlopen(req, timeout=120, proxy=""):
            seen_urls.append(req.full_url)
            if "workbuddy.ai" in req.full_url:
                raise urllib.error.HTTPError(
                    req.full_url, 429, "Too Many Requests", hdrs={},
                    fp=io.BytesIO(b'{"code":6004,"msg":"limit"}'),
                )
            raise AssertionError(f"locked intl request must not fall back to cn: {req.full_url}")

        with mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen):
            # 1) Explicit ?realm=intl must NOT fall back to cn
            intl_acc.clear_error()
            seen_urls.clear()
            st1, _, _ = self.http_call(
                "POST", "/v1/chat/completions?realm=intl",
                body={"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer sk-free-key"},
            )
            self.assertEqual(st1, 429)
            self.assertTrue(all("workbuddy.ai" in u for u in seen_urls))

            # 2) Explicit X-Realm: intl must NOT fall back to cn
            intl_acc.clear_error()
            seen_urls.clear()
            st2, _, _ = self.http_call(
                "POST", "/v1/chat/completions",
                body={"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer sk-free-key", "X-Realm": "intl"},
            )
            self.assertEqual(st2, 429)
            self.assertTrue(all("workbuddy.ai" in u for u in seen_urls))

            # 3) Key-bound realm=intl must NOT fall back to cn
            intl_acc.clear_error()
            seen_urls.clear()
            st3, _, _ = self.http_call(
                "POST", "/v1/chat/completions",
                body={"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer sk-intl-locked"},
            )
            self.assertEqual(st3, 429)
            self.assertTrue(all("workbuddy.ai" in u for u in seen_urls))


# ===========================================================================
# R2: L2-1 Activity Fault Compensation & L2-2 International Region + Trial
# ===========================================================================

class TestPhase3CompensationAndRegion(_GatewayTestMixin, unittest.TestCase):
    def test_l2_1_paths_eligibility_and_already_claimed(self):
        self.assertEqual(wb_tasks.COMPENSATION_STATUS_PATH, "/billing/meter/compensation-status")
        self.assertEqual(wb_tasks.COMPENSATION_CLAIM_PATH, "/billing/meter/claim-compensation")
        self.assertEqual(wb_tasks.BILL_BASE, "https://www.codebuddy.cn")

        self.assertTrue(wb_tasks.compensation_already_claimed({"claimed": True}))
        self.assertTrue(wb_tasks.compensation_already_claimed({"claimed_at": "2026-12-01"}))
        self.assertTrue(wb_tasks.compensation_already_claimed({"claimed_text": "已领取"}))
        self.assertFalse(wb_tasks.compensation_already_claimed({"claimed": False, "claimed_at": "", "claimed_text": 0}))
        self.assertFalse(wb_tasks.compensation_already_claimed("unexpected"))

        intl_acc = _make_account("intl-c1", "intl")
        ent_acc = _make_account("ent-c1", "cn", enterpriseId="ent-999")
        api_acc = _make_account("apikey-c1", "cn", accessToken="ck_abc.secret123")

        with mock.patch.object(wb_accounts, "http_json", side_effect=AssertionError("must not call upstream")):
            for acc in (intl_acc, ent_acc, api_acc):
                st = wb_tasks.compensation_status(acc)
                self.assertTrue(st["ok"])
                self.assertTrue(st["skipped"])
                cl = wb_tasks.claim_compensation(acc)
                self.assertTrue(cl["ok"])
                self.assertEqual(cl["status"], "skipped")

    def test_l2_1_claim_flow_and_error_paths(self):
        acc = _make_account("cn-comp-1", "cn")

        # 1) status failure aborts without calling claim
        calls = []

        def status_fail(url, **kw):
            calls.append(url)
            raise RuntimeError("timeout")

        with mock.patch.object(wb_accounts, "http_json", side_effect=status_fail), \
             mock.patch.object(wb_activity, "record_attempt"):
            res = wb_tasks.claim_compensation(acc, check_status=True)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "failed")
        self.assertEqual(calls, ["https://www.codebuddy.cn/billing/meter/compensation-status"])

        # 2) claimed=True skips claim POST
        calls.clear()

        def status_claimed(url, **kw):
            calls.append(url)
            return {"code": 0, "data": {"claimed": True, "credit_num": 100}}

        with mock.patch.object(wb_accounts, "http_json", side_effect=status_claimed):
            res = wb_tasks.claim_compensation(acc, check_status=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "nothing")
        self.assertEqual(len(calls), 1)

        # 2b) active=False (ended campaign with historical credit_num) -> not claimable & skips claim POST
        calls.clear()

        def status_inactive(url, **kw):
            calls.append(url)
            return {
                "code": 0,
                "data": {
                    "claimed": False,
                    "active": False,
                    "credit_num": 500,
                    "validity_period": 1,
                    "end_time": "2026-10-22 23:59:59",
                },
            }

        with mock.patch.object(wb_accounts, "http_json", side_effect=status_inactive):
            st_inactive = wb_tasks.compensation_status(acc)
            res_inactive = wb_tasks.claim_compensation(acc, check_status=True)
        self.assertTrue(st_inactive["ok"])
        self.assertFalse(st_inactive["active"])
        self.assertFalse(st_inactive["claimable"])
        self.assertEqual(st_inactive["end_time"], "2026-10-22 23:59:59")
        self.assertIn("已结束", st_inactive["msg"])
        self.assertTrue(res_inactive["ok"])
        self.assertEqual(res_inactive["status"], "nothing")
        self.assertEqual(res_inactive["credit"], 0)
        self.assertIn("已结束", res_inactive["msg"])
        self.assertEqual(
            calls,
            [
                "https://www.codebuddy.cn/billing/meter/compensation-status",
                "https://www.codebuddy.cn/billing/meter/compensation-status",
            ],
        )

        # 3) unclaimed -> claim code==0 refreshes credits
        calls.clear()

        def claim_ok(url, **kw):
            calls.append(url)
            if url.endswith(wb_tasks.COMPENSATION_STATUS_PATH):
                return {"code": 0, "data": {"claimed": False, "credit_num": 200}}
            return {"code": 0, "data": {"credit": 200}}

        with mock.patch.object(wb_accounts, "http_json", side_effect=claim_ok), \
             mock.patch.object(acc, "fetch_credits") as mock_fetch, \
             mock.patch.object(wb_activity, "record_attempt") as mock_rec:
            res = wb_tasks.claim_compensation(acc, check_status=True, trigger="manual")
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "claimed")
        self.assertEqual(res["credit"], 200)
        self.assertEqual(calls, [
            "https://www.codebuddy.cn/billing/meter/compensation-status",
            "https://www.codebuddy.cn/billing/meter/claim-compensation",
        ])
        mock_fetch.assert_called_once()
        mock_rec.assert_called_once()

        # 4) non-zero business code in 200 JSON and in 4xx HTTPError -> status="nothing", ok=True
        def claim_biz_200(url, **kw):
            if url.endswith(wb_tasks.COMPENSATION_STATUS_PATH):
                return {"code": 0, "data": {"claimed": False}}
            return {"code": 10001, "msg": "already claimed"}

        with mock.patch.object(wb_accounts, "http_json", side_effect=claim_biz_200):
            res200 = wb_tasks.claim_compensation(acc, check_status=True)
        self.assertTrue(res200["ok"])
        self.assertEqual(res200["status"], "nothing")

        def claim_biz_4xx(url, **kw):
            if url.endswith(wb_tasks.COMPENSATION_STATUS_PATH):
                return {"code": 0, "data": {"claimed": False}}
            raise urllib.error.HTTPError(
                url, 400, "Bad Request", hdrs={},
                fp=io.BytesIO(b'{"code":14002,"msg":"no compensation"}'),
            )

        with mock.patch.object(wb_accounts, "http_json", side_effect=claim_biz_4xx):
            res4xx = wb_tasks.claim_compensation(acc, check_status=True)
        self.assertTrue(res4xx["ok"])
        self.assertEqual(res4xx["status"], "nothing")

        # 5) network error on claim -> status="failed"
        def claim_net_err(url, **kw):
            if url.endswith(wb_tasks.COMPENSATION_STATUS_PATH):
                return {"code": 0, "data": {"claimed": False}}
            raise ConnectionResetError("reset")

        with mock.patch.object(wb_accounts, "http_json", side_effect=claim_net_err), \
             mock.patch.object(wb_activity, "record_attempt"):
            res_net = wb_tasks.claim_compensation(acc, check_status=True)
        self.assertFalse(res_net["ok"])
        self.assertEqual(res_net["status"], "failed")

    def test_l2_1_scheduler_and_http_endpoints(self):
        cn_active = _make_account("cn-act-1", "cn", tasksEnabled=True)
        cn_skip = _make_account("cn-skip-1", "cn", skip_tasks=True)
        self.start_gateway(accounts=[cn_active, cn_skip], realm="cn")
        self.assertTrue(wb_settings.compensation_auto_claim(self.acc_dir))

        # Scheduler runs claim_compensation only for cn_active when compensation_auto_claim=True
        sched = wb_scheduler.Scheduler(self.pool)
        claimed_uids = []
        with mock.patch.object(cn_active, "can_checkin", return_value=False), \
             mock.patch.object(cn_active, "can_report_activity", return_value=False), \
             mock.patch.object(wb_tasks, "claim_compensation",
                               side_effect=lambda a, **kw: (claimed_uids.append(a.uid), {"ok": True, "status": "claimed", "credit": 50})[1]), \
             mock.patch.object(wb_tasks, "do_cat_travel", return_value={"action": "none"}), \
             mock.patch.object(wb_tasks, "do_buddy_open", return_value={"action": "none"}), \
             mock.patch.object(wb_tasks, "run_streak_bonus", return_value={"logs": []}), \
             mock.patch("time.sleep"):
            sched._run_cycle("test", force=True)
        self.assertEqual(claimed_uids, [cn_active.uid])

        # Disabled compensation_auto_claim -> scheduler skips it
        wb_settings.set_compensation_auto_claim(self.acc_dir, False)
        claimed_uids.clear()
        with mock.patch.object(cn_active, "can_checkin", return_value=False), \
             mock.patch.object(cn_active, "can_report_activity", return_value=False), \
             mock.patch.object(wb_tasks, "claim_compensation",
                               side_effect=lambda a, **kw: (claimed_uids.append(a.uid), {"ok": True, "status": "claimed", "credit": 50})[1]), \
             mock.patch.object(wb_tasks, "do_cat_travel", return_value={"action": "none"}), \
             mock.patch.object(wb_tasks, "do_buddy_open", return_value={"action": "none"}), \
             mock.patch.object(wb_tasks, "run_streak_bonus", return_value={"logs": []}), \
             mock.patch("time.sleep"):
            sched._run_cycle("test", force=True)
        self.assertEqual(claimed_uids, [])

        # HTTP GET /accounts/compensation (read-only) & POST /accounts/compensation/claim
        methods_called = []

        def http_fake(url, **kw):
            methods_called.append(url)
            if url.endswith(wb_tasks.COMPENSATION_STATUS_PATH):
                return {"code": 0, "data": {"claimed": False, "credit_num": 150, "title": "故障补偿"}}
            return {"code": 0, "data": {"credit": 150}}

        with mock.patch.object(wb_accounts, "http_json", side_effect=http_fake), \
             mock.patch.object(wb_accounts.Account, "fetch_credits", return_value={"ok": True}), \
             mock.patch.object(wb_activity, "record_attempt"):
            st, _, raw = self.http_call("GET", "/accounts/compensation", headers={"X-Panel-Token": self.panel_token})
            self.assertEqual(st, 200)
            self.assertTrue(all(u.endswith(wb_tasks.COMPENSATION_STATUS_PATH) for u in methods_called))
            self.assertEqual(len(json.loads(raw)["results"]), 2)

            methods_called.clear()
            st2, _, raw2 = self.http_call(
                "POST", "/accounts/compensation/claim",
                body={}, headers={"X-Panel-Token": self.panel_token},
            )
            self.assertEqual(st2, 200)
            body2 = json.loads(raw2)
            # Only cn_active (task_active=True) was claimed
            self.assertEqual(body2["summary"]["claimed"], 1)
            self.assertEqual(body2["summary"]["total_credit"], 150)
            self.assertEqual([r["uid"] for r in body2["results"]], [cn_active.uid])

    def test_l2_2_region_and_trial_functions_and_hooks(self):
        intl_acc = _make_account("intl-reg-1", "intl")
        cn_acc = _make_account("cn-reg-1", "cn")

        # fetch_countries: nested JSON string and dict
        nested_str = json.dumps({"data": {"list": [
            {"IOS2": "HK", "IOS3": "HKG", "Code": "852", "EnName": "Hong Kong", "Name": "中国香港"},
            {"IOS2": "US", "IOS3": "USA", "Code": "1", "EnName": "United States", "Name": "美国"},
        ]}})
        with mock.patch.object(wb_accounts, "http_json", return_value={"code": 0, "data": nested_str}):
            ok, lst, _ = wb_region.fetch_countries(intl_only=True)
            self.assertTrue(ok)
            self.assertEqual([c["IOS2"] for c in lst], ["HK"])

        dict_payload = {"list": [{"IOS2": "SG", "IOS3": "SGP", "Code": "65", "EnName": "Singapore", "Name": "新加坡"}]}
        with mock.patch.object(wb_accounts, "http_json", return_value={"code": 0, "data": dict_payload}):
            ok, lst, _ = wb_region.fetch_countries(intl_only=False)
            self.assertTrue(ok)
            self.assertEqual(lst[0]["Code"], "65")

        # detect_region
        area_str = json.dumps({"IOS2": "SG", "enName": "Singapore"})
        with mock.patch.object(wb_accounts, "http_json", return_value={"code": 0, "data": area_str}):
            det = wb_region.detect_region(intl_acc)
        self.assertTrue(det["ok"])
        self.assertEqual(det["ios2"], "SG")
        self.assertEqual(det["en_name"], "Singapore")

        # registration_status: 200 vs HTTP 500 "region required" (retries=1)
        self.assertTrue(wb_region.registration_status(cn_acc)["registered"])
        seen_retries = []

        def reg_500(url, **kw):
            seen_retries.append(kw.get("retries"))
            raise urllib.error.HTTPError(
                url, 500, "Internal Server Error", hdrs={},
                fp=io.BytesIO(b'{"code":500,"msg":"Region Required"}'),
            )

        with mock.patch.object(wb_accounts, "http_json", side_effect=reg_500):
            reg = wb_region.registration_status(intl_acc)
        self.assertEqual(seen_retries, [1])
        self.assertFalse(reg["registered"])
        self.assertTrue(reg["needs_region"])

        # submit_region sends distinct countryCode / countryFullName / countryName and re-verifies
        posted_bodies = []

        def submit_flow(url, data=None, **kw):
            if url.endswith(wb_region.GET_COUNTRY_CODE_PATH):
                return {"code": 0, "data": {"list": [
                    {"IOS2": "HK", "IOS3": "HKG", "Code": "852", "EnName": "Hong Kong", "Name": "中国香港"},
                ]}}
            if url.endswith(wb_region.LOGIN_ACCOUNT_PATH):
                posted_bodies.append(json.loads(data.decode("utf-8")))
                return {"code": 0}
            if wb_region.OVERSEAS_REGISTER_PATH in url:
                return {"code": 200, "msg": "ok"}
            return {"code": 0}

        with mock.patch.object(wb_accounts, "http_json", side_effect=submit_flow):
            sub = wb_region.submit_region(intl_acc, "HK")
        self.assertTrue(sub["ok"])
        self.assertTrue(sub["registered"])
        self.assertEqual(posted_bodies[0]["attributes"], {
            "countryCode": ["852"],
            "countryFullName": ["Hong Kong"],
            "countryName": ["HK"],
        })

        # claim_trial: code=0, 14051 in HTTP 200 JSON, 14051 in HTTP 4xx JSON, 14051 in HTTP 4xx text
        with mock.patch.object(wb_accounts, "http_json", return_value={"code": 0}):
            t0 = wb_region.claim_trial(intl_acc)
            self.assertEqual((t0["ok"], t0["already"]), (True, False))

        with mock.patch.object(wb_accounts, "http_json", return_value={"code": 14051, "msg": "already"}):
            t200 = wb_region.claim_trial(intl_acc)
            self.assertEqual((t200["ok"], t200["already"]), (True, True))

        def err_4xx_json(url, **kw):
            raise urllib.error.HTTPError(url, 400, "Bad", hdrs={}, fp=io.BytesIO(b'{"code":14051,"msg":"claimed"}'))

        with mock.patch.object(wb_accounts, "http_json", side_effect=err_4xx_json):
            t4j = wb_region.claim_trial(intl_acc)
            self.assertEqual((t4j["ok"], t4j["already"]), (True, True))

        def err_4xx_text(url, **kw):
            raise urllib.error.HTTPError(url, 400, "Bad", hdrs={}, fp=io.BytesIO(b"error code 14051 already claimed"))

        with mock.patch.object(wb_accounts, "http_json", side_effect=err_4xx_text):
            t4t = wb_region.claim_trial(intl_acc)
            self.assertEqual((t4t["ok"], t4t["already"]), (True, True))

        # complete_intl_onboarding: needs_region -> submit_region -> claim_trial
        with mock.patch.object(wb_region, "registration_status", return_value={"ok": False, "registered": False, "needs_region": True, "msg": "need"}), \
             mock.patch.object(wb_region, "submit_region", return_value={"ok": True, "registered": True, "needs_region": False, "region": "SG", "msg": "ok"}), \
             mock.patch.object(wb_region, "claim_trial", return_value={"ok": True, "already": False, "skipped": False, "msg": "ok"}) as mock_trial:
            onb = wb_region.complete_intl_onboarding(intl_acc, region_code="SG")
        self.assertTrue(onb["ok"])
        self.assertEqual(onb["region"], "SG")
        mock_trial.assert_called_once()

    def test_l2_2_login_hook_banned_skip_and_http_routes(self):
        intl_acc = _make_account("intl-http-1", "intl")
        self.start_gateway(accounts=[intl_acc], realm="intl")

        # start_login stores region and poll_login runs complete_intl_onboarding unless account_banned
        with mock.patch.object(wb_accounts, "http_json", return_value={"code": 0, "data": {"state": "st-reg-1", "authUrl": "https://example.com"}}):
            st, _, raw = self.http_call(
                "POST", "/accounts/login/start",
                body={"realm": "intl", "region": "sg"},
                headers={"X-Panel-Token": self.panel_token},
            )
        self.assertEqual(st, 200)
        self.assertEqual(self.pool.logins["st-reg-1"]["region"], "SG")

        new_tok = _fake_jwt("intl-new-1", iss="https://www.workbuddy.ai", exp=int(time.time()) + 3600)
        with mock.patch.object(wb_accounts, "http_json", return_value={"code": 0, "data": {"accessToken": new_tok}}), \
             mock.patch.object(wb_region, "complete_intl_onboarding", return_value={"ok": True, "registered": True}) as mock_onb:
            poll_res = self.pool.poll_login("st-reg-1")
        self.assertEqual(poll_res["status"], "ok")
        self.assertEqual(poll_res["regionStatus"]["ok"], True)
        self.assertEqual(mock_onb.call_args.kwargs.get("region_code"), "SG")

        # Banned existing account must NOT trigger onboarding on re-login
        banned_acc = self.pool.get("intl-new-1")
        banned_acc.note_restricted("banned")
        self.pool.logins["st-reg-ban"] = {
            "created": time.time(), "platform": "CLI", "realm": "intl",
            "proxy_slot": "", "proxy": "", "auto_slot": False, "expected_uid": "", "region": "HK",
        }
        with mock.patch.object(wb_accounts, "http_json", return_value={"code": 0, "data": {"accessToken": new_tok}}), \
             mock.patch.object(wb_region, "complete_intl_onboarding", side_effect=AssertionError("must skip when banned")):
            poll_ban = self.pool.poll_login("st-reg-ban")
        self.assertEqual(poll_ban["status"], "ok")
        self.assertNotIn("regionStatus", poll_ban)

        # HTTP routes: GET /accounts/region/info, POST /accounts/region/submit, POST /accounts/trial/claim
        with mock.patch.object(wb_region, "detect_region", return_value={"ok": True, "ios2": "HK", "en_name": "Hong Kong", "msg": "ok"}), \
             mock.patch.object(wb_region, "registration_status", return_value={"ok": True, "registered": True, "needs_region": False, "msg": "ok"}):
            st, _, raw = self.http_call(
                "GET", f"/accounts/region/info?uid={intl_acc.uid}",
                headers={"X-Panel-Token": self.panel_token},
            )
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)["detected"]["ios2"], "HK")

        with mock.patch.object(wb_region, "submit_region", return_value={"ok": True, "registered": True, "needs_region": False, "region": "HK", "msg": "ok"}), \
             mock.patch.object(wb_region, "claim_trial", return_value={"ok": True, "already": False, "skipped": False, "msg": "ok"}):
            st, _, raw = self.http_call(
                "POST", "/accounts/region/submit",
                body={"uid": intl_acc.uid, "region": "HK", "claim_trial": True},
                headers={"X-Panel-Token": self.panel_token},
            )
            self.assertEqual(st, 200)
            body = json.loads(raw)
            self.assertTrue(body["ok"])
            self.assertTrue(body["trial"]["ok"])

        with mock.patch.object(wb_region, "claim_trial", return_value={"ok": True, "already": True, "skipped": False, "msg": "idempotent"}):
            st, _, raw = self.http_call(
                "POST", "/accounts/trial/claim",
                body={"uid": intl_acc.uid},
                headers={"X-Panel-Token": self.panel_token},
            )
            self.assertEqual(st, 200)
            self.assertTrue(json.loads(raw)["already"])


# ===========================================================================
# R3: L2-3 Per-Account skip_tasks & L2-4 Opt-In Trace Tap
# ===========================================================================

class TestPhase3SkipTasksAndTraceTap(_GatewayTestMixin, unittest.TestCase):
    def test_l2_3_roundtrip_precedence_and_relogin_preservation(self):
        # Fail-safe precedence: skip_tasks=True overrides conflicting tasksEnabled=True
        acc_conflict = wb_accounts.Account({
            "uid": "u-conflict", "accessToken": _fake_jwt("u-conflict"), "realm": "cn",
            "tasksEnabled": True, "skip_tasks": True,
        })
        self.assertFalse(acc_conflict.tasks_enabled)
        self.assertTrue(acc_conflict.public()["skip_tasks"])
        self.assertFalse(acc_conflict.public()["tasksEnabled"])
        self.assertTrue(acc_conflict.to_dict()["skip_tasks"])
        self.assertFalse(acc_conflict.to_dict()["tasksEnabled"])

        acc_camel = wb_accounts.Account({
            "uid": "u-camel", "accessToken": _fake_jwt("u-camel"), "realm": "cn",
            "skipTasks": True,
        })
        self.assertFalse(acc_camel.tasks_enabled)

        imp = wb_accounts.normalise_import_row({
            "uid": "u-imp", "access_token": _fake_jwt("u-imp"),
            "tasksEnabled": True, "skip_tasks": True,
        })
        self.assertFalse(imp["tasksEnabled"])
        self.assertTrue(imp["skip_tasks"])

        with tempfile.TemporaryDirectory() as tmp:
            pool = wb_accounts.AccountPool(tmp)
            a1 = _make_account("u-keep", "cn", skip_tasks=True)
            pool.add(a1)
            self.assertFalse(pool.get("u-keep").tasks_enabled)

            # Re-login (no explicit tasksEnabled/skip_tasks in Account dict) preserves tasks_enabled=False
            a1_relogin = _make_account("u-keep", "cn")
            self.assertFalse(a1_relogin._tasks_enabled_explicit)
            pool.add(a1_relogin)
            self.assertFalse(pool.get("u-keep").tasks_enabled)

            # poll_login & import_desktop_credential do not call checkin when skip_tasks=True
            pool.logins["st-skip"] = {
                "created": time.time(), "platform": "CLI", "realm": "cn",
                "proxy_slot": "", "proxy": "", "auto_slot": False, "expected_uid": "",
            }
            tok = _fake_jwt("u-keep", iss="https://copilot.tencent.com", exp=int(time.time()) + 3600)
            with mock.patch.object(wb_accounts, "http_json", return_value={"code": 0, "data": {"accessToken": tok}}), \
                 mock.patch.object(wb_accounts.Account, "checkin", side_effect=AssertionError("must not checkin")):
                res = pool.poll_login("st-skip")
            self.assertEqual(res["status"], "ok")

            cred_path = os.path.join(tmp, "desktop.info")
            with open(cred_path, "w", encoding="utf-8") as fh:
                json.dump({"auth": {"accessToken": tok, "domain": "copilot.tencent.com"}, "account": {"uid": "u-keep"}}, fh)
            with mock.patch.object(wb_accounts.Account, "checkin", side_effect=AssertionError("must not checkin")):
                imported = pool.import_desktop_credential(path=cred_path, realm="cn")
            self.assertFalse(imported.tasks_enabled)

    def test_l2_3_scheduler_keepalive_forwarding_and_batch_endpoints(self):
        expiring_soon = int(time.time()) + 3600
        cn_skip = _make_account("cn-skip-sched", "cn", skip_tasks=True,
                                accessToken=_fake_jwt("cn-skip-sched", "https://copilot.tencent.com", expiring_soon),
                                expiresAt=expiring_soon)
        intl_skip = _make_account("intl-skip-sched", "intl", skip_tasks=True)
        self.start_gateway(accounts=[cn_skip, intl_skip], realm="cn")

        # Forwarding unaffected: ready() is True and unavailable_reason() is ""
        self.assertTrue(cn_skip.ready())
        self.assertEqual(cn_skip.unavailable_reason(), "")
        self.assertFalse(cn_skip.task_active())

        # Scheduler runs keepalive refresh on skip_tasks=True accounts, but skips ALL growth/daily tasks
        sched = wb_scheduler.Scheduler(self.pool)
        refreshed = []
        with mock.patch.object(wb_accounts.Account, "refresh",
                               side_effect=lambda self_acc=None: (refreshed.append(True), True)[1]) if False else \
             mock.patch.object(cn_skip, "refresh", side_effect=lambda: (refreshed.append(cn_skip.uid), True)[1]), \
             mock.patch.object(intl_skip, "refresh", return_value=True), \
             mock.patch.object(cn_skip, "checkin", side_effect=AssertionError("checkin skipped")), \
             mock.patch.object(cn_skip, "report_activity", side_effect=AssertionError("activity skipped")), \
             mock.patch.object(wb_tasks, "claim_compensation", side_effect=AssertionError("comp skipped")), \
             mock.patch.object(wb_tasks, "do_cat_travel", side_effect=AssertionError("travel skipped")), \
             mock.patch.object(wb_tasks, "do_buddy_open", side_effect=AssertionError("buddy skipped")), \
             mock.patch.object(wb_tasks, "run_streak_bonus", side_effect=AssertionError("streak skipped")), \
             mock.patch.object(wb_tasks, "run_night_growth", side_effect=AssertionError("night skipped")), \
             mock.patch.object(intl_skip, "daily_chat", side_effect=AssertionError("daily_chat skipped")), \
             mock.patch("time.sleep"):
            sched._run_cycle("test-skip", force=True)
        self.assertEqual(refreshed, [cn_skip.uid])

        # set_tasks_enabled_many / set_all_tasks_enabled never alter account.enabled
        cn_skip.enabled = True
        intl_skip.enabled = False
        self.pool.set_tasks_enabled_many([cn_skip.uid, intl_skip.uid], True)
        self.assertTrue(cn_skip.enabled)
        self.assertFalse(intl_skip.enabled)
        self.assertTrue(cn_skip.tasks_enabled)
        self.assertTrue(intl_skip.tasks_enabled)

        self.pool.set_all_tasks_enabled(False)
        self.assertTrue(cn_skip.enabled)
        self.assertFalse(intl_skip.enabled)

        # HTTP POST /accounts/set & /accounts/set-all accept skip_tasks
        st, _, raw = self.http_call(
            "POST", "/accounts/set",
            body={"uid": cn_skip.uid, "skip_tasks": False},
            headers={"X-Panel-Token": self.panel_token},
        )
        self.assertEqual(st, 200)
        self.assertFalse(json.loads(raw)["account"]["skip_tasks"])
        self.assertTrue(cn_skip.enabled)

        st, _, raw = self.http_call(
            "POST", "/accounts/set-all",
            body={"uids": [cn_skip.uid, intl_skip.uid], "skip_tasks": True},
            headers={"X-Panel-Token": self.panel_token},
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["changed"], 2)
        self.assertFalse(cn_skip.tasks_enabled)
        self.assertTrue(cn_skip.enabled)
        self.assertFalse(intl_skip.enabled)

    def test_l2_4_tap_off_zero_overhead_and_no_db_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            acc_dir = os.path.join(tmp, "accounts")
            usage_dir = os.path.join(tmp, "usage")
            os.makedirs(acc_dir, exist_ok=True)
            os.makedirs(usage_dir, exist_ok=True)
            wb_settings._load_cache["key"] = None
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("WB_TAP_ENABLED", None)
                wb_tap.configure(accounts_dir=acc_dir, usage_dir=usage_dir)
                self.assertFalse(wb_tap.is_enabled(acc_dir))

                body = {"model": "m1", "messages": [{"role": "user", "content": "hi"}]}
                self.assertIs(wb_tap.snapshot(body, accounts_dir=acc_dir), body)

                rs = wb_tap.RawStream(accounts_dir=acc_dir)
                rs.feed("data: hello\n")
                self.assertEqual(rs.text(), "")

                tid = wb_tap.capture(body=body, accounts_dir=acc_dir, usage_dir=usage_dir)
                self.assertIsNone(tid)

                st = wb_tap.stats(usage_dir=usage_dir)
                self.assertEqual(st["sessions"], 0)
                self.assertEqual(st["turns"], 0)
                self.assertFalse(os.path.exists(wb_tap.db_path(usage_dir)))
            wb_tap.configure(accounts_dir=None, usage_dir=None)

    def test_l2_4_tap_redaction_dual_view_prune_diff_export_and_wal_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            acc_dir = os.path.join(tmp, "accounts")
            usage_dir = os.path.join(tmp, "usage")
            os.makedirs(acc_dir, exist_ok=True)
            os.makedirs(usage_dir, exist_ok=True)
            wb_settings._load_cache["key"] = None
            wb_tap.configure(accounts_dir=acc_dir, usage_dir=usage_dir)
            wb_tap.save_config(acc_dir, {"enabled": True, "max_body": 65536, "retention_days": 7, "max_sessions": 3})

            # Redaction helpers
            self.assertEqual(
                wb_tap.redact_path("/v1/chat/completions?api_key=sk-1234567890abcdef&realm=intl&TOKEN=secret123"),
                "/v1/chat/completions?api_key=***&realm=intl&TOKEN=***",
            )
            rh = wb_tap.redact_headers({
                "Authorization": "Bearer supersecrettoken1234",
                "Cookie": "session=abcdef1234567890",
                "X-API-Key": "ck_mykeyid.mysecretvalue",
                "User-Agent": "claude-code/1.0",
            })
            self.assertNotIn("supersecrettoken1234", rh["Authorization"])
            self.assertNotIn("abcdef1234567890", rh["Cookie"])
            self.assertNotIn("mysecretvalue", rh["X-API-Key"])
            self.assertEqual(rh["User-Agent"], "claude-code/1.0")

            jwt_val = _fake_jwt("u99", exp=1999999999)
            dirty_obj = {
                "accessToken": "tok-1234567890abcdef",
                "refreshToken": "rt-1234567890abcdef",
                "messages": [{"role": "user", "content": (
                    f"key1=sk-abcdef123456 key2=ck_id1.secret999 key3=pt_id2.secret888 "
                    f"aws=AKIAIOSFODNN7EXAMPLE jwt={jwt_val} auth=Bearer tok9876543210"
                )}],
            }
            clean_obj = wb_tap.scrub_obj(dirty_obj)
            serialized = json.dumps(clean_obj)
            for secret in ("1234567890abcdef", "sk-abcdef123456", "ck_id1.secret999",
                           "pt_id2.secret888", "AKIAIOSFODNN7EXAMPLE", jwt_val, "tok9876543210"):
                self.assertNotIn(secret, serialized)

            # Capture with dual view (client body vs gateway upstream_body) + SSE RawStream + Anthropic client view
            rs = wb_tap.RawStream(on=True)
            rs.feed('data: {"choices":[{"delta":{"reasoning_content":"think ","content":"hello"}}]}\n\n')
            rs.feed('data: {"choices":[{"delta":{"content":" world"},"finish_reason":"stop"}]}\n\n')
            rs.feed("data: [DONE]\n\n")

            now_ts = int(time.time())
            client_b = {"model": "sonnet", "system": "Be helpful <script>alert(1)</script>",
                        "messages": [{"role": "user", "content": "hi sk-secret123456"}]}
            upstream_b = {"model": "claude-sonnet-4", "messages": [
                {"role": "system", "content": "Be helpful <script>alert(1)</script>"},
                {"role": "user", "content": "hi sk-secret123456"},
            ], "temperature": 0.2}
            t1 = wb_tap.capture(
                body=client_b,
                upstream_body=upstream_b,
                headers={"Authorization": "Bearer sk-clientsecret12345"},
                upstream_headers={"Authorization": "Bearer upstreamsecret12345"},
                ua="claude-code/1.2",
                path="/v1/messages?key=sk-querysecret1234",
                protocol="anthropic",
                text=rs.text(),
                client_response={"id": "msg_1", "content": [{"type": "text", "text": "hello world"}], "stop_reason": "end_turn"},
                usage={"input_tokens": 12, "output_tokens": 4},
                account_uid="acc-1",
                realm="intl",
                now=now_ts,
            )
            self.assertIsNotNone(t1)
            turn1 = wb_tap.get_turn(t1, usage_dir=usage_dir)
            self.assertNotIn("sk-clientsecret12345", turn1["request_text"])
            self.assertNotIn("upstreamsecret12345", turn1["request_text"])
            self.assertNotIn("sk-secret123456", turn1["request_text"])
            self.assertNotIn("sk-querysecret1234", turn1["path"])
            self.assertEqual(turn1["request"]["body"]["model"], "sonnet")
            self.assertEqual(turn1["request"]["upstream_body"]["model"], "claude-sonnet-4")
            self.assertEqual(turn1["recon"]["content"], "hello world")
            self.assertEqual(turn1["recon"]["reasoning"], "think ")
            self.assertEqual(turn1["client_recon"]["content"], "hello world")

            # Second turn in same session for structural diff
            t2 = wb_tap.capture(
                body={"model": "sonnet", "system": "Be helpful <script>alert(1)</script>",
                      "messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello world"}, {"role": "user", "content": "next"}]},
                upstream_body={"model": "claude-sonnet-4", "messages": [
                    {"role": "system", "content": "Be helpful <script>alert(1)</script>"},
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "hello world"},
                    {"role": "user", "content": "next"},
                ], "temperature": 0.7, "tools": [{"type": "function", "function": {"name": "search", "parameters": {}}}]},
                protocol="anthropic",
                payload={"choices": [{"message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}]},
                now=now_ts + 5,
            )
            d = wb_tap.diff(t1, t2, usage_dir=usage_dir)
            self.assertFalse(d["from_digest"])
            self.assertEqual(d["summary"]["added"], 2)
            self.assertEqual(d["tools"]["added"], ["search"])
            self.assertTrue(any(p["key"] == "temperature" for p in d["params"]))

            # HTML export: script-free & escaped
            html_out = wb_tap.export_html(turn1["session_id"], usage_dir=usage_dir)
            self.assertNotIn("<script>", html_out)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_out)

            # Truncation + digest fallback diff
            wb_tap.save_config(acc_dir, {"enabled": True, "max_body": 4096})
            big_msg = "x" * 10000
            t3 = wb_tap.capture(
                body={"model": "gpt-6-astra", "messages": [{"role": "user", "content": big_msg}]},
                payload={"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]},
                now=now_ts + 10,
            )
            t4 = wb_tap.capture(
                body={"model": "gpt-6-astra", "messages": [{"role": "user", "content": big_msg}, {"role": "user", "content": "more"}]},
                payload={"choices": [{"message": {"role": "assistant", "content": "ok2"}, "finish_reason": "stop"}]},
                now=now_ts + 11,
            )
            self.assertTrue(wb_tap.get_turn(t3, usage_dir=usage_dir)["truncated"])
            d_trunc = wb_tap.diff(t3, t4, usage_dir=usage_dir)
            self.assertTrue(d_trunc["from_digest"])
            self.assertEqual(d_trunc["summary"]["added"], 1)

            # Prune by retention_days & max_sessions
            wb_tap.capture(
                body={"model": "old-m", "messages": [{"role": "user", "content": "ancient"}]},
                payload={"choices": [{"message": {"role": "assistant", "content": "old"}, "finish_reason": "stop"}]},
                now=now_ts - 10 * 86400,
            )
            pruned = wb_tap.prune(accounts_dir=acc_dir, usage_dir=usage_dir, retention_days=7, max_sessions=1, now=now_ts + 20)
            self.assertGreaterEqual(pruned["turns"], 1)
            self.assertEqual(wb_tap.stats(usage_dir=usage_dir)["sessions"], 1)

            # SQLite WAL -> DELETE fallback
            real_connect = sqlite3.connect

            class _WalFallbackConn:
                def __init__(self, inner):
                    self._inner = inner

                def execute(self, sql, *args):
                    if "journal_mode=WAL" in sql:
                        raise sqlite3.OperationalError("WAL unsupported")
                    return self._inner.execute(sql, *args)

                def __getattr__(self, name):
                    return getattr(self._inner, name)

            with mock.patch("wb_tap.sqlite3.connect", side_effect=lambda *a, **kw: _WalFallbackConn(real_connect(*a, **kw))):
                conn = wb_tap._connect(usage_dir=usage_dir, create=True)
                try:
                    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                    self.assertEqual(mode.lower(), "delete")
                finally:
                    conn.close()
            wb_tap.configure(accounts_dir=None, usage_dir=None)

    def test_l2_4_tap_http_routes(self):
        self.start_gateway()
        auth = {"X-Panel-Token": self.panel_token}

        # Enable tap via POST /tap/config
        st, _, raw = self.http_call("POST", "/tap/config", body={"enabled": True, "max_body": 8192}, headers=auth)
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["config"]["enabled"])

        t1 = wb_tap.capture(
            body={"model": "m1", "messages": [{"role": "user", "content": "one"}]},
            payload={"choices": [{"message": {"role": "assistant", "content": "a1"}, "finish_reason": "stop"}]},
            accounts_dir=self.acc_dir, usage_dir=self.usage_dir,
        )
        t2 = wb_tap.capture(
            body={"model": "m1", "messages": [{"role": "user", "content": "one"}, {"role": "assistant", "content": "a1"}, {"role": "user", "content": "two"}]},
            payload={"choices": [{"message": {"role": "assistant", "content": "a2"}, "finish_reason": "stop"}]},
            accounts_dir=self.acc_dir, usage_dir=self.usage_dir,
        )

        st, _, raw = self.http_call("GET", "/tap/sessions", headers=auth)
        self.assertEqual(st, 200)
        sid = json.loads(raw)["items"][0]["id"]

        st, _, raw = self.http_call("GET", f"/tap/sessions/{sid}", headers=auth)
        self.assertEqual(st, 200)
        self.assertEqual(len(json.loads(raw)["items"]), 2)

        st, hdrs, raw = self.http_call("GET", f"/tap/sessions/{sid}/export", headers=auth)
        self.assertEqual(st, 200)
        self.assertIn("attachment", hdrs.get("content-disposition", ""))
        self.assertEqual(hdrs.get("cache-control"), "no-store")
        self.assertNotIn(b"<script>", raw)

        st, _, _ = self.http_call("GET", "/tap/sessions/abc", headers=auth)
        self.assertEqual(st, 400)
        st, _, _ = self.http_call("GET", "/tap/turns/abc", headers=auth)
        self.assertEqual(st, 400)
        st, _, raw = self.http_call("GET", f"/tap/turns/{t1}", headers=auth)
        self.assertEqual(st, 200)
        st, _, raw = self.http_call("GET", f"/tap/diff?before={t1}&after={t2}", headers=auth)
        self.assertEqual(st, 200)

        # DELETE /tap/sessions/abc -> 400; DELETE /tap/sessions/<id> -> 200; OPTIONS advertises DELETE on CORS routes
        st_opt, hdrs_opt, _ = self.http_call("OPTIONS", "/v1/chat/completions", headers=auth)
        self.assertEqual(st_opt, 204)
        self.assertIn("DELETE", hdrs_opt.get("access-control-allow-methods", ""))
        st, _, _ = self.http_call("DELETE", "/tap/sessions/abc", headers=auth)
        self.assertEqual(st, 400)
        st, _, raw = self.http_call("DELETE", f"/tap/sessions/{sid}", headers=auth)
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["deleted"])

        # Re-create and test POST /tap/sessions/<id>/delete, /tap/prune, /tap/clear
        t3 = wb_tap.capture(
            body={"model": "m2", "messages": [{"role": "user", "content": "three"}]},
            payload={"choices": [{"message": {"role": "assistant", "content": "a3"}, "finish_reason": "stop"}]},
            accounts_dir=self.acc_dir, usage_dir=self.usage_dir,
        )
        sid2 = wb_tap.get_turn(t3, usage_dir=self.usage_dir)["session_id"]
        st, _, _ = self.http_call("POST", f"/tap/sessions/{sid2}/delete", body={}, headers=auth)
        self.assertEqual(st, 200)
        st, _, _ = self.http_call("POST", "/tap/prune", body={}, headers=auth)
        self.assertEqual(st, 200)
        st, _, _ = self.http_call("POST", "/tap/clear", body={}, headers=auth)
        self.assertEqual(st, 200)

    def test_l2_4_tap_session_first_user_redacts_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            acc_dir = os.path.join(tmp, "accounts")
            usage_dir = os.path.join(tmp, "usage")
            os.makedirs(acc_dir, exist_ok=True)
            os.makedirs(usage_dir, exist_ok=True)
            wb_settings._load_cache["key"] = None
            wb_tap.configure(accounts_dir=acc_dir, usage_dir=usage_dir)
            try:
                wb_tap.save_config(acc_dir, {"enabled": True})
                sk_tok = "sk-sessionleaksecret12345"
                akia_tok = "AKIAIOSFODNN7EXAMPLE"
                tid = wb_tap.capture(
                    body={"model": "m1", "messages": [{"role": "user", "content": f"key={sk_tok} aws={akia_tok}"}]},
                    payload={"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]},
                    accounts_dir=acc_dir,
                    usage_dir=usage_dir,
                )
                self.assertIsNotNone(tid)
                turn = wb_tap.get_turn(tid, usage_dir=usage_dir)
                sess = wb_tap.get_session(turn["session_id"], usage_dir=usage_dir)
                listed = wb_tap.list_sessions(usage_dir=usage_dir)["items"][0]
                for field_val in (sess["first_user"], listed["first_user"]):
                    self.assertNotIn(sk_tok, field_val)
                    self.assertNotIn(akia_tok, field_val)
            finally:
                wb_tap.configure(accounts_dir=None, usage_dir=None)

    def test_l2_4_tap_end_to_end_chat_completions_dual_view_and_off_zero_overhead(self):
        intl_acc = _make_account("intl-tap-e2e", "intl")
        self.start_gateway(accounts=[intl_acc], realm="intl")
        wb_settings.set_model_aliases(self.acc_dir, {"my-alias": "deepseek-v4.1-flash"})
        wb_settings.set_model_aliases_enabled(self.acc_dir, True)
        auth = {"X-Panel-Token": self.panel_token}

        def fake_urlopen(req, timeout=120, proxy=""):
            return _DummyResp({
                "id": "c-tap",
                "choices": [{"message": {"role": "assistant", "content": "tap e2e reply"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12},
            })

        # 1) Trace Tap OFF: request succeeds, tap.sqlite3 is NOT created, no snapshot deepcopy
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WB_TAP_ENABLED", None)
            self.assertFalse(wb_tap.is_enabled(self.acc_dir))
            with mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen), \
                 mock.patch("copy.deepcopy", side_effect=AssertionError("must not deepcopy when tap OFF")):
                st_off, _, _ = self.http_call(
                    "POST", "/v1/chat/completions",
                    body={"model": "my-alias", "messages": [{"role": "user", "content": "hello tap off"}]},
                )
            self.assertEqual(st_off, 200)
            self.assertFalse(os.path.exists(wb_tap.db_path(self.usage_dir)))

        # 2) Enable Trace Tap -> capture pre-alias client body AND true outbound attempt_body (-sg)
        st_cfg, _, _ = self.http_call("POST", "/tap/config", body={"enabled": True}, headers=auth)
        self.assertEqual(st_cfg, 200)

        with mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen):
            st_on, _, raw_on = self.http_call(
                "POST", "/v1/chat/completions",
                body={"model": "my-alias", "messages": [{"role": "user", "content": "hello tap on"}]},
            )
        self.assertEqual(st_on, 200)
        self.assertEqual(json.loads(raw_on)["choices"][0]["message"]["content"], "tap e2e reply")

        st_sess, _, raw_sess = self.http_call("GET", "/tap/sessions", headers=auth)
        self.assertEqual(st_sess, 200)
        sid = json.loads(raw_sess)["items"][0]["id"]
        st_detail, _, raw_detail = self.http_call("GET", f"/tap/sessions/{sid}", headers=auth)
        self.assertEqual(st_detail, 200)
        tid = json.loads(raw_detail)["items"][0]["id"]

        st_turn, _, raw_turn = self.http_call("GET", f"/tap/turns/{tid}", headers=auth)
        self.assertEqual(st_turn, 200)
        turn = json.loads(raw_turn)
        self.assertEqual(turn["request"]["body"]["model"], "my-alias")
        self.assertEqual(turn["request"]["upstream_body"]["model"], "deepseek-v4.1-flash-sg")
        self.assertEqual(turn["mapped_model"], "deepseek-v4.1-flash-sg")
        self.assertEqual(turn["recon"]["content"], "tap e2e reply")


# ===========================================================================
# R4: P2 Governance & Operational Improvements
# ===========================================================================

class TestPhase3P2Governance(_GatewayTestMixin, unittest.TestCase):
    def test_r4_1_usage_rotation_compression_cleanup_concurrency_and_folds(self):
        self.start_gateway(accounts=[_make_account("u-gov", "cn")], realm="cn")
        now = time.time()

        # Age-based should_rotate
        old_ts = now - 10 * 86400
        wb_usage_io.append_line(self.usage_log, json.dumps({"at": old_ts, "model": "m", "account": "u-gov", "total_tokens": 100}))
        self.assertTrue(wb_usage_gov.should_rotate(self.usage_log, max_mb=32, max_days=7, now=now))
        self.assertFalse(wb_usage_gov.should_rotate(self.usage_log, max_mb=32, max_days=0, now=now))

        # Size-based rotation + archive creation
        res = wb_usage_gov.rotate_usage_log(self.usage_dir, max_mb=0, max_days=7, keep_days=30, force=True, now=now - 3600)
        self.assertTrue(res["rotated"])
        self.assertTrue(os.path.isfile(res["archive"]))
        with gzip.open(res["archive"], "rb") as gz:
            self.assertIn(b"u-gov", gz.read())

        # Create expired archive and verify cleanup_archives
        old_arch = os.path.join(wb_usage_gov.archive_dir(self.usage_dir), "usage-20200101-000000.jsonl.gz")
        with gzip.open(old_arch, "wb") as gz:
            gz.write(b"{}\n")
        old_mtime = now - 60 * 86400
        os.utime(old_arch, (old_mtime, old_mtime))
        removed = wb_usage_gov.cleanup_archives(self.usage_dir, keep_days=30, now=now)
        self.assertEqual(removed, 1)
        self.assertFalse(os.path.exists(old_arch))

        # Concurrent append_line + rotate_usage_log preserves all lines
        wb_usage_io.append_line(self.usage_log, json.dumps({"at": now, "model": "m", "account": "u-gov", "seq": -1}))
        errors = []
        written_seqs = []
        lock = threading.Lock()

        def writer(start_seq):
            try:
                for i in range(40):
                    seq = start_seq + i
                    n = wb_usage_io.append_line(
                        self.usage_log,
                        json.dumps({"at": now, "model": "m", "account": "u-gov", "total_tokens": 10, "credit": 1.0, "seq": seq}),
                    )
                    if n:
                        with lock:
                            written_seqs.append(seq)
            except Exception as exc:
                errors.append(exc)

        def rotator():
            try:
                for k in range(3):
                    wb_usage_gov.rotate_usage_log(self.usage_dir, force=True, now=now + k + 1)
                    time.sleep(0.01)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(w * 100,)) for w in range(3)]
        threads.append(threading.Thread(target=rotator))
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

        # Count all lines across retained archives + active usage.jsonl
        found_seqs = set()
        for seg in wb_usage_gov.list_archive_segments(self.usage_dir):
            with wb_usage_gov.open_usage_binary(seg) as fh:
                for line in fh:
                    row = json.loads(line)
                    if "seq" in row:
                        found_seqs.add(row["seq"])
        if os.path.exists(self.usage_log):
            with open(self.usage_log, "rb") as fh:
                for line in fh:
                    if line.strip():
                        row = json.loads(line)
                        if "seq" in row:
                            found_seqs.add(row["seq"])
        self.assertEqual(set(written_seqs), found_seqs - {-1})

        # Intraday rotation: daily_usage_stats & recent_usage retain today's counts across archives + active
        with wb_proxy._daily_usage_lock:
            wb_proxy._daily_usage.update({"day": "", "totals": None, "offset": 0, "at": 0.0, "archive_sig": ()})
        daily = wb_proxy.daily_usage_stats(ttl=0)
        self.assertEqual(daily["tokens"]["u-gov"], len(written_seqs) * 10)
        recent = wb_proxy.recent_usage(limit=500)
        self.assertGreaterEqual(len(recent["rows"]), len(written_seqs))

        # HTTP GET /usage/governance & POST /usage/rotate
        st, _, raw = self.http_call("GET", "/usage/governance", headers={"X-Panel-Token": self.panel_token})
        self.assertEqual(st, 200)
        gov = json.loads(raw)
        self.assertGreaterEqual(gov["archive_count"], 1)

        wb_usage_io.append_line(self.usage_log, json.dumps({"at": now, "model": "m", "account": "u-gov", "total_tokens": 5}))
        st, _, raw = self.http_call("POST", "/usage/rotate", body={"force": True}, headers={"X-Panel-Token": self.panel_token})
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["rotation"]["rotated"])

    def test_r4_1_daily_usage_stats_intraday_rotation_no_double_count(self):
        self.start_gateway(accounts=[_make_account("u-daily", "cn")], realm="cn")
        now = time.time()
        wb_usage_io.append_line(
            self.usage_log,
            json.dumps({"at": now, "model": "m", "account": "u-daily", "total_tokens": 500, "credit": 2.5}),
        )
        with wb_proxy._daily_usage_lock:
            wb_proxy._daily_usage.update({
                "day": "", "totals": None, "credits": {}, "models": {}, "keytokens": {},
                "offset": 0, "key": None, "tail": None, "at": 0.0, "archive_sig": (),
            })
        s1 = wb_proxy.daily_usage_stats(ttl=0)
        self.assertEqual(s1["tokens"].get("u-daily"), 500)
        rot = wb_usage_gov.rotate_usage_log(self.usage_dir, force=True, now=now)
        self.assertTrue(rot["rotated"])
        s2 = wb_proxy.daily_usage_stats(ttl=0)
        s3 = wb_proxy.daily_usage_stats(ttl=0)
        self.assertEqual(s2["tokens"].get("u-daily"), 500)
        self.assertEqual(s3["tokens"].get("u-daily"), 500)
        self.assertAlmostEqual(s3["credits"].get("u-daily"), 2.5)

    def test_r4_2_cost_ledger_and_idle_weight_fairness(self):
        ledger = wb_cost_ledger.CostLedger()
        now = 1_800_000_000.0

        # Tiny probes (<50 tokens with 0 credit) & is_probe=True are ignored
        self.assertFalse(ledger.record("u1", "m1", 0.0, total_tokens=12, now=now))
        self.assertFalse(ledger.record("u1", "m1", 2.0, total_tokens=500, is_probe=True, now=now))
        self.assertIsNone(ledger.avg_credit("u1", "m1", now=now))
        self.assertEqual(ledger.cost_weight("u1", "m1", now=now), 1.0)

        # Single zero-credit sample >=50 tokens does NOT trigger free tier (requires >=2)
        self.assertTrue(ledger.record("u1", "m1", 0.0, total_tokens=100, now=now))
        self.assertEqual(ledger.cost_weight("u1", "m1", now=now), 1.0)
        self.assertTrue(ledger.record("u1", "m1", 0.0, total_tokens=200, now=now + 1))
        self.assertEqual(ledger.cost_weight("u1", "m1", now=now + 1), 4.0)

        # Average credit per request (total_credit / count), NOT credit / total_tokens
        ledger.record("u2", "m1", 2.0, total_tokens=1000, now=now)
        ledger.record("u2", "m1", 4.0, total_tokens=10000, now=now + 1)
        self.assertAlmostEqual(ledger.avg_credit("u2", "m1", now=now + 2), 3.0)
        self.assertAlmostEqual(ledger.cost_weight("u2", "m1", now=now + 2), 2.0 / 4.0)

        # TTL expiration clears stale samples
        self.assertIsNone(ledger.avg_credit("u2", "m1", now=now + wb_cost_ledger.COST_LEDGER_TTL_SECONDS + 10))

        # idle_bonus math
        started = 1000.0
        self.assertEqual(wb_cost_ledger.idle_bonus(0.0, started, 1000.0, 1000.0, 0.5, 5.0), 0.0)
        self.assertAlmostEqual(wb_cost_ledger.idle_bonus(1000.0, started, 1000.0, 1000.0 + 7200.0, 0.5, 5.0), 1.0)
        self.assertAlmostEqual(wb_cost_ledger.idle_bonus(1000.0, started, 1000.0, 1000.0 + 100 * 3600.0, 0.5, 5.0), 5.0)
        self.assertEqual(wb_cost_ledger.idle_bonus(1000.0, started, 1000.0, 1000.0 + 7200.0, 0.0, 5.0), 0.0)

        # AccountPool.pick() integrates CostLedger + idle_bonus without tuple-indexing bug on str UIDs
        with tempfile.TemporaryDirectory() as tmp:
            pool = wb_accounts.AccountPool(tmp)
            a_busy = _make_account("uid-busy", "cn")
            a_idle = _make_account("uid-idle", "cn")
            pool.add(a_busy)
            pool.add(a_idle)
            now_real = time.time()
            a_busy.last_used_at = now_real - 10.0
            a_idle.last_used_at = now_real - 8 * 3600.0
            pool.apply_fairness_settings(cost_enabled=True, per_hour=1.0, max_bonus=5.0)
            picks = [pool.pick(realm="cn", model="m1").uid for _ in range(10)]
            self.assertIn("uid-idle", picks)
            self.assertIn("uid-busy", picks)

    def test_r4_3_socks5_vs_socks5h_dns_auth_sni_and_tls_route(self):
        # _split_proxy and normalize_proxy_url
        self.assertEqual(wb_settings.normalize_proxy_url("socks5h://10.0.0.1:1080:u1:p1"), "socks5h://u1:p1@10.0.0.1:1080")
        info5 = wb_upstream_pool._split_proxy("socks5://user%40a:p%3Ass@127.0.0.1:1080")
        self.assertEqual(info5, {"scheme": "socks5", "user": "user@a", "password": "p:ss", "host": "127.0.0.1", "port": "1080"})
        self.assertTrue(wb_upstream_pool.is_socks_proxy("socks5h://127.0.0.1:1080"))

        # _socks5_connect: socks5:// (remote_dns=False) resolves locally (ATYP 0x01) + RFC 1929 auth (0x02)
        sent_packets = []

        class _FakeSock:
            def __init__(self, responses):
                self._buf = bytearray(b"".join(responses))
                self.closed = False

            def sendall(self, data):
                sent_packets.append(data)

            def recv(self, n):
                chunk = bytes(self._buf[:n])
                del self._buf[:n]
                return chunk

            def close(self):
                self.closed = True

            def setsockopt(self, *a):
                pass

        # 1) socks5:// -> calls getaddrinfo, sends ATYP 0x01 with 93.184.216.34, sends RFC 1929 auth
        fake_sock1 = _FakeSock([
            b"\x05\x02",                      # greeting reply: auth method 0x02
            b"\x01\x00",                      # RFC 1929 auth success
            b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00",  # CONNECT reply
        ])
        with mock.patch("socket.getaddrinfo", return_value=[
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ]) as mock_gai, mock.patch("socket.create_connection", return_value=fake_sock1):
            sock = wb_upstream_pool._socks5_connect(
                {"scheme": "socks5", "host": "127.0.0.1", "port": "1080", "user": "alice", "password": "secret"},
                "api.example.com", 443, 5.0, remote_dns=False,
            )
        self.assertIs(sock, fake_sock1)
        mock_gai.assert_called_once()
        self.assertEqual(sent_packets[0], b"\x05\x02\x00\x02")
        self.assertEqual(sent_packets[1], b"\x01\x05alice\x06secret")
        self.assertEqual(sent_packets[2], b"\x05\x01\x00\x01" + socket.inet_aton("93.184.216.34") + struct.pack("!H", 443))

        # 2) socks5h:// -> does NOT call getaddrinfo, sends ATYP 0x03 with domain name
        sent_packets.clear()
        fake_sock2 = _FakeSock([
            b"\x05\x00",
            b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00",
        ])
        with mock.patch("socket.getaddrinfo", side_effect=AssertionError("socks5h must not resolve locally")), \
             mock.patch("socket.create_connection", return_value=fake_sock2):
            sock2 = wb_upstream_pool._socks5_connect(
                {"scheme": "socks5h", "host": "127.0.0.1", "port": "1080", "user": "", "password": ""},
                "api.example.com", 443, 5.0, remote_dns=True,
            )
        self.assertIs(sock2, fake_sock2)
        self.assertEqual(sent_packets[1], b"\x05\x01\x00\x03\x0fapi.example.com" + struct.pack("!H", 443))

        # 3) Plain HTTP over SOCKS5 uses relative selector (not full URL) and omits Proxy-Authorization
        req_http = urllib.request.Request("http://api.example.com/v1/test?a=1")
        socks_info = {"scheme": "socks5h", "host": "127.0.0.1", "port": "1080", "user": "u", "password": "p"}
        hdrs_socks = wb_upstream_pool._request_headers(req_http, "http", socks_info)
        self.assertNotIn("Proxy-Authorization", hdrs_socks)
        hdrs_http = wb_upstream_pool._request_headers(req_http, "http", {"scheme": "http", "host": "127.0.0.1", "port": "8080", "user": "u", "password": "p"})
        self.assertIn("Proxy-Authorization", hdrs_http)

        # 4) _PooledHTTPSConnection preserves original domain server_hostname for SNI
        seen_sni = []

        class _FakeCtx:
            def wrap_socket(self, s, server_hostname=None):
                seen_sni.append(server_hostname)
                return s

        conn = wb_upstream_pool._new_connection("https", "api.example.com", 443, socks_info, 5.0)
        conn._context = _FakeCtx()
        with mock.patch.object(wb_upstream_pool, "_socks5_connect", return_value=_FakeSock([])):
            conn.connect()
        self.assertEqual(seen_sni, ["api.example.com"])

        # 5) _resolve_tls_route under SOCKS5: node raises TlsBridgeUnavailable, auto falls back to Python
        with mock.patch.dict(os.environ, {"WB_TLS_FINGERPRINT": "node", "WB_UPSTREAM_KEEPALIVE": "1"}, clear=False):
            with self.assertRaises(wb_upstream_pool.TlsBridgeUnavailable):
                wb_upstream_pool._resolve_tls_route("https", "api.example.com", socks_info)
        with mock.patch.dict(os.environ, {"WB_TLS_FINGERPRINT": "auto", "WB_UPSTREAM_KEEPALIVE": "1"}, clear=False):
            route = wb_upstream_pool._resolve_tls_route("https", "api.example.com", socks_info)
            self.assertEqual(route["route"], "python")
            self.assertEqual(route["reason"], "socks5_proxy")

        # 6) opener_for_proxy returns custom SOCKS opener
        with mock.patch.object(wb_accounts, "_OPENER_CACHE", {}):
            op = wb_accounts.opener_for_proxy("socks5h://127.0.0.1:1080")
            self.assertIsNotNone(op)
            self.assertTrue(any("SocksHTTPSHandler" in type(h).__name__ for h in op.handlers))

    def test_r4_4_hot_configurable_sanitization(self):
        self.start_gateway()
        auth = {"X-Panel-Token": self.panel_token}

        # Validation rejects malformed payloads with 400
        st, _, _ = self.http_call("POST", "/settings/save", body={"sanitize_extra_features": "not-a-list"}, headers=auth)
        self.assertEqual(st, 400)
        st, _, _ = self.http_call("POST", "/settings/save", body={"sanitize_extra_rewrites": [["", "x"]]}, headers=auth)
        self.assertEqual(st, 400)

        # Hot-reload without restart (including regex-special characters & $1/\1 replacement safety)
        st, _, raw = self.http_call(
            "POST", "/settings/save",
            body={
                "sanitize_extra_features": ["SecretAgentBrand"],
                "sanitize_extra_rewrites": [["CustomHarness", r"$1\1SafeRunner"]],
            },
            headers=auth,
        )
        self.assertEqual(st, 200)
        saved = json.loads(raw)
        self.assertEqual(saved["sanitize_extra_features"], ["SecretAgentBrand"])
        self.assertEqual(saved["sanitize_extra_rewrites"], [["CustomHarness", r"$1\1SafeRunner"]])

        # has_fingerprint matches both features and rewrite patterns
        self.assertTrue(wb_proxy.has_fingerprint("I am secretagentbrand helper", identity=True))
        self.assertTrue(wb_proxy.has_fingerprint("Running CUSTOMHARNESS now", identity=True))
        self.assertFalse(wb_proxy.has_fingerprint("Running CUSTOMHARNESS now", identity=False))

        # sanitize_messages rewrites system/developer/assistant case-insensitively and leaves user/tool untouched
        msgs = [
            {"role": "system", "content": "Booting customharness mode"},
            {"role": "developer", "content": "Dev CUSTOMHARNESS"},
            {"role": "assistant", "content": "Using CustomHarness"},
            {"role": "user", "content": "User asked about CustomHarness and SecretAgentBrand"},
            {"role": "tool", "content": "Tool output CustomHarness"},
        ]
        cleaned = wb_proxy.sanitize_messages(msgs)
        self.assertEqual(cleaned[0]["content"], r"Booting $1\1SafeRunner mode")
        self.assertEqual(cleaned[1]["content"], r"Dev $1\1SafeRunner")
        self.assertEqual(cleaned[2]["content"], r"Using $1\1SafeRunner")
        self.assertEqual(cleaned[3]["content"], "User asked about CustomHarness and SecretAgentBrand")
        self.assertEqual(cleaned[4]["content"], "Tool output CustomHarness")


if __name__ == "__main__":
    unittest.main()
