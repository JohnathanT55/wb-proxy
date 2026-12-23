#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wb_watchdog.py — Upstream page/API structural change monitor (Phase 4C / P4-C1 / L2-5)."""
import difflib
import hashlib
import ipaddress
import json
import os
import re
import smtplib
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from html.parser import HTMLParser

STATE_FILENAME = "watchdog_state.json"
MAX_FETCH_BYTES = 512 * 1024
FETCH_TIMEOUT_SECONDS = 15
MAX_REDIRECTS = 5
MAX_HISTORY = 50
MAX_DIFF_LINES = 80
SECRET_MASK = "***"

DEFAULT_TARGETS = [
    "https://www.workbuddy.cn/",
    "https://www.codebuddy.cn/",
]
DEFAULT_GITHUB_REPOS = [
    "ithtelab/workbuddy-manager",
]
_GH_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_GH_CRITICAL_KEYWORDS = (
    "11-128", "11140", "12403", "12153", "capacityunit", "风控", "封禁", "渠道校验",
)
_GH_WARNING_KEYWORDS = (
    "11101", "11102", "6020", "6004", "401", "429", "ua", "user-agent",
    "stream", "流式", "保活", "需重登", "积分", "补偿", "credit", "refresh",
)

_API_PATH_RE = re.compile(r"/(?:v[1-9]|billing|auth|console|api)/[A-Za-z0-9_./-]{2,80}")
_ASSET_HASH_RE = re.compile(r"([A-Za-z0-9_-]+)[.-][0-9a-fA-F]{6,32}(\.(?:js|mjs|css))")
_NONCE_TS_RE = re.compile(r"(?:nonce|timestamp|ts|buildTime|_t)=\"?[A-Za-z0-9_-]+\"?")
_AUTH_BILLING_KEYWORDS = (
    "/auth", "/login", "/oauth", "/billing", "/compensation",
    "/trial", "/checkin", "token", "quota", "credit",
)

_lock = threading.Lock()


def default_config():
    return {
        "enabled": False,
        "interval_hours": 12,
        "targets": list(DEFAULT_TARGETS),
        "check_compensation": True,
        "github_releases": {
            "enabled": False,
            "repos": list(DEFAULT_GITHUB_REPOS),
        },
        "llm": {
            "enabled": False,
            "base_url": "",
            "model": "",
            "api_key": "",
        },
        "smtp": {
            "enabled": False,
            "host": "",
            "port": 587,
            "use_ssl": False,
            "starttls": True,
            "username": "",
            "password": "",
            "from_addr": "",
            "to_addr": "",
        },
        "astrbot": {
            "enabled": False,
            "webhook_url": "",
            "token": "",
            "target_id": "",
        },
    }


def _merge_secret(existing_value, incoming_value, clear_flag=False):
    if clear_flag:
        return ""
    if incoming_value is None:
        return str(existing_value or "")
    text = str(incoming_value).strip()
    if text == "" or text == SECRET_MASK:
        return str(existing_value or "")
    return text


