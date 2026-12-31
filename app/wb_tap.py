# -*- coding: utf-8 -*-
"""L2-4: Opt-in Trace Tap request/response capture, redaction, diff, and HTML export.

Default is OFF (zero overhead when disabled):
- `is_enabled(accounts_dir)` reads cached `wb_settings.load(accounts_dir)`.
- `snapshot(body)` returns `body` without `copy.deepcopy` when disabled.
- `capture(...)` returns `None` immediately without opening/creating SQLite.
- `stats()` returns zeros without creating `tap.sqlite3` when DB does not exist.

Only Python stdlib is required (compatible with Python 3.10.11 & 3.11.18).
"""

import copy
import hashlib
import html
import json
import os
import re
import sqlite3
import threading
import time

import wb_settings

SETTING_KEY = "tap_config"
DEFAULT_MAX_BODY = 512 * 1024
DEFAULT_RETENTION_DAYS = 7
DEFAULT_MAX_SESSIONS = 300
DEFAULT_MAX_SIZE_MB = 50

_SESSION_IDLE_SECONDS = 12 * 3600
_PRUNE_EVERY = 32
RAW_LIMIT = 4 * 1024 * 1024

_LOCK = threading.RLock()
_DEFAULT_ACCOUNTS_DIR = None
_DEFAULT_USAGE_DIR = None
_LAST_ENABLED = False
_TURN_WRITES = 0

_SECRET_HEADERS = frozenset({
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "api-key",
    "apikey",
    "x-goog-api-key",
    "cookie",
    "set-cookie",
    "x-auth-token",
    "x-access-token",
    "x-refresh-token",
    "x-panel-token",
    "x-device-token",
    "x-userinfo",
    "anthropic-api-key",
    "openai-api-key",
    "x-stainless-api-key",
})

_SECRET_HEADER_SUBSTRINGS = ("auth", "token", "key", "secret", "cookie", "password")

_SECRET_QUERY_PARAMS = frozenset({
    "key",
    "api_key",
    "api-key",
    "apikey",
    "token",
    "access_token",
    "access-token",
    "refresh_token",
    "refresh-token",
})

_SECRET_OBJ_KEYS = frozenset({
    "authorization",
    "api_key",
    "apikey",
    "x-api-key",
    "api-key",
    "token",
    "access_token",
    "accesstoken",
    "refresh_token",
    "refreshtoken",
    "secret",
    "password",
    "cookie",
})

# Regex scrubbing rules (applied before clipping/persistence).
# Order matters: prefix/structured tokens first, then key-value assignments.
_RE_SK = re.compile(r"sk-[A-Za-z0-9_\-]{6,}")
_RE_CK_PT = re.compile(r"(?:ck|pt)_[A-Za-z0-9._\-]{6,}")
_RE_AKIA = re.compile(r"AKIA[0-9A-Z]{16}")
_RE_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}")
_RE_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+/=]{8,}")
_RE_KV = re.compile(
    r'(?i)\b(x-api-key|api[_-]?key|apiKey|secret|password|token|access[_-]?token|refresh[_-]?token)\b'
    r'(\s*[:=]\s*"?)([A-Za-z0-9._\-+/=]{8,})'
)

_CLIENT_RULES = (
    ("claude", ("claude-code", "claude_cli", "claude-cli", "claude", "anthropic")),
    ("codex", ("codex",)),
    ("dsh", ("deepseek-harness", "deepseek_harness")),
    ("cursor", ("cursor",)),
    ("vscode", ("vscode", "visual studio code", "github-copilot", "copilot-chat")),
    ("cli", ("curl", "wget", "httpie", "python-httpx", "python-requests",
             "go-http-client", "node", "undici", "postman", "insomnia")),
)