def normalize_config(raw, existing=None):
    base = default_config()
    prev = existing if isinstance(existing, dict) else {}
    src = raw if isinstance(raw, dict) else {}

    out = dict(base)
    out["enabled"] = bool(src.get("enabled", prev.get("enabled", False)))
    try:
        interval = int(src.get("interval_hours", prev.get("interval_hours", 12)))
    except (TypeError, ValueError):
        interval = 12
    out["interval_hours"] = max(1, min(168, interval))

    raw_targets = src.get("targets", prev.get("targets", DEFAULT_TARGETS))
    if isinstance(raw_targets, str):
        raw_targets = [line.strip() for line in raw_targets.replace(",", "\n").splitlines()]
    targets = []
    for item in (raw_targets if isinstance(raw_targets, list) else []):
        u = str(item or "").strip()
        if u and u not in targets:
            parsed = urllib.parse.urlparse(u)
            if parsed.scheme in ("http", "https") and parsed.netloc:
                targets.append(u)
        if len(targets) >= 20:
            break
    out["targets"] = targets or list(DEFAULT_TARGETS)
    out["check_compensation"] = bool(src.get("check_compensation", prev.get("check_compensation", True)))

    prev_gh = prev.get("github_releases") if isinstance(prev.get("github_releases"), dict) else {}
    src_gh = src.get("github_releases") if isinstance(src.get("github_releases"), dict) else {}
    raw_repos = src_gh.get("repos", prev_gh.get("repos", DEFAULT_GITHUB_REPOS))
    if isinstance(raw_repos, str):
        raw_repos = [line.strip() for line in raw_repos.replace(",", "\n").splitlines()]
    gh_repos = []
    for item in (raw_repos if isinstance(raw_repos, list) else []):
        val = str(item or "").strip()
        if val.startswith(("https://github.com/", "http://github.com/")):
            val = val.split("github.com/", 1)[1].strip("/")
        if val.endswith(".git"):
            val = val[:-4]
        if _GH_REPO_RE.fullmatch(val) and val not in gh_repos:
            gh_repos.append(val)
        if len(gh_repos) >= 10:
            break
    out["github_releases"] = {
        "enabled": bool(src_gh.get("enabled", prev_gh.get("enabled", False))),
        "repos": gh_repos or list(DEFAULT_GITHUB_REPOS),
    }

    prev_llm = prev.get("llm") if isinstance(prev.get("llm"), dict) else {}
    src_llm = src.get("llm") if isinstance(src.get("llm"), dict) else {}
    out["llm"] = {
        "enabled": bool(src_llm.get("enabled", prev_llm.get("enabled", False))),
        "base_url": str(src_llm.get("base_url", prev_llm.get("base_url", "")) or "").strip(),
        "model": str(src_llm.get("model", prev_llm.get("model", "")) or "").strip(),
        "api_key": _merge_secret(
            prev_llm.get("api_key", ""),
            src_llm.get("api_key") if "api_key" in src_llm else None,
            clear_flag=bool(src_llm.get("clear_api_key")),
        ),
    }

    prev_smtp = prev.get("smtp") if isinstance(prev.get("smtp"), dict) else {}
    src_smtp = src.get("smtp") if isinstance(src.get("smtp"), dict) else {}
    try:
        smtp_port = int(src_smtp.get("port", prev_smtp.get("port", 587)))
    except (TypeError, ValueError):
        smtp_port = 587
    out["smtp"] = {
        "enabled": bool(src_smtp.get("enabled", prev_smtp.get("enabled", False))),
        "host": str(src_smtp.get("host", prev_smtp.get("host", "")) or "").strip(),
        "port": max(1, min(65535, smtp_port)),
        "use_ssl": bool(src_smtp.get("use_ssl", prev_smtp.get("use_ssl", False))),
        "starttls": bool(src_smtp.get("starttls", prev_smtp.get("starttls", True))),
        "username": str(src_smtp.get("username", prev_smtp.get("username", "")) or "").strip(),
        "password": _merge_secret(
            prev_smtp.get("password", ""),
            src_smtp.get("password") if "password" in src_smtp else None,
            clear_flag=bool(src_smtp.get("clear_password")),
        ),
        "from_addr": str(src_smtp.get("from_addr", prev_smtp.get("from_addr", "")) or "").strip(),
        "to_addr": str(src_smtp.get("to_addr", prev_smtp.get("to_addr", "")) or "").strip(),
    }

    prev_bot = prev.get("astrbot") if isinstance(prev.get("astrbot"), dict) else {}
    src_bot = src.get("astrbot") if isinstance(src.get("astrbot"), dict) else {}
    out["astrbot"] = {
        "enabled": bool(src_bot.get("enabled", prev_bot.get("enabled", False))),
        "webhook_url": str(src_bot.get("webhook_url", prev_bot.get("webhook_url", "")) or "").strip(),
        "token": _merge_secret(
            prev_bot.get("token", ""),
            src_bot.get("token") if "token" in src_bot else None,
            clear_flag=bool(src_bot.get("clear_token")),
        ),
        "target_id": str(src_bot.get("target_id", prev_bot.get("target_id", "")) or "").strip(),
    }
    return out


def public_config(cfg):
    full = normalize_config(cfg, existing=cfg)
    llm = dict(full["llm"])
    has_llm_key = bool(llm.get("api_key"))
    llm["api_key"] = SECRET_MASK if has_llm_key else ""
    llm["has_api_key"] = has_llm_key

    smtp = dict(full["smtp"])
    has_smtp_pw = bool(smtp.get("password"))
    smtp["password"] = SECRET_MASK if has_smtp_pw else ""
    smtp["has_password"] = has_smtp_pw

    bot = dict(full["astrbot"])
    has_bot_tok = bool(bot.get("token"))
    bot["token"] = SECRET_MASK if has_bot_tok else ""
    bot["has_token"] = has_bot_tok

    out = dict(full)
    out["llm"] = llm
    out["smtp"] = smtp
    out["astrbot"] = bot
    return out


# ---------------------------------------------------------------- SSRF safety

class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _is_forbidden_ip(ip_obj):
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_public_url(url, resolver=None):
    """Validate URL scheme and confirm every resolved IP is globally routable."""
    parsed = urllib.parse.urlparse(str(url or "").strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"unsupported URL scheme: {parsed.scheme!r}")
    host = parsed.hostname
    if not host:
        raise ValueError("URL missing hostname")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)

    # Reject literal IP addresses directly if non-public.
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if _is_forbidden_ip(literal):
            raise ValueError(f"blocked non-public IP: {literal}")
        return parsed.geturl()

    lookup = resolver or socket.getaddrinfo
    try:
        infos = lookup(host, port, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise ValueError(f"DNS resolution failed for {host}: {exc}") from exc
    if not infos:
        raise ValueError(f"DNS returned no addresses for {host}")
    for info in infos:
        addr = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(addr.split("%", 1)[0])
        except ValueError as exc:
            raise ValueError(f"invalid resolved IP for {host}: {addr!r}") from exc
        if _is_forbidden_ip(ip_obj):
            raise ValueError(f"blocked non-public address {ip_obj} for {host}")
    return parsed.geturl()


def safe_fetch_url(url, timeout=FETCH_TIMEOUT_SECONDS, max_bytes=MAX_FETCH_BYTES,
                   resolver=None, opener=None):
    """Fetch a public HTTP(S) URL with per-hop SSRF validation and bounded body size."""
    current = validate_public_url(url, resolver=resolver)
    client = opener or urllib.request.build_opener(_NoRedirectHandler())
    headers = {
        "User-Agent": "wb-proxy-watchdog/1.0",
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.5",
    }
    for _hop in range(MAX_REDIRECTS + 1):
        req = urllib.request.Request(current, headers=headers, method="GET")
        try:
            with client.open(req, timeout=timeout) as resp:
                status = int(getattr(resp, "status", None) or resp.getcode() or 200)
                ctype = str(resp.headers.get("Content-Type") or "")
                body = resp.read(max_bytes + 1)
                if len(body) > max_bytes:
                    body = body[:max_bytes]
                return {
                    "url": current,
                    "status": status,
                    "content_type": ctype,
                    "body": body.decode("utf-8", "replace"),
                }
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                loc = exc.headers.get("Location") if exc.headers else ""
                if not loc:
                    raise ValueError(f"redirect {exc.code} missing Location") from exc
                next_url = urllib.parse.urljoin(current, loc)
                current = validate_public_url(next_url, resolver=resolver)
                continue
            raise
    raise ValueError(f"too many redirects (> {MAX_REDIRECTS})")


# ---------------------------------------------------------------- Fingerprint & Diff

class _StructureParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title_parts = []
        self.headings = []
        self.labels = []
        self.assets = []
        self._in_title = False
        self._in_heading = False
        self._in_label = False
        self._buf = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "title":
            self._in_title = True
        elif t in ("h1", "h2", "h3"):
            self._in_heading = True
            self._buf = []
        elif t in ("nav", "a", "button"):
            self._in_label = True
            self._buf = []
        elif t == "script" and attr_map.get("src"):
            self.assets.append(attr_map["src"])
        elif t == "link" and "stylesheet" in attr_map.get("rel", "").lower() and attr_map.get("href"):
            self.assets.append(attr_map["href"])

    def handle_endtag(self, tag):
        t = tag.lower()
        if t == "title":
            self._in_title = False
        elif t in ("h1", "h2", "h3") and self._in_heading:
            self._in_heading = False
            text = _clean_text("".join(self._buf))
            if text:
                self.headings.append(text[:80])
            self._buf = []
        elif t in ("nav", "a", "button") and self._in_label:
            self._in_label = False
            text = _clean_text("".join(self._buf))
            if text and len(text) <= 40:
                self.labels.append(text)
            self._buf = []

    def handle_data(self, data):
        if self._in_title:
            self.title_parts.append(data)
        if self._in_heading or self._in_label:
            self._buf.append(data)


def _clean_text(text):
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _normalize_asset_name(url_or_path):
    parsed = urllib.parse.urlparse(str(url_or_path or ""))
    base = os.path.basename(parsed.path)
    if not base:
        return ""
    return _ASSET_HASH_RE.sub(r"\1.<hash>\2", base)


def _json_schema_paths(obj, prefix="$", out=None):
    if out is None:
        out = set()
    if isinstance(obj, dict):
        if not obj:
            out.add(f"{prefix}:object")
        for key in sorted(obj.keys()):
            _json_schema_paths(obj[key], f"{prefix}.{key}", out)
    elif isinstance(obj, list):
        if not obj:
            out.add(f"{prefix}[]:array")
        else:
            for item in obj[:5]:
                _json_schema_paths(item, f"{prefix}[]", out)
    else:
        out.add(f"{prefix}:{type(obj).__name__}")
    return out


def extract_structural_fingerprint(content, content_type=""):
    """Build a noise-resistant structural fingerprint for HTML or JSON payloads."""
    raw = str(content or "")
    ctype = str(content_type or "").lower()
    is_json = "json" in ctype or raw.lstrip().startswith(("{", "["))
    if is_json:
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if parsed is not None:
            paths = sorted(_json_schema_paths(parsed))
            api_paths = sorted({m.group(0).rstrip("/") for m in _API_PATH_RE.finditer(raw)})
            canonical_lines = ["kind: json"] + [f"key: {p}" for p in paths] + [f"api: {a}" for a in api_paths]
            canonical = "\n".join(canonical_lines)
            return {
                "kind": "json",
                "hash": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
                "canonical": canonical,
                "api_paths": api_paths,
                "assets": [],
            }

    cleaned_html = _NONCE_TS_RE.sub("", raw)
    parser = _StructureParser()
    try:
        parser.feed(cleaned_html)
    except Exception:
        pass
    title = _clean_text("".join(parser.title_parts))[:120]
    headings = sorted(set(parser.headings))[:50]
    labels = sorted(set(parser.labels))[:60]
    assets = sorted({name for name in (_normalize_asset_name(a) for a in parser.assets) if name})[:60]
    api_paths = sorted({m.group(0).rstrip("/") for m in _API_PATH_RE.finditer(cleaned_html)})[:80]

    canonical_lines = ["kind: html"]
    if title:
        canonical_lines.append(f"title: {title}")
    canonical_lines.extend(f"h: {h}" for h in headings)
    canonical_lines.extend(f"nav: {lbl}" for lbl in labels)
    canonical_lines.extend(f"asset: {a}" for a in assets)
    canonical_lines.extend(f"api: {p}" for p in api_paths)
    canonical = "\n".join(canonical_lines)
    return {
        "kind": "html",
        "hash": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "canonical": canonical,
        "api_paths": api_paths,
        "assets": assets,
    }


def diff_fingerprints(old_fp, new_fp):
    old_text = str((old_fp or {}).get("canonical") or "")
    new_text = str((new_fp or {}).get("canonical") or "")
    if (old_fp or {}).get("hash") == (new_fp or {}).get("hash"):
        return {"changed": False, "diff": "", "added_lines": [], "removed_lines": []}
    lines = list(difflib.unified_diff(
        old_text.splitlines(), new_text.splitlines(),
        fromfile="baseline", tofile="current", lineterm="",
    ))
    capped = lines[:MAX_DIFF_LINES]
    added = [ln[1:] for ln in lines if ln.startswith("+") and not ln.startswith("+++")]
    removed = [ln[1:] for ln in lines if ln.startswith("-") and not ln.startswith("---")]
    return {
        "changed": True,
        "diff": "\n".join(capped),
        "added_lines": added,
        "removed_lines": removed,
    }


def _rule_analyze(diff_info):
    if not diff_info.get("changed"):
        return {"severity": "info", "summary": "结构指纹无变化", "engine": "rules"}
    added = diff_info.get("added_lines") or []
    removed = diff_info.get("removed_lines") or []
    api_delta = [ln for ln in (added + removed) if ln.startswith("api:")]
    asset_delta = [ln for ln in (added + removed) if ln.startswith("asset:")]
    kw_hits = [
        ln for ln in (added + removed)
        if any(kw in ln.lower() for kw in _AUTH_BILLING_KEYWORDS)
    ]
    if api_delta and any(ln.startswith("api:") for ln in removed):
        severity = "critical"
        summary = f"检测到上游 API 路径变更/下线（新增/移除 {len(api_delta)} 条）"
    elif api_delta or kw_hits:
        severity = "warning"
        summary = f"检测到关键结构变更（API 变动 {len(api_delta)}，关键词变动 {len(kw_hits)}）"
    elif asset_delta:
        severity = "info"
        summary = f"检测到前端资源文件变化（{len(asset_delta)} 项）"
    else:
        severity = "info"
        summary = f"检测到页面文案/导航结构微调（+{len(added)} / -{len(removed)}）"
    return {"severity": severity, "summary": summary, "engine": "rules"}


def analyze_diff(target_url, diff_info, llm_config=None, llm_poster=None):
    """Classify diff via deterministic rules, optionally enriched by an OpenAI-compatible LLM."""
    result = _rule_analyze(diff_info)
    if not diff_info.get("changed"):
        return result
    llm = llm_config if isinstance(llm_config, dict) else {}
    if not llm.get("enabled"):
        return result
    base_url = str(llm.get("base_url") or "").strip().rstrip("/")
    model = str(llm.get("model") or "").strip()
    if not base_url or not model:
        return result
    endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    prompt = (
        f"请简要判断以下上游页面/接口结构变更对 WorkBuddy 反代的风险等级"
        f"（info/warning/critical）与一句话结论。\nURL: {target_url}\nDiff:\n{diff_info.get('diff', '')[:3000]}"
    )
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 200,
    }
    headers = {"Content-Type": "application/json"}
    if llm.get("api_key"):
        headers["Authorization"] = f"Bearer {llm['api_key']}"
    try:
        if llm_poster is not None:
            resp_json = llm_poster(endpoint, payload, headers, 20)
        else:
            req = urllib.request.Request(
                endpoint,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                resp_json = json.loads(resp.read(65536).decode("utf-8", "replace"))
        choices = resp_json.get("choices") or []
        text = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
        if text:
            result = dict(result)
            result["llm_summary"] = text[:500]
            result["engine"] = "rules+llm"
    except Exception as exc:
        result = dict(result)
        result["llm_error"] = str(exc)[:200]
    return result


# ---------------------------------------------------------------- Notifications

def send_notifications(title, severity, message, config, smtp_factory=None, http_poster=None):
    """Send Watchdog alerts via configured SMTP and/or QQ AstrBot webhook."""
    cfg = normalize_config(config, existing=config)
    sent = {}

    smtp_cfg = cfg["smtp"]
    if smtp_cfg.get("enabled") and smtp_cfg.get("host") and smtp_cfg.get("to_addr"):
        try:
            msg = EmailMessage()
            msg["Subject"] = f"[wb-proxy][{severity.upper()}] {title}"
            msg["From"] = smtp_cfg.get("from_addr") or smtp_cfg.get("username") or "wb-proxy@local"
            msg["To"] = smtp_cfg["to_addr"]
            msg.set_content(message)
            if smtp_factory is not None:
                client = smtp_factory(smtp_cfg)
            elif smtp_cfg.get("use_ssl"):
                client = smtplib.SMTP_SSL(smtp_cfg["host"], smtp_cfg["port"], timeout=15)
            else:
                client = smtplib.SMTP(smtp_cfg["host"], smtp_cfg["port"], timeout=15)
            with client:
                if not smtp_cfg.get("use_ssl") and smtp_cfg.get("starttls"):
                    client.starttls()
                if smtp_cfg.get("username") and smtp_cfg.get("password"):
                    client.login(smtp_cfg["username"], smtp_cfg["password"])
                client.send_message(msg)
            sent["smtp"] = {"ok": True}
        except Exception as exc:
            sent["smtp"] = {"ok": False, "error": str(exc)[:200]}

    bot_cfg = cfg["astrbot"]
    if bot_cfg.get("enabled") and bot_cfg.get("webhook_url"):
        try:
            parsed = urllib.parse.urlparse(bot_cfg["webhook_url"])
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError("invalid AstrBot webhook URL scheme")
            body = {
                "title": title,
                "severity": severity,
                "message": message,
                "target_id": bot_cfg.get("target_id") or "",
            }
            headers = {"Content-Type": "application/json"}
            if bot_cfg.get("token"):
                headers["Authorization"] = f"Bearer {bot_cfg['token']}"
            if http_poster is not None:
                http_poster(bot_cfg["webhook_url"], body, headers, 15)
            else:
                req = urllib.request.Request(
                    bot_cfg["webhook_url"],
                    data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=15) as resp:
                    resp.read(4096)
            sent["astrbot"] = {"ok": True}
        except Exception as exc:
            sent["astrbot"] = {"ok": False, "error": str(exc)[:200]}

    return sent


# ---------------------------------------------------------------- Persistence & Runner

def _state_path(accounts_dir):
    return os.path.join(accounts_dir, STATE_FILENAME) if accounts_dir else ""


def load_state(accounts_dir):
    path = _state_path(accounts_dir)
    if not path or not os.path.isfile(path):
        return {
            "baselines": {},
            "github_releases": {},
            "pending": {},
            "history": [],
            "last_run_at": 0.0,
            "last_compensation": None,
        }
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            raise ValueError("bad state")
        raw.setdefault("baselines", {})
        raw.setdefault("github_releases", {})
        raw.setdefault("pending", {})
        raw.setdefault("history", [])
        raw.setdefault("last_run_at", 0.0)
        raw.setdefault("last_compensation", None)
        return raw
    except (OSError, ValueError, TypeError):
        return {
            "baselines": {},
            "github_releases": {},
            "pending": {},
            "history": [],
            "last_run_at": 0.0,
            "last_compensation": None,
        }


def _save_state(accounts_dir, state):
    path = _state_path(accounts_dir)
    if not path:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    state["history"] = list(state.get("history") or [])[-MAX_HISTORY:]
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _pick_cn_account(pool):
    if pool is None:
        return None
    accounts = getattr(pool, "accounts", None)
    if callable(accounts):
        accounts = accounts()
    for acc in (accounts or []):
        if getattr(acc, "realm", "") == "cn" and getattr(acc, "enabled", True) and getattr(acc, "access_token", ""):
            if not getattr(acc, "is_api_key", False):
                return acc
    return None


def _classify_github_release(tag, name, body):
    text = f"{tag}\n{name}\n{body}".lower()
    crit = [kw for kw in _GH_CRITICAL_KEYWORDS if kw in text]
    warn = [kw for kw in _GH_WARNING_KEYWORDS if kw in text]
    if crit:
        return "critical", f"新版本 {tag} 涉及高优协议/风控改动（命中: {', '.join(crit[:4])}）"
    if warn:
        return "warning", f"新版本 {tag} 涉及稳定性/兼容改动（命中: {', '.join(warn[:4])}）"
    return "info", f"参照仓库发布新版本 {tag}"


def fetch_github_latest_release(repo, fetcher=None):
    """Fetch latest GitHub release metadata for an owner/repo using SSRF-safe fetcher."""
    repo = str(repo or "").strip()
    if not _GH_REPO_RE.fullmatch(repo):
        raise ValueError(f"invalid GitHub repository: {repo!r}")
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    do_fetch = fetcher or safe_fetch_url
    fetched = do_fetch(url)
    data = json.loads(fetched.get("body") or "{}")
    if not isinstance(data, dict) or not data.get("tag_name"):
        raise ValueError(f"missing tag_name in release response for {repo}")
    tag = str(data.get("tag_name") or "").strip()
    return {
        "repo": repo,
        "tag": tag,
        "name": str(data.get("name") or tag).strip(),
        "published_at": str(data.get("published_at") or "").strip(),
        "url": str(data.get("html_url") or f"https://github.com/{repo}/releases/tag/{tag}").strip(),
        "body": str(data.get("body") or "").strip()[:1200],
    }


def run_check(accounts_dir, config, pool=None, fetcher=None, llm_poster=None,
              comp_checker=None, notify_fn=None, now=None):
    """Execute one Watchdog sweep across configured targets plus read-only compensation probe."""
    cfg = normalize_config(config, existing=config)
    ts = float(now if now is not None else time.time())
    do_fetch = fetcher or safe_fetch_url
    do_notify = notify_fn or send_notifications

    with _lock:
        state = load_state(accounts_dir)

    findings = []
    alerts = []
    for url in cfg["targets"]:
        try:
            fetched = do_fetch(url)
            fp = extract_structural_fingerprint(fetched.get("body", ""), fetched.get("content_type", ""))
        except Exception as exc:
            findings.append({"url": url, "ok": False, "changed": False, "error": str(exc)[:300]})
            continue

        baseline = state["baselines"].get(url)
        if not baseline:
            # First observation establishes the baseline automatically.
            state["baselines"][url] = {"hash": fp["hash"], "canonical": fp["canonical"], "updated_at": ts}
            state["pending"].pop(url, None)
            findings.append({"url": url, "ok": True, "changed": False, "initialized": True, "hash": fp["hash"]})
            continue

        diff_info = diff_fingerprints(baseline, fp)
        if not diff_info["changed"]:
            state["pending"].pop(url, None)
            findings.append({"url": url, "ok": True, "changed": False, "hash": fp["hash"]})
            continue

        analysis = analyze_diff(url, diff_info, llm_config=cfg["llm"], llm_poster=llm_poster)
        state["pending"][url] = {
            "hash": fp["hash"],
            "canonical": fp["canonical"],
            "diff": diff_info["diff"],
            "analysis": analysis,
            "detected_at": ts,
        }
        entry = {
            "url": url,
            "ok": True,
            "changed": True,
            "hash": fp["hash"],
            "diff": diff_info["diff"],
            "analysis": analysis,
        }
        findings.append(entry)
        alerts.append((analysis["severity"], f"{url}: {analysis['summary']}"))

    gh_findings = []
    gh_cfg = cfg.get("github_releases") or {}
    if gh_cfg.get("enabled"):
        gh_baselines = state.setdefault("github_releases", {})
        for repo in (gh_cfg.get("repos") or []):
            pending_key = f"github:{repo}"
            try:
                rel = fetch_github_latest_release(repo, fetcher=do_fetch)
            except Exception as exc:
                gh_findings.append({"repo": repo, "ok": False, "changed": False, "error": str(exc)[:300]})
                continue
            prev_rel = gh_baselines.get(repo)
            if not prev_rel or not prev_rel.get("tag"):
                gh_baselines[repo] = {
                    "tag": rel["tag"],
                    "name": rel["name"],
                    "published_at": rel["published_at"],
                    "url": rel["url"],
                    "updated_at": ts,
                }
                state["pending"].pop(pending_key, None)
                gh_findings.append({
                    "repo": repo,
                    "ok": True,
                    "changed": False,
                    "initialized": True,
                    "tag": rel["tag"],
                    "url": rel["url"],
                })
                continue
            if rel["tag"] == prev_rel.get("tag"):
                state["pending"].pop(pending_key, None)
                gh_findings.append({
                    "repo": repo,
                    "ok": True,
                    "changed": False,
                    "tag": rel["tag"],
                    "url": rel["url"],
                })
                continue
            sev, summary = _classify_github_release(rel["tag"], rel["name"], rel["body"])
            analysis = {"severity": sev, "summary": summary, "engine": "rules"}
            state["pending"][pending_key] = {
                "kind": "github_release",
                "repo": repo,
                "tag": rel["tag"],
                "prev_tag": prev_rel.get("tag", ""),
                "name": rel["name"],
                "published_at": rel["published_at"],
                "url": rel["url"],
                "analysis": analysis,
                "detected_at": ts,
            }
            gh_findings.append({
                "repo": repo,
                "ok": True,
                "changed": True,
                "prev_tag": prev_rel.get("tag", ""),
                "tag": rel["tag"],
                "url": rel["url"],
                "analysis": analysis,
            })
            alerts.append((
                sev,
                f"GitHub {repo} {prev_rel.get('tag', '')} -> {rel['tag']}: {summary} ({rel['url']})",
            ))

    comp_result = None
    if cfg.get("check_compensation"):
        cn_acc = _pick_cn_account(pool)
        if cn_acc is not None:
            try:
                if comp_checker is not None:
                    comp_result = comp_checker(cn_acc)
                else:
                    import wb_tasks
                    comp_result = wb_tasks.fetch_compensation_status(cn_acc)
                if isinstance(comp_result, dict) and comp_result.get("eligible"):
                    alerts.append(("warning", f"检测到可领取的活动故障补偿: {comp_result.get('msg') or '请前往补偿页确认'}"))
            except Exception as exc:
                comp_result = {"ok": False, "error": str(exc)[:200]}

    notify_result = {}
    if alerts:
        top_sev = "critical" if any(s == "critical" for s, _ in alerts) else (
            "warning" if any(s == "warning" for s, _ in alerts) else "info"
        )
        msg_body = "\n".join(f"- [{s.upper()}] {txt}" for s, txt in alerts)
        notify_result = do_notify("上游改版监控告警", top_sev, msg_body, cfg)

    run_record = {
        "ts": ts,
        "findings": findings,
        "github_releases": gh_findings,
        "changed_count": sum(1 for f in findings if f.get("changed")) + sum(1 for g in gh_findings if g.get("changed")),
        "error_count": sum(1 for f in findings if not f.get("ok")) + sum(1 for g in gh_findings if not g.get("ok")),
        "compensation": comp_result,
        "notifications": notify_result,
    }
    with _lock:
        state["last_run_at"] = ts
        state["last_compensation"] = comp_result
        state["history"].append(run_record)
        _save_state(accounts_dir, state)
    return run_record


def ack_baselines(accounts_dir, url=None, now=None):
    """Promote pending structural fingerprints to baseline."""
    ts = float(now if now is not None else time.time())
    acked = []
    with _lock:
        state = load_state(accounts_dir)
        pending = state.get("pending") or {}
        targets = [url] if url else list(pending.keys())
        for target in targets:
            item = pending.pop(target, None)
            if item:
                if item.get("kind") == "github_release" or str(target).startswith("github:"):
                    repo = item.get("repo") or str(target).split("github:", 1)[-1]
                    state.setdefault("github_releases", {})[repo] = {
                        "tag": item.get("tag", ""),
                        "name": item.get("name", ""),
                        "published_at": item.get("published_at", ""),
                        "url": item.get("url", ""),
                        "updated_at": ts,
                    }
                else:
                    state["baselines"][target] = {
                        "hash": item["hash"],
                        "canonical": item["canonical"],
                        "updated_at": ts,
                    }
                acked.append(target)
        _save_state(accounts_dir, state)
    return {"ok": True, "acked": acked}


def status(accounts_dir, config):
    with _lock:
        state = load_state(accounts_dir)
    return {
        "config": public_config(config),
        "last_run_at": state.get("last_run_at") or 0.0,
        "last_compensation": state.get("last_compensation"),
        "baselines": {
            u: {"hash": b.get("hash", ""), "updated_at": b.get("updated_at", 0.0)}
            for u, b in (state.get("baselines") or {}).items()
        },
        "github_releases": state.get("github_releases") or {},
        "pending": state.get("pending") or {},
        "history": list(reversed(state.get("history") or []))[:20],
    }