_AUX_PATTERNS = (
    ("title", (
        re.compile(r"create a concise title", re.I),
        re.compile(r"generate the session title", re.I),
        re.compile(r"\bsession title\b", re.I),
    )),
    ("compact", (
        re.compile(r"\bcompaction\b", re.I),
        re.compile(r"compact (the|this) conversation", re.I),
        re.compile(r"summar(?:y|ize) (of )?(the )?conversation so far", re.I),
        re.compile(r"conversation summary", re.I),
    )),
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tap_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT,
    key_id TEXT,
    client TEXT,
    ua TEXT,
    protocol TEXT,
    model TEXT,
    first_user TEXT,
    aux_kind TEXT DEFAULT 'main',
    turns INTEGER DEFAULT 0,
    prompt_tokens INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0,
    created_at INTEGER,
    updated_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_tap_sessions_fp
    ON tap_sessions(fingerprint, key_id, protocol, updated_at);

CREATE TABLE IF NOT EXISTS tap_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER,
    seq INTEGER,
    ts INTEGER,
    path TEXT,
    protocol TEXT,
    model TEXT,
    mapped_model TEXT,
    status INTEGER,
    stream INTEGER,
    latency_ms INTEGER,
    first_token_ms INTEGER,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    cache_hit_tokens INTEGER,
    cache_miss_tokens INTEGER,
    cost REAL,
    account_uid TEXT,
    realm TEXT,
    request_json TEXT,
    request_digest TEXT,
    response_text TEXT,
    client_response_text TEXT,
    recon_json TEXT,
    usage_json TEXT,
    error TEXT,
    truncated INTEGER DEFAULT 0,
    trace_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_tap_turns_session ON tap_turns(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_tap_turns_ts ON tap_turns(ts);
"""


# ---------------------------------------------------------------------------
# Configuration & zero-overhead helpers
# ---------------------------------------------------------------------------

def configure(accounts_dir=None, usage_dir=None):
    """Set module-level default `accounts_dir` and `usage_dir`."""
    global _DEFAULT_ACCOUNTS_DIR, _DEFAULT_USAGE_DIR
    with _LOCK:
        if accounts_dir is not None:
            _DEFAULT_ACCOUNTS_DIR = accounts_dir
        if usage_dir is not None:
            _DEFAULT_USAGE_DIR = usage_dir


def _resolve_accounts_dir(accounts_dir=None):
    if accounts_dir is not None:
        return accounts_dir
    with _LOCK:
        return _DEFAULT_ACCOUNTS_DIR


def _resolve_usage_dir(usage_dir=None, accounts_dir=None):
    if usage_dir is not None:
        return usage_dir
    with _LOCK:
        if _DEFAULT_USAGE_DIR is not None:
            return _DEFAULT_USAGE_DIR
    acc_dir = _resolve_accounts_dir(accounts_dir)
    if acc_dir:
        return os.path.join(os.path.dirname(os.path.abspath(acc_dir)), "usage")
    return None


def _env_tap_enabled():
    raw = str(os.environ.get("WB_TAP_ENABLED", "") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _clamp_int(value, default, lo, hi):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        try:
            if isinstance(value, bool) or value is None:
                return default
            value = int(value)
        except (TypeError, ValueError):
            return default
    else:
        value = int(value)
    if value <= 0:
        return default
    return max(lo, min(value, hi))


def _clamp_nonneg_int(value, default, hi):
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = int(value)
    except (TypeError, ValueError):
        return default
    if num < 0:
        return default
    return min(num, hi)


def get_config(accounts_dir=None):
    """Return normalized Trace Tap configuration."""
    acc_dir = _resolve_accounts_dir(accounts_dir)
    raw = {}
    if acc_dir:
        try:
            loaded = wb_settings.load(acc_dir).get(SETTING_KEY)
            if isinstance(loaded, dict):
                raw = loaded
        except Exception:
            raw = {}
    enabled_val = raw.get("enabled")
    if enabled_val is None:
        enabled_flag = _env_tap_enabled()
    else:
        enabled_flag = bool(enabled_val)
    return {
        "enabled": enabled_flag,
        "max_body": _clamp_int(raw.get("max_body"), DEFAULT_MAX_BODY, 4096, 8 * 1024 * 1024),
        "retention_days": _clamp_int(raw.get("retention_days"), DEFAULT_RETENTION_DAYS, 1, 90),
        "max_sessions": _clamp_int(raw.get("max_sessions"), DEFAULT_MAX_SESSIONS, 10, 5000),
        "max_size_mb": _clamp_nonneg_int(raw.get("max_size_mb"), DEFAULT_MAX_SIZE_MB, 2048),
    }


def save_config(accounts_dir, patch):
    """Validate and persist Trace Tap config into `settings.json['tap_config']`."""
    global _LAST_ENABLED
    if not isinstance(patch, dict):
        raise ValueError("tap_config patch must be an object")
    cur = get_config(accounts_dir)
    merged = dict(cur)
    if "enabled" in patch:
        if not isinstance(patch["enabled"], bool):
            raise ValueError("tap_config.enabled must be a boolean")
        merged["enabled"] = patch["enabled"]
    for key, lo, hi in (
        ("max_body", 4096, 8 * 1024 * 1024),
        ("retention_days", 1, 90),
        ("max_sessions", 10, 5000),
        ("max_size_mb", 0, 2048),
    ):
        if key in patch:
            val = patch[key]
            if isinstance(val, bool) or not isinstance(val, int):
                try:
                    if isinstance(val, bool) or val is None:
                        raise ValueError(f"tap_config.{key} must be an integer")
                    val = int(val)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"tap_config.{key} must be an integer") from exc
            merged[key] = max(lo, min(val, hi))

    lock = getattr(wb_settings, "_lock", _LOCK)
    with lock:
        data = wb_settings.load(accounts_dir)
        data[SETTING_KEY] = merged
        wb_settings.save(accounts_dir, data)
    with _LOCK:
        _LAST_ENABLED = bool(merged["enabled"])
    return get_config(accounts_dir)


def is_enabled(accounts_dir=None):
    """Fast check whether Trace Tap is enabled (reads cached `wb_settings.load`)."""
    global _LAST_ENABLED
    acc_dir = _resolve_accounts_dir(accounts_dir)
    if not acc_dir:
        with _LOCK:
            return _LAST_ENABLED or _env_tap_enabled()
    try:
        data = wb_settings.load(acc_dir)
        raw = data.get(SETTING_KEY)
        if isinstance(raw, dict) and "enabled" in raw and raw["enabled"] is not None:
            flag = bool(raw["enabled"])
        else:
            flag = _env_tap_enabled()
    except Exception:
        flag = False
    with _LOCK:
        _LAST_ENABLED = flag
    return flag


def snapshot(body, accounts_dir=None, enabled=None):
    """Deep-copy client request body only when Trace Tap is enabled."""
    is_on = is_enabled(accounts_dir) if enabled is None else bool(enabled)
    if not is_on:
        return body
    try:
        return copy.deepcopy(body)
    except Exception:
        return body


# ---------------------------------------------------------------------------
# Secret redaction before persistence
# ---------------------------------------------------------------------------

def _mask(value):
    text = "" if value is None else str(value)
    if not text:
        return ""
    parts = text.split(" ", 1)
    if len(parts) == 2 and parts[0].lower() in ("bearer", "basic", "token", "digest"):
        cred = parts[1]
        return "%s %s***" % (parts[0], cred[:6]) if len(cred) > 10 else "%s ***" % parts[0]
    return "%s***" % text[:6] if len(text) > 10 else "***"


def redact_path(path):
    """Redact sensitive query parameters from a URL path before persistence/export."""
    if not path:
        return ""
    text = str(path)
    if "?" not in text:
        return text
    base, _, rest = text.partition("?")
    frag = ""
    if "#" in rest:
        query, _, frag = rest.partition("#")
        frag = "#" + frag
    else:
        query = rest
    if not query:
        return text
    parts = []
    for item in query.split("&"):
        if "=" in item:
            k, _, v = item.partition("=")
            if k.strip().lower() in _SECRET_QUERY_PARAMS:
                parts.append(k + "=***")
            else:
                parts.append(item)
        else:
            parts.append(item)
    return base + "?" + "&".join(parts) + frag


def redact_headers(headers):
    """Mask sensitive headers before persistence."""
    out = {}
    if not headers:
        return out
    items = headers.items() if callable(getattr(headers, "items", None)) else headers
    for entry in items:
        if isinstance(entry, (tuple, list)) and len(entry) == 2:
            name, value = entry
        elif isinstance(entry, str) and ":" in entry:
            name, _, value = entry.partition(":")
            value = value.strip()
        else:
            continue
        key = str(name)
        low = key.lower()
        is_secret = low in _SECRET_HEADERS or any(sub in low for sub in _SECRET_HEADER_SUBSTRINGS)
        out[key] = _mask(value) if is_secret else str(value)[:512]
    return out


def scrub(text):
    """Regex-scrub secrets from serialized strings while preserving valid JSON."""
    if not text:
        return text
    text = _RE_SK.sub(lambda m: _mask(m.group(0)), text)
    text = _RE_CK_PT.sub(lambda m: _mask(m.group(0)), text)
    text = _RE_AKIA.sub(lambda m: _mask(m.group(0)), text)
    text = _RE_BEARER.sub(lambda m: _mask(m.group(0)), text)
    text = _RE_JWT.sub(lambda m: _mask(m.group(0)), text)
    text = _RE_KV.sub(lambda m: "%s%s%s" % (m.group(1), m.group(2), _mask(m.group(3))), text)
    return text


def scrub_obj(obj):
    """Recursively scrub sensitive keys and token strings from parsed objects."""
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, str):
        return scrub(obj)
    if isinstance(obj, list):
        return [scrub_obj(item) for item in obj]
    if isinstance(obj, tuple):
        return [scrub_obj(item) for item in obj]
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            key_str = str(k)
            low = key_str.lower()
            if low in _SECRET_OBJ_KEYS:
                if v is None:
                    out[key_str] = None
                elif isinstance(v, (dict, list, tuple)):
                    out[key_str] = scrub_obj(v)
                else:
                    out[key_str] = _mask(v) if str(v) else ""
            else:
                out[key_str] = scrub_obj(v)
        return out
    return scrub(str(obj))


# ---------------------------------------------------------------------------
# Structure extraction & stream reconstruction
# ---------------------------------------------------------------------------

def _content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                matched = False
                for key in ("text", "content", "input_text"):
                    val = item.get(key)
                    if isinstance(val, str):
                        parts.append(val)
                        matched = True
                        break
                if not matched and item.get("type") in ("image_url", "image"):
                    parts.append("[image]")
        return "\n".join(parts)
    if isinstance(content, dict):
        for key in ("text", "content"):
            val = content.get(key)
            if isinstance(val, str):
                return val
    return ""


def _messages(body):
    if not isinstance(body, dict):
        return []
    msgs = body.get("messages")
    if isinstance(msgs, list):
        return [m for m in msgs if isinstance(m, dict)]
    inp = body.get("input")
    if isinstance(inp, list):
        return [m for m in inp if isinstance(m, dict)]
    return []


def _system_text(body):
    if not isinstance(body, dict):
        return ""
    for sys_key in ("system", "instructions"):
        sys_val = body.get(sys_key)
        if isinstance(sys_val, (str, list, dict)):
            text = _content_text(sys_val)
            if text:
                return text
    for msg in _messages(body):
        if str(msg.get("role")) in ("system", "developer"):
            return _content_text(msg.get("content"))
    return ""


def _first_user_text(body):
    for msg in _messages(body):
        if str(msg.get("role")) == "user":
            return _content_text(msg.get("content"))
    if isinstance(body, dict) and isinstance(body.get("input"), str):
        return body["input"]
    if isinstance(body, dict) and isinstance(body.get("prompt"), str):
        return body["prompt"]
    return ""


def _tool_names(body):
    if not isinstance(body, dict):
        return []
    tools = body.get("tools")
    if not isinstance(tools, list):
        return []
    names = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = fn.get("name")
        if isinstance(name, str) and name:
            names.append(name)
    return names


def _fingerprint(body, protocol):
    raw = "\x00".join((str(protocol or "chat"), _system_text(body), _first_user_text(body)))
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:20]


def _client_family(ua):
    text = (ua or "").strip()
    if not text:
        return "unknown"
    low = text.lower()
    for family, needles in _CLIENT_RULES:
        if any(n in low for n in needles):
            return family
    token = re.split(r"[/\s]", text)[0].lower()
    token = re.sub(r"[^a-z0-9._-]", "", token)[:24]
    return token or "other"


def _short_hash(value):
    if value is None:
        return ""
    if isinstance(value, str):
        raw = value
    else:
        try:
            raw = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        except Exception:
            raw = str(value)
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:16]


def _tool_call_names(msg):
    calls = msg.get("tool_calls")
    if not isinstance(calls, list):
        return []
    out = []
    for call in calls:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else {}
        name = fn.get("name") or call.get("name")
        if isinstance(name, str):
            out.append(name)
    return out


def _param_view(body):
    if not isinstance(body, dict):
        return {}
    skip = {"messages", "input", "tools", "system", "instructions", "stream_options"}
    return {
        str(k): json.dumps(v, ensure_ascii=False, sort_keys=True, default=str)[:400]
        for k, v in body.items() if k not in skip
    }


def request_digest(body):
    """Compact structural digest computed before truncation."""
    if not isinstance(body, dict):
        return {"kind": "other"}
    digest = {"kind": "object"}
    msgs = _messages(body)
    if msgs or isinstance(body.get("messages"), list):
        digest["messages"] = [
            {
                "role": str(m.get("role")) if isinstance(m, dict) else "?",
                "h": _short_hash(m.get("content") if isinstance(m, dict) else m),
                "tc": _tool_call_names(m) if isinstance(m, dict) else [],
            }
            for m in msgs
        ]
    tools = body.get("tools")
    if isinstance(tools, list):
        digest["tools"] = sorted(
            str((t.get("function") if isinstance(t.get("function"), dict) else t).get("name"))
            for t in tools if isinstance(t, dict)
        )
    params = _param_view(body)
    digest["params"] = {k: _short_hash(v) for k, v in params.items()}
    digest["model"] = body.get("model") if isinstance(body.get("model"), str) else ""
    digest["n"] = len(msgs)
    return digest


def _clip(text, limit):
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def _preview(text, limit=160):
    flat = " ".join(str(text or "").split())
    return flat[:limit]


def _clean(value, limit):
    if value is None:
        return None
    text = str(value).replace("\r", " ").replace("\n", " ")
    text = "".join(ch for ch in text if ch >= " " or ch == "\t")
    return text[:limit]


class RawStream:
    """Bounded SSE response accumulator; no-op when Trace Tap is disabled."""

    __slots__ = ("parts", "kept", "on")

    def __init__(self, on=None, accounts_dir=None):
        self.on = is_enabled(accounts_dir) if on is None else bool(on)
        self.parts = []
        self.kept = 0

    def feed(self, text):
        if not self.on or not text or self.kept >= RAW_LIMIT:
            return
        self.parts.append(text)
        self.kept += len(text)

    def text(self):
        return "".join(self.parts) if self.on else ""


def _merge_tool_delta(state, call):
    idx = call.get("index")
    if not isinstance(idx, int):
        idx = len(state)
    slot = state.setdefault(idx, {"id": "", "name": "", "arguments": ""})
    if isinstance(call.get("id"), str) and call["id"]:
        slot["id"] = call["id"]
    fn = call.get("function") if isinstance(call.get("function"), dict) else {}
    if isinstance(fn.get("name"), str) and fn["name"]:
        slot["name"] = fn["name"]
    elif isinstance(call.get("name"), str) and call["name"]:
        slot["name"] = call["name"]
    args = fn.get("arguments")
    if args is None and "arguments" in call:
        args = call.get("arguments")
    if isinstance(args, str):
        slot["arguments"] += args
    elif isinstance(args, dict):
        slot["arguments"] += json.dumps(args, ensure_ascii=False)


def reconstruct(text=None, payload=None):
    """Reconstruct assistant content, reasoning, and tool_calls from upstream JSON/SSE."""
    out = {
        "content": "",
        "text": "",
        "reasoning": "",
        "tool_calls": [],
        "finish": None,
        "events": 0,
        "done": False,
    }
    if isinstance(payload, dict):
        choices = payload.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            if isinstance(msg, dict):
                txt = _content_text(msg.get("content"))
                out["content"] = txt
                out["text"] = txt
                reasoning = msg.get("reasoning_content") or msg.get("reasoning")
                out["reasoning"] = reasoning if isinstance(reasoning, str) else ""
                calls = msg.get("tool_calls")
                if isinstance(calls, list):
                    state = {}
                    for i, call in enumerate(calls):
                        if isinstance(call, dict):
                            merged = dict(call)
                            merged["index"] = i
                            _merge_tool_delta(state, merged)
                    out["tool_calls"] = [state[k] for k in sorted(state)]
            out["finish"] = choices[0].get("finish_reason")
            out["events"] = 1
            out["done"] = True
        return out

    if not text:
        return out

    chunks = []
    reasoning_chunks = []
    state = {}
    for line in str(text).splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        raw = line[5:].strip()
        if not raw:
            continue
        if raw == "[DONE]":
            out["done"] = True
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        out["events"] += 1
        choices = obj.get("choices")
        if not isinstance(choices, list) or not choices:
            continue
        choice = choices[0]
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
        piece = delta.get("content")
        if isinstance(piece, str) and piece:
            chunks.append(piece)
        think = delta.get("reasoning_content") or delta.get("reasoning")
        if isinstance(think, str) and think:
            reasoning_chunks.append(think)
        calls = delta.get("tool_calls")
        if isinstance(calls, list):
            for call in calls:
                if isinstance(call, dict):
                    _merge_tool_delta(state, call)
        if choice.get("finish_reason"):
            out["finish"] = choice["finish_reason"]

    joined = "".join(chunks)
    out["content"] = joined
    out["text"] = joined
    out["reasoning"] = "".join(reasoning_chunks)
    out["tool_calls"] = [state[k] for k in sorted(state)]
    return out


def client_reconstruct(client_text, protocol):
    """Reconstruct assistant output from translated client-view response (Anthropic/Responses/Chat)."""
    if not client_text:
        return None
    out = {
        "content": "",
        "text": "",
        "reasoning": "",
        "tool_calls": [],
        "finish": None,
        "events": 0,
        "done": False,
    }
    try:
        doc = json.loads(client_text)
    except ValueError:
        doc = None

    if isinstance(doc, dict):
        if protocol == "anthropic":
            for block in doc.get("content") or []:
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind == "text" and isinstance(block.get("text"), str):
                    out["text"] += block["text"]
                elif kind == "thinking" and isinstance(block.get("thinking"), str):
                    out["reasoning"] += block["thinking"]
                elif kind == "tool_use":
                    out["tool_calls"].append({
                        "id": str(block.get("id") or ""),
                        "name": str(block.get("name") or ""),
                        "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                    })
            out["content"] = out["text"]
            out["finish"] = doc.get("stop_reason")
            out["done"] = True
            out["events"] = 1
            return out
        if protocol == "responses":
            for item in doc.get("output") or []:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "message":
                    for part in item.get("content") or []:
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            out["text"] += part["text"]
                elif item.get("type") == "function_call":
                    out["tool_calls"].append({
                        "id": str(item.get("call_id") or ""),
                        "name": str(item.get("name") or ""),
                        "arguments": str(item.get("arguments") or ""),
                    })
                elif item.get("type") == "reasoning":
                    for part in item.get("summary") or []:
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            out["reasoning"] += part["text"]
            out["content"] = out["text"]
            out["finish"] = doc.get("status")
            out["done"] = True
            out["events"] = 1
            return out
        return reconstruct(payload=doc)

    calls = {}
    for line in str(client_text).splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        raw = line[5:].strip()
        if not raw or raw == "[DONE]":
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        out["events"] += 1
        etype = obj.get("type")
        if protocol == "anthropic":
            if etype == "content_block_start":
                block = obj.get("content_block") or {}
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    idx = int(obj.get("index") or 0)
                    calls[idx] = {
                        "id": str(block.get("id") or ""),
                        "name": str(block.get("name") or ""),
                        "arguments": "",
                    }
            elif etype == "content_block_delta":
                delta = obj.get("delta") or {}
                if isinstance(delta, dict):
                    if isinstance(delta.get("text"), str):
                        out["text"] += delta["text"]
                    if isinstance(delta.get("thinking"), str):
                        out["reasoning"] += delta["thinking"]
                    if isinstance(delta.get("partial_json"), str):
                        idx = int(obj.get("index") or 0)
                        slot = calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                        slot["arguments"] += delta["partial_json"]
            elif etype == "message_delta":
                delta = obj.get("delta") or {}
                if isinstance(delta, dict) and delta.get("stop_reason"):
                    out["finish"] = delta["stop_reason"]
            elif etype == "message_stop":
                out["done"] = True
        elif protocol == "responses":
            if etype == "response.output_text.delta" and isinstance(obj.get("delta"), str):
                out["text"] += obj["delta"]
            elif etype == "response.reasoning_text.delta" and isinstance(obj.get("delta"), str):
                out["reasoning"] += obj["delta"]
            elif etype == "response.output_item.added":
                item = obj.get("item") or {}
                if isinstance(item, dict) and item.get("type") == "function_call":
                    idx = int(obj.get("output_index") or 0)
                    calls[idx] = {
                        "id": str(item.get("call_id") or ""),
                        "name": str(item.get("name") or ""),
                        "arguments": "",
                    }
            elif etype == "response.function_call_arguments.delta":
                idx = int(obj.get("output_index") or 0)
                slot = calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                if isinstance(obj.get("delta"), str):
                    slot["arguments"] += obj["delta"]
            elif etype in ("response.completed", "response.failed", "response.incomplete"):
                out["done"] = True
                resp = obj.get("response") or {}
                if isinstance(resp, dict) and resp.get("status"):
                    out["finish"] = resp["status"]
        else:
            sub = reconstruct(text="data: " + raw)
            out["text"] += sub["text"]
            out["reasoning"] += sub["reasoning"]
    out["content"] = out["text"]
    out["tool_calls"] = [calls[k] for k in sorted(calls)]
    return out


def _aux_kind(body):
    system = _system_text(body)
    if not system or _tool_names(body):
        return "main"
    for kind, patterns in _AUX_PATTERNS:
        if any(p.search(system) for p in patterns):
            return kind
    return "main"


# ---------------------------------------------------------------------------
# Lazy SQLite storage (WAL with DELETE fallback)
# ---------------------------------------------------------------------------

def db_path(usage_dir=None):
    udir = _resolve_usage_dir(usage_dir)
    if not udir:
        raise ValueError("usage_dir is required for Trace Tap storage")
    return os.path.join(udir, "tap.sqlite3")


def _db_total_bytes(path):
    """Return total on-disk bytes for tap.sqlite3 plus WAL/SHM sidecars."""
    total = 0
    for suffix in ("", "-wal", "-shm"):
        p = path + suffix
        try:
            if os.path.exists(p):
                total += os.path.getsize(p)
        except OSError:
            pass
    return total


def _connect(usage_dir=None, create=False):
    path = db_path(usage_dir)
    existed = os.path.exists(path)
    if not create and not existed:
        return None
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    if not existed:
        try:
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        except sqlite3.OperationalError:
            pass
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError:
        conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(_SCHEMA)
    conn.commit()
    return conn


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _loads(text):
    if not text:
        return None, False
    try:
        return json.loads(text), True
    except (ValueError, TypeError):
        return None, False


def _session_id(conn, fingerprint, key_id, client, ua, protocol, model, first_user, aux_kind, now):
    safe_ua = _clean(scrub(ua) if ua is not None else None, 200)
    safe_first_user = _clean(scrub(first_user) if first_user is not None else None, 4000)
    row = conn.execute(
        "SELECT id FROM tap_sessions WHERE fingerprint = ? "
        "AND COALESCE(key_id, '') = COALESCE(?, '') AND protocol = ? "
        "AND updated_at >= ? ORDER BY updated_at DESC LIMIT 1",
        (fingerprint, key_id or "", protocol, now - _SESSION_IDLE_SECONDS),
    ).fetchone()
    if row:
        conn.execute(
            "UPDATE tap_sessions SET ua = COALESCE(NULLIF(ua, ''), ?), "
            "first_user = COALESCE(NULLIF(first_user, ''), ?) WHERE id = ?",
            (safe_ua, safe_first_user, row["id"]),
        )
        return int(row["id"])
    cur = conn.execute(
        "INSERT INTO tap_sessions(fingerprint, key_id, client, ua, protocol, model, "
        "first_user, aux_kind, turns, prompt_tokens, completion_tokens, created_at, updated_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, ?)",
        (
            fingerprint,
            key_id or "",
            client,
            safe_ua or "",
            protocol,
            _clean(model, 128) or "",
            safe_first_user or "",
            aux_kind,
            now,
            now,
        ),
    )
    return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# Capture, prune, query, diff, export
# ---------------------------------------------------------------------------

def capture(
    *,
    body,
    headers=None,
    key=None,
    key_id=None,
    ua=None,
    path="/v1/chat/completions",
    protocol="chat",
    status=200,
    latency_ms=None,
    first_token_ms=None,
    stream=False,
    text=None,
    payload=None,
    usage=None,
    error=None,
    upstream_body=None,
    upstream_headers=None,
    mapped_model=None,
    account_uid=None,
    realm=None,
    trace_id=None,
    client_response=None,
    cost=None,
    accounts_dir=None,
    usage_dir=None,
    now=None,
):
    """Capture one request/response turn. Returns turn id or None."""
    global _TURN_WRITES
    try:
        if not is_enabled(accounts_dir):
            return None
        cfg = get_config(accounts_dir)
        udir = _resolve_usage_dir(usage_dir, accounts_dir)
        if not udir:
            return None

        ts_now = int(time.time()) if now is None else int(now)
        view_body = upstream_body if isinstance(upstream_body, dict) else body
        fingerprint = _fingerprint(view_body, protocol)
        safe_ua = scrub(ua) if ua is not None else None
        safe_first_user = scrub(_first_user_text(view_body))
        client = _client_family(safe_ua)

        model = None
        if isinstance(body, dict) and isinstance(body.get("model"), str):
            model = body["model"]
        eff_mapped = mapped_model
        if eff_mapped is None and isinstance(upstream_body, dict) and isinstance(upstream_body.get("model"), str):
            eff_mapped = upstream_body["model"]
        if eff_mapped is None:
            eff_mapped = model

        resolved_key_id = key_id
        if resolved_key_id is None:
            if isinstance(key, dict):
                resolved_key_id = str(key.get("id") or "")
            elif key is not None:
                resolved_key_id = str(key)

        aux_kind = _aux_kind(view_body)
        recon = reconstruct(text=text, payload=payload)
        usage_obj = usage if isinstance(usage, dict) else {}

        # Compute digest BEFORE scrubbing/clipping so structural diff works even when truncated.
        digest = request_digest(view_body)

        clean_body = scrub_obj(body)
        request_doc = {
            "headers": redact_headers(headers),
            "upstream_headers": redact_headers(upstream_headers),
            "body": clean_body,
        }
        if upstream_body is not None and upstream_body is not body:
            request_doc["upstream_body"] = scrub_obj(upstream_body)
        request_text = scrub(json.dumps(request_doc, ensure_ascii=False, default=str))
        request_text, cut_request = _clip(request_text, cfg["max_body"])

        response_text = ""
        cut_response = False
        if text is not None:
            response_text, cut_response = _clip(scrub(str(text)), cfg["max_body"])
        elif payload is not None:
            response_text, cut_response = _clip(
                scrub(json.dumps(scrub_obj(payload), ensure_ascii=False, default=str)),
                cfg["max_body"],
            )

        client_text = ""
        if client_response is not None:
            if isinstance(client_response, str):
                raw_client = client_response
            else:
                raw_client = json.dumps(scrub_obj(client_response), ensure_ascii=False, default=str)
            client_text, cut_client = _clip(scrub(raw_client), cfg["max_body"])
            cut_response = cut_response or cut_client

        recon_text, cut_recon = _clip(
            scrub(json.dumps(recon, ensure_ascii=False, default=str)),
            cfg["max_body"],
        )

        pt = _as_int(usage_obj.get("prompt_tokens") or usage_obj.get("input_tokens"))
        ct = _as_int(usage_obj.get("completion_tokens") or usage_obj.get("output_tokens"))
        hit = _as_int(usage_obj.get("prompt_cache_hit_tokens") or usage_obj.get("cached_tokens"))
        miss = _as_int(usage_obj.get("prompt_cache_miss_tokens"))

        safe_path = redact_path(path)
        safe_error = _clean(scrub(error), 500) if error else None

        with _LOCK:
            conn = _connect(udir, create=True)
            try:
                sess_id = _session_id(
                    conn,
                    fingerprint,
                    resolved_key_id,
                    client,
                    safe_ua,
                    str(protocol or "chat"),
                    model,
                    safe_first_user,
                    aux_kind,
                    ts_now,
                )
                row = conn.execute(
                    "SELECT turns FROM tap_sessions WHERE id = ?", (sess_id,)
                ).fetchone()
                seq = int(row["turns"]) + 1 if row else 1
                cur = conn.execute(
                    "INSERT INTO tap_turns(session_id, seq, ts, path, protocol, model, "
                    "mapped_model, status, stream, latency_ms, first_token_ms, "
                    "prompt_tokens, completion_tokens, cache_hit_tokens, cache_miss_tokens, "
                    "cost, account_uid, realm, request_json, request_digest, "
                    "response_text, client_response_text, recon_json, usage_json, error, "
                    "truncated, trace_id) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        sess_id,
                        seq,
                        ts_now,
                        _clean(safe_path, 256),
                        str(protocol or "chat"),
                        _clean(model, 128),
                        _clean(eff_mapped, 128),
                        int(status),
                        1 if stream else 0,
                        latency_ms,
                        first_token_ms,
                        pt,
                        ct,
                        hit,
                        miss,
                        cost,
                        _clean(account_uid, 128),
                        _clean(realm, 32),
                        request_text,
                        json.dumps(digest, ensure_ascii=False, default=str),
                        response_text,
                        client_text or None,
                        recon_text,
                        json.dumps(usage_obj, ensure_ascii=False, default=str)[:8192],
                        safe_error,
                        1 if (cut_request or cut_response or cut_recon) else 0,
                        _clean(trace_id, 64),
                    ),
                )
                turn_id = int(cur.lastrowid)
                conn.execute(
                    "UPDATE tap_sessions SET updated_at = ?, turns = ?, "
                    "prompt_tokens = prompt_tokens + ?, completion_tokens = completion_tokens + ?, "
                    "model = COALESCE(NULLIF(?, ''), model) WHERE id = ?",
                    (ts_now, seq, pt, ct, _clean(model, 128) or "", sess_id),
                )
                conn.commit()
            finally:
                conn.close()

            _TURN_WRITES += 1
            size_cap_bytes = int(cfg.get("max_size_mb") or 0) * 1024 * 1024
            over_size = size_cap_bytes > 0 and _db_total_bytes(db_path(udir)) > size_cap_bytes
            if _TURN_WRITES >= _PRUNE_EVERY or over_size:
                _TURN_WRITES = 0
                prune(accounts_dir=accounts_dir, usage_dir=udir, now=ts_now)
        return turn_id
    except Exception:
        return None


def _reclaim_db_space(conn):
    """Reclaim freed SQLite pages back to the OS and truncate WAL."""
    vacuumed = False
    old_iso = conn.isolation_level
    try:
        conn.commit()
        conn.isolation_level = None
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            pass
        conn.execute("VACUUM")
        vacuumed = True
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            pass
    except sqlite3.OperationalError:
        pass
    finally:
        conn.isolation_level = old_iso
    return vacuumed


def prune(
    accounts_dir=None,
    usage_dir=None,
    retention_days=None,
    max_sessions=None,
    max_size_mb=None,
    max_size_bytes=None,
    now=None,
):
    """Delete expired turns, enforce `max_sessions` and `max_size_mb`, and reclaim disk space."""
    udir = _resolve_usage_dir(usage_dir, accounts_dir)
    if not udir:
        return {"turns": 0, "sessions": 0, "size_bytes": 0, "size_mb": 0.0, "vacuumed": False}
    cfg = get_config(accounts_dir)
    days = cfg["retention_days"] if retention_days is None else max(1, int(retention_days))
    keep = cfg["max_sessions"] if max_sessions is None else max(1, int(max_sessions))
    if max_size_bytes is not None:
        limit_bytes = max(0, int(max_size_bytes))
    else:
        cap_mb = cfg["max_size_mb"] if max_size_mb is None else max(0, int(max_size_mb))
        limit_bytes = cap_mb * 1024 * 1024
    ts_now = int(time.time()) if now is None else int(now)
    cutoff = ts_now - days * 86400
    path = db_path(udir)

    with _LOCK:
        conn = _connect(udir, create=False)
        if conn is None:
            return {"turns": 0, "sessions": 0, "size_bytes": 0, "size_mb": 0.0, "vacuumed": False}
        try:
            cur_old = conn.execute("DELETE FROM tap_turns WHERE ts < ?", (cutoff,))
            deleted_turns = int(cur_old.rowcount or 0)
            rows = conn.execute(
                "SELECT id FROM tap_sessions ORDER BY updated_at DESC, id DESC LIMIT -1 OFFSET ?",
                (keep,),
            ).fetchall()
            deleted_sessions = 0
            for row in rows:
                sid = int(row["id"])
                cur_t = conn.execute("DELETE FROM tap_turns WHERE session_id = ?", (sid,))
                deleted_turns += int(cur_t.rowcount or 0)
                cur_s = conn.execute("DELETE FROM tap_sessions WHERE id = ?", (sid,))
                deleted_sessions += int(cur_s.rowcount or 0)
            cur_empty = conn.execute(
                "DELETE FROM tap_sessions WHERE id NOT IN (SELECT DISTINCT session_id FROM tap_turns)"
            )
            deleted_sessions += int(cur_empty.rowcount or 0)
            conn.commit()

            vacuumed = False
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError:
                pass

            # Reclaim space after time/session deletions if freelist is meaningful or DB is over cap.
            freelist = 0
            try:
                fl_row = conn.execute("PRAGMA freelist_count").fetchone()
                freelist = int(fl_row[0]) if fl_row else 0
            except sqlite3.OperationalError:
                freelist = 0
            if (deleted_turns > 0 and freelist >= 64) or (limit_bytes > 0 and freelist > 0 and _db_total_bytes(path) > limit_bytes):
                vacuumed = _reclaim_db_space(conn) or vacuumed

            # Enforce max_size_mb / max_size_bytes by evicting oldest turns down to 85% watermark.
            if limit_bytes > 0 and _db_total_bytes(path) > limit_bytes:
                target_bytes = max(4096, int(limit_bytes * 0.85))
                for _ in range(12):
                    if _db_total_bytes(path) <= target_bytes:
                        break
                    total_turns_row = conn.execute("SELECT COUNT(*) AS c FROM tap_turns").fetchone()
                    total_turns = int(total_turns_row["c"] or 0) if total_turns_row else 0
                    if total_turns <= 0:
                        break
                    evict_n = max(1, (total_turns + 4) // 5)
                    cur_ev = conn.execute(
                        "DELETE FROM tap_turns WHERE id IN ("
                        "SELECT id FROM tap_turns ORDER BY ts ASC, id ASC LIMIT ?)",
                        (evict_n,),
                    )
                    evicted = int(cur_ev.rowcount or 0)
                    deleted_turns += evicted
                    conn.execute(
                        "UPDATE tap_sessions SET turns = ("
                        "SELECT COUNT(*) FROM tap_turns t WHERE t.session_id = tap_sessions.id)"
                    )
                    cur_e2 = conn.execute(
                        "DELETE FROM tap_sessions WHERE id NOT IN (SELECT DISTINCT session_id FROM tap_turns)"
                    )
                    deleted_sessions += int(cur_e2.rowcount or 0)
                    conn.commit()
                    vacuumed = _reclaim_db_space(conn) or vacuumed
                    if evicted <= 0:
                        break

            final_bytes = _db_total_bytes(path)
            return {
                "turns": deleted_turns,
                "sessions": deleted_sessions,
                "size_bytes": final_bytes,
                "size_mb": round(final_bytes / (1024 * 1024), 2),
                "vacuumed": vacuumed,
            }
        finally:
            conn.close()


def stats(usage_dir=None):
    """Return tap storage statistics without creating `tap.sqlite3` if absent."""
    empty = {
        "sessions": 0,
        "turns": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "first_at": None,
        "last_at": None,
        "size_bytes": 0,
        "size_mb": 0.0,
    }
    udir = _resolve_usage_dir(usage_dir)
    if not udir:
        return empty
    path = db_path(udir)
    with _LOCK:
        conn = _connect(udir, create=False)
        if conn is None:
            return empty
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS sessions, "
                "COALESCE(SUM(turns), 0) AS turns, "
                "COALESCE(SUM(prompt_tokens), 0) AS pt, "
                "COALESCE(SUM(completion_tokens), 0) AS ct, "
                "MIN(created_at) AS first_at, MAX(updated_at) AS last_at FROM tap_sessions"
            ).fetchone()
            size_bytes = _db_total_bytes(path)
            return {
                "sessions": int(row["sessions"] or 0),
                "turns": int(row["turns"] or 0),
                "prompt_tokens": int(row["pt"] or 0),
                "completion_tokens": int(row["ct"] or 0),
                "first_at": row["first_at"],
                "last_at": row["last_at"],
                "size_bytes": size_bytes,
                "size_mb": round(size_bytes / (1024 * 1024), 2),
            }
        finally:
            conn.close()


def list_sessions(
    usage_dir=None,
    page=1,
    size=20,
    days=None,
    client=None,
    q=None,
    include_aux=False,
):
    """List captured sessions with filtering and pagination."""
    if isinstance(usage_dir, int):
        size = page if isinstance(page, int) else 20
        page = usage_dir
        usage_dir = None
    udir = _resolve_usage_dir(usage_dir)
    if not udir:
        return {"total": 0, "items": []}
    with _LOCK:
        conn = _connect(udir, create=False)
        if conn is None:
            return {"total": 0, "items": []}
        try:
            where = []
            args = []
            if not include_aux:
                where.append("COALESCE(s.aux_kind, 'main') = 'main'")
            if days:
                where.append("s.updated_at >= ?")
                args.append(int(time.time()) - max(1, min(int(days), 90)) * 86400)
            if client and client not in ("all", ""):
                where.append("s.client = ?")
                args.append(str(client))
            if q:
                where.append("(s.model LIKE ? OR s.fingerprint LIKE ? OR s.first_user LIKE ?)")
                pattern = f"%{q}%"
                args.extend([pattern, pattern, pattern])
            page_num = max(1, min(int(page), 100_000))
            size_num = max(1, min(int(size), 200))
            clause = ("WHERE " + " AND ".join(where)) if where else ""
            total = int(
                conn.execute(f"SELECT COUNT(*) AS c FROM tap_sessions s {clause}", args).fetchone()["c"] or 0
            )
            rows = conn.execute(
                f"SELECT s.*, "
                f"(SELECT COUNT(*) FROM tap_turns t WHERE t.session_id = s.id) AS actual_turns "
                f"FROM tap_sessions s {clause} "
                f"ORDER BY s.updated_at DESC, s.id DESC LIMIT ? OFFSET ?",
                (*args, size_num, (page_num - 1) * size_num),
            ).fetchall()
            return {
                "total": total,
                "items": [
                    {
                        "id": r["id"],
                        "fingerprint": r["fingerprint"],
                        "key_id": r["key_id"],
                        "client": r["client"],
                        "ua": r["ua"],
                        "aux_kind": r["aux_kind"],
                        "protocol": r["protocol"],
                        "model": r["model"],
                        "first_user": r["first_user"],
                        "created_at": r["created_at"],
                        "updated_at": r["updated_at"],
                        "turns": r["actual_turns"],
                        "prompt_tokens": r["prompt_tokens"],
                        "completion_tokens": r["completion_tokens"],
                    }
                    for r in rows
                ],
            }
        finally:
            conn.close()


def get_session(session_id, usage_dir=None):
    """Return session metadata and turn summaries, or None if not found."""
    udir = _resolve_usage_dir(usage_dir)
    if not udir:
        return None
    with _LOCK:
        conn = _connect(udir, create=False)
        if conn is None:
            return None
        try:
            row = conn.execute(
                "SELECT * FROM tap_sessions WHERE id = ?", (int(session_id),)
            ).fetchone()
            if not row:
                return None
            turns = conn.execute(
                "SELECT id, seq, ts, path, status, stream, latency_ms, first_token_ms, "
                "model, mapped_model, prompt_tokens, completion_tokens, "
                "cache_hit_tokens, cache_miss_tokens, cost, account_uid, realm, "
                "error, truncated, protocol, "
                "LENGTH(request_json) AS request_bytes, "
                "LENGTH(response_text) AS response_bytes "
                "FROM tap_turns WHERE session_id = ? ORDER BY seq ASC, id ASC",
                (int(session_id),),
            ).fetchall()
            return {
                "id": row["id"],
                "fingerprint": row["fingerprint"],
                "key_id": row["key_id"],
                "client": row["client"],
                "ua": row["ua"],
                "aux_kind": row["aux_kind"],
                "protocol": row["protocol"],
                "model": row["model"],
                "first_user": row["first_user"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "turns": len(turns),
                "prompt_tokens": row["prompt_tokens"],
                "completion_tokens": row["completion_tokens"],
                "items": [
                    {
                        "id": t["id"],
                        "seq": t["seq"],
                        "ts": t["ts"],
                        "path": t["path"],
                        "status": t["status"],
                        "stream": bool(t["stream"]),
                        "latency_ms": t["latency_ms"],
                        "first_token_ms": t["first_token_ms"],
                        "model": t["model"],
                        "mapped_model": t["mapped_model"],
                        "prompt_tokens": t["prompt_tokens"],
                        "completion_tokens": t["completion_tokens"],
                        "cache_hit_tokens": t["cache_hit_tokens"],
                        "cache_miss_tokens": t["cache_miss_tokens"],
                        "cost": t["cost"],
                        "account_uid": t["account_uid"],
                        "realm": t["realm"],
                        "error": t["error"],
                        "truncated": bool(t["truncated"]),
                        "protocol": t["protocol"],
                        "request_bytes": t["request_bytes"] or 0,
                        "response_bytes": t["response_bytes"] or 0,
                    }
                    for t in turns
                ],
            }
        finally:
            conn.close()


session = get_session


def delete_session(session_id, usage_dir=None):
    """Delete a session and its turns. Returns True if a session was deleted."""
    udir = _resolve_usage_dir(usage_dir)
    if not udir:
        return False
    with _LOCK:
        conn = _connect(udir, create=False)
        if conn is None:
            return False
        try:
            conn.execute("DELETE FROM tap_turns WHERE session_id = ?", (int(session_id),))
            cur = conn.execute("DELETE FROM tap_sessions WHERE id = ?", (int(session_id),))
            conn.commit()
            return bool(cur.rowcount and cur.rowcount > 0)
        finally:
            conn.close()


def clear(usage_dir=None):
    """Delete all stored tap turns and sessions."""
    udir = _resolve_usage_dir(usage_dir)
    if not udir:
        return {"ok": True, "turns": 0}
    with _LOCK:
        conn = _connect(udir, create=False)
        if conn is None:
            return {"ok": True, "turns": 0}
        try:
            cur = conn.execute("DELETE FROM tap_turns")
            turns = int(cur.rowcount or 0)
            conn.execute("DELETE FROM tap_sessions")
            conn.commit()
            return {"ok": True, "turns": turns}
        finally:
            conn.close()


def get_turn(turn_id, usage_dir=None):
    """Return full turn detail including dual client/gateway views."""
    udir = _resolve_usage_dir(usage_dir)
    if not udir:
        return None
    with _LOCK:
        conn = _connect(udir, create=False)
        if conn is None:
            return None
        try:
            row = conn.execute("SELECT * FROM tap_turns WHERE id = ?", (int(turn_id),)).fetchone()
            if not row:
                return None
            request, request_ok = _loads(row["request_json"])
            recon, _ = _loads(row["recon_json"])
            usage, _ = _loads(row["usage_json"])
            response, response_ok = _loads(row["response_text"])
            protocol = str(row["protocol"] or "chat")
            client_text = row["client_response_text"]
            if client_text:
                client_doc, client_ok = _loads(client_text)
                client_recon = client_reconstruct(client_text, protocol)
            elif protocol == "chat":
                client_doc, client_ok = response, response_ok
                client_recon = recon
            else:
                client_doc, client_ok, client_recon = None, False, None
            digest, _ = _loads(row["request_digest"])
            return {
                "id": row["id"],
                "session_id": row["session_id"],
                "seq": row["seq"],
                "ts": row["ts"],
                "path": row["path"],
                "protocol": protocol,
                "model": row["model"],
                "mapped_model": row["mapped_model"],
                "status": row["status"],
                "stream": bool(row["stream"]),
                "latency_ms": row["latency_ms"],
                "first_token_ms": row["first_token_ms"],
                "prompt_tokens": row["prompt_tokens"],
                "completion_tokens": row["completion_tokens"],
                "cache_hit_tokens": row["cache_hit_tokens"],
                "cache_miss_tokens": row["cache_miss_tokens"],
                "cost": row["cost"],
                "account_uid": row["account_uid"],
                "realm": row["realm"],
                "error": row["error"],
                "truncated": bool(row["truncated"]),
                "request": request,
                "request_ok": request_ok,
                "request_raw": None if request_ok else row["request_json"],
                "request_text": row["request_json"],
                "request_digest": digest,
                "response": response,
                "response_ok": response_ok,
                "response_raw": row["response_text"] if (not response_ok or row["stream"]) else None,
                "response_text": row["response_text"],
                "recon": recon or {"content": "", "text": "", "reasoning": "", "tool_calls": []},
                "usage": usage or {},
                "trace_id": row["trace_id"],
                "upstream_response": response,
                "upstream_response_ok": response_ok,
                "upstream_recon": recon or {"content": "", "text": "", "reasoning": "", "tool_calls": []},
                "client_response": client_doc,
                "client_response_ok": client_ok,
                "client_response_raw": client_text if (client_text and not client_ok) else None,
                "client_response_text": client_text,
                "client_recon": client_recon,
                "passthrough": protocol == "chat" or not client_text,
                "client_protocol": "chat" if protocol == "chat" else protocol,
            }
        finally:
            conn.close()


turn = get_turn


# ---------------------------------------------------------------------------
# Structural diff
# ---------------------------------------------------------------------------

def _msg_view(msg):
    txt = _content_text(msg.get("content"))
    return {
        "role": str(msg.get("role") or "unknown"),
        "preview": _preview(txt),
        "chars": len(txt),
    }


def _tool_map(body):
    out = {}
    if not isinstance(body, dict):
        return out
    tools = body.get("tools")
    if not isinstance(tools, list):
        return out
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = fn.get("name")
        if isinstance(name, str) and name:
            out[name] = json.dumps(fn, ensure_ascii=False, sort_keys=True)
    return out


def _digest_preview(msg):
    role = str(msg.get("role") or "?")
    tools = msg.get("tc") or []
    h = str(msg.get("h") or "")[:8]
    if tools:
        return "%s · %s · %s" % (role, ", ".join(str(t) for t in tools[:3]), h)
    return "%s · %s" % (role, h)


def _diff_from_digest(digest_a, digest_b, turn_a, turn_b):
    msgs_a = digest_a.get("messages") or []
    msgs_b = digest_b.get("messages") or []
    common = min(len(msgs_a), len(msgs_b))
    changed = [
        {
            "index": i,
            "role": str(msgs_b[i].get("role")),
            "before": _digest_preview(msgs_a[i]),
            "after": _digest_preview(msgs_b[i]),
        }
        for i in range(common)
        if msgs_a[i].get("h") != msgs_b[i].get("h")
        or msgs_a[i].get("role") != msgs_b[i].get("role")
    ]
    added = [
        {
            "index": i,
            "role": str(msgs_b[i].get("role")),
            "preview": _digest_preview(msgs_b[i]),
            "chars": 0,
        }
        for i in range(common, len(msgs_b))
    ]
    removed = [
        {
            "index": i,
            "role": str(msgs_a[i].get("role")),
            "preview": _digest_preview(msgs_a[i]),
        }
        for i in range(common, len(msgs_a))
    ]
    params_a = digest_a.get("params") or {}
    params_b = digest_b.get("params") or {}
    params = [
        {"key": k, "before": params_a.get(k), "after": params_b.get(k)}
        for k in sorted(set(params_a) | set(params_b))
        if params_a.get(k) != params_b.get(k)
    ]
    tools_a = digest_a.get("tools") or []
    tools_b = digest_b.get("tools") or []
    return {
        "before": {"id": turn_a["id"], "seq": turn_a["seq"], "ts": turn_a["ts"], "model": turn_a.get("model")},
        "after": {"id": turn_b["id"], "seq": turn_b["seq"], "ts": turn_b["ts"], "model": turn_b.get("model")},
        "params": params,
        "system": {
            "changed": False,
            "before_chars": 0,
            "after_chars": 0,
            "before": "",
            "after": "",
        },
        "messages": {
            "before_total": len(msgs_a),
            "after_total": len(msgs_b),
            "common": common,
            "added": added[:50],
            "removed": removed[:50],
            "changed": changed[:50],
        },
        "tools": {
            "added": sorted(set(tools_b) - set(tools_a))[:50],
            "removed": sorted(set(tools_a) - set(tools_b))[:50],
            "changed": [],
        },
        "summary": {
            "params": len(params),
            "system": 0,
            "added": len(added),
            "removed": len(removed),
            "changed": len(changed),
            "tools": len(set(tools_b) - set(tools_a)) + len(set(tools_a) - set(tools_b)),
        },
        "from_digest": True,
    }


def _body_of(turn_row):
    req = turn_row.get("request")
    if isinstance(req, dict):
        body = req.get("upstream_body")
        if body is None:
            body = req.get("body")
        if body is not None:
            return body
    return None


def diff(before_turn_id, after_turn_id, usage_dir=None):
    """Structural diff between two turns, falling back to `request_digest` if truncated."""
    a = get_turn(before_turn_id, usage_dir=usage_dir)
    b = get_turn(after_turn_id, usage_dir=usage_dir)
    if not a or not b:
        return None

    digest_a = a.get("request_digest")
    digest_b = b.get("request_digest")
    if a.get("truncated") or b.get("truncated"):
        if isinstance(digest_a, dict) and isinstance(digest_b, dict):
            return _diff_from_digest(digest_a, digest_b, a, b)

    body_a, body_b = _body_of(a), _body_of(b)
    if (body_a is None or body_b is None) and isinstance(digest_a, dict) and isinstance(digest_b, dict):
        return _diff_from_digest(digest_a, digest_b, a, b)

    params_a, params_b = _param_view(body_a), _param_view(body_b)
    params = [
        {"key": k, "before": params_a.get(k), "after": params_b.get(k)}
        for k in sorted(set(params_a) | set(params_b))
        if params_a.get(k) != params_b.get(k)
    ]

    sys_a, sys_b = _system_text(body_a), _system_text(body_b)
    system = {
        "changed": sys_a != sys_b,
        "before_chars": len(sys_a),
        "after_chars": len(sys_b),
        "before": _preview(sys_a, 400),
        "after": _preview(sys_b, 400),
    }

    msgs_a = [_msg_view(m) for m in _messages(body_a)]
    msgs_b = [_msg_view(m) for m in _messages(body_b)]
    common = min(len(msgs_a), len(msgs_b))
    changed = [
        {
            "index": i,
            "role": msgs_b[i]["role"],
            "before": msgs_a[i]["preview"],
            "after": msgs_b[i]["preview"],
        }
        for i in range(common)
        if msgs_a[i] != msgs_b[i]
    ]
    added = [
        {
            "index": i,
            "role": msgs_b[i]["role"],
            "preview": msgs_b[i]["preview"],
            "chars": msgs_b[i]["chars"],
        }
        for i in range(common, len(msgs_b))
    ]
    removed = [
        {
            "index": i,
            "role": msgs_a[i]["role"],
            "preview": msgs_a[i]["preview"],
        }
        for i in range(common, len(msgs_a))
    ]

    tools_a, tools_b = _tool_map(body_a), _tool_map(body_b)
    tools = {
        "added": sorted(set(tools_b) - set(tools_a))[:50],
        "removed": sorted(set(tools_a) - set(tools_b))[:50],
        "changed": [
            {"name": name, "before": tools_a[name][:200], "after": tools_b[name][:200]}
            for name in sorted(set(tools_a) & set(tools_b))
            if tools_a[name] != tools_b[name]
        ][:50],
    }

    return {
        "before": {"id": a["id"], "seq": a["seq"], "ts": a["ts"], "model": a["model"]},
        "after": {"id": b["id"], "seq": b["seq"], "ts": b["ts"], "model": b["model"]},
        "params": params,
        "system": system,
        "messages": {
            "before_total": len(msgs_a),
            "after_total": len(msgs_b),
            "common": common,
            "added": added[:50],
            "removed": removed[:50],
            "changed": changed[:50],
        },
        "tools": tools,
        "summary": {
            "params": len(params),
            "system": 0 if not system["changed"] else 1,
            "added": len(added),
            "removed": len(removed),
            "changed": len(changed),
            "tools": len(tools["added"]) + len(tools["removed"]) + len(tools["changed"]),
        },
        "from_digest": False,
    }


# ---------------------------------------------------------------------------
# Self-contained static HTML export (no <script>, no external resources)
# ---------------------------------------------------------------------------

_EXPORT_CSS = """
:root{color-scheme:light dark}
body{margin:0;padding:24px;font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",
"PingFang SC","Microsoft YaHei",sans-serif;background:#f6f7f9;color:#1a1a1a}
h1{font-size:20px;margin:0 0 4px}h2{font-size:15px;margin:24px 0 8px}
.meta{color:#666;font-size:12px;margin-bottom:16px}
.turn{background:#fff;border:1px solid #e3e5e8;border-radius:10px;margin:10px 0;overflow:hidden}
.turn>summary{cursor:pointer;padding:10px 14px;font-weight:600;list-style:none}
.turn>summary::-webkit-details-marker{display:none}
.row{display:flex;gap:10px;flex-wrap:wrap;padding:0 14px 10px;font-size:12px;color:#555}
.tag{background:#eef1f5;border-radius:999px;padding:1px 8px}
pre{margin:0;padding:12px 14px;background:#fbfbfd;border-top:1px solid #eee;
overflow:auto;max-height:480px;font:12px/1.55 ui-monospace,SFMono-Regular,Menlo,monospace;
white-space:pre-wrap;word-break:break-word}
.err{color:#b42318}
@media (prefers-color-scheme:dark){
body{background:#111;color:#e7e7e7}.turn{background:#1a1a1a;border-color:#2c2c2c}
pre{background:#141414;border-color:#262626;color:#cfcfcf}.meta{color:#9a9a9a}
.tag{background:#242424;color:#c9c9c9}
}
"""


def _esc(value):
    return html.escape("" if value is None else str(value), quote=True)


def export_html(session_id, usage_dir=None):
    """Export one session as self-contained static HTML (no scripts, all values escaped)."""
    data = get_session(session_id, usage_dir=usage_dir)
    if not data:
        return None
    parts = [
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
        f"<title>WorkBuddy Trace #{_esc(data['id'])}</title>",
        f"<style>{_EXPORT_CSS}</style></head><body>",
        f"<h1>调用抓包 #{_esc(data['id'])}</h1>",
        f'<div class="meta">客户端 {_esc(data["client"])} · 协议 '
        f'{_esc(data["protocol"])} · 模型 {_esc(data["model"])} · '
        f'{len(data["items"])} 轮 · '
        f'Token 入 {_esc(data["prompt_tokens"])} / 出 {_esc(data["completion_tokens"])}</div>',
    ]
    for item in data["items"]:
        full = get_turn(item["id"], usage_dir=usage_dir) or {}
        recon = full.get("recon") or {}
        req = full.get("request") or {}
        req_body = (req.get("upstream_body") if isinstance(req, dict) else None)
        if req_body is None and isinstance(req, dict):
            req_body = req.get("body")
        trunc_label = " · 截断" if item["truncated"] else ""
        parts.append('<details class="turn">')
        parts.append(
            f"<summary>#{_esc(item['seq'])} · {_esc(item['model'])} · "
            f"HTTP {_esc(item['status'])} · {_esc(item['latency_ms'])} ms"
            f"{trunc_label}</summary>"
        )
        parts.append(
            '<div class="row">'
            f'<span class="tag">路径 {_esc(redact_path(item.get("path") or ""))}</span>'
            f'<span class="tag">入 {_esc(item["prompt_tokens"] or 0)}</span>'
            f'<span class="tag">出 {_esc(item["completion_tokens"] or 0)}</span>'
            f'<span class="tag">首字 {_esc(item["first_token_ms"] if item["first_token_ms"] is not None else "—")} ms</span>'
            f'<span class="tag">请求 {_esc(item["request_bytes"])} B</span>'
            f'<span class="tag">响应 {_esc(item["response_bytes"])} B</span>'
            "</div>"
        )
        if item["error"]:
            parts.append(f'<pre class="err">{_esc(item["error"])}</pre>')
        recon_content = recon.get("content") or recon.get("text") or ""
        if recon.get("reasoning"):
            parts.append(
                "<pre><strong>推理过程</strong>\n"
                f"{_esc(recon.get('reasoning') or '')}</pre>"
            )
        if recon_content:
            parts.append(
                "<pre><strong>模型输出</strong>\n"
                f"{_esc(recon_content)}</pre>"
            )
        if recon.get("tool_calls"):
            parts.append(
                "<pre><strong>工具调用</strong>\n"
                f"{_esc(json.dumps(recon['tool_calls'], ensure_ascii=False, indent=2))}</pre>"
            )
        client_recon = full.get("client_recon") or {}
        client_text_out = client_recon.get("content") or client_recon.get("text") or ""
        if not full.get("passthrough") and client_text_out:
            parts.append(
                "<pre><strong>客户端收到的文本</strong>\n"
                f"{_esc(client_text_out)}</pre>"
            )
        if req is not None:
            parts.append(
                "<pre><strong>请求</strong>\n"
                f"{_esc(json.dumps(req, ensure_ascii=False, indent=2, default=str)[:20000])}</pre>"
            )
        elif full.get("request_raw"):
            parts.append(
                "<pre><strong>请求（截断原文）</strong>\n"
                f"{_esc(str(full['request_raw'])[:20000])}</pre>"
            )
        elif req_body is not None:
            parts.append(
                "<pre><strong>请求体</strong>\n"
                f"{_esc(json.dumps(req_body, ensure_ascii=False, indent=2, default=str)[:20000])}</pre>"
            )
        raw_resp = full.get("response_raw") or full.get("response_text")
        if raw_resp:
            parts.append(
                "<pre><strong>上游原文</strong>\n"
                f"{_esc(str(raw_resp)[:20000])}</pre>"
            )
        parts.append("</details>")
    parts.append("</body></html>")
    return "".join(parts)
