#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wb_notify.py — Unified multi-channel notification center & daily health digest (v2.3.0).

Supports 5 alert channels using Python stdlib only:
- SMTP email
- QQ AstrBot webhook
- Telegram Bot API (sendMessage)
- Bark push notification
- Generic HTTP JSON webhook (optional Bearer token)

Config is persisted in ``settings.json["notify_config"]`` via ``wb_settings``.
Digest deduplication state is persisted in ``<accounts_dir>/notify_state.json``.
"""
import json
import os
import smtplib
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage

import wb_settings
import wb_time

NOTIFY_CONFIG_KEY = "notify_config"
STATE_FILENAME = "notify_state.json"
SECRET_MASK = "***"
HTTP_TIMEOUT_SECONDS = 15

_state_lock = threading.Lock()


def default_config():
    return {
        "realtime_risk_alerts": False,
        "daily_digest": {
            "enabled": False,
            "hour": 9,
            "minute": 30,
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
        "telegram": {
            "enabled": False,
            "bot_token": "",
            "chat_id": "",
        },
        "bark": {
            "enabled": False,
            "url": "",
        },
        "webhook": {
            "enabled": False,
            "url": "",
            "token": "",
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


def _clean_int(value, fallback, low, high):
    if isinstance(value, bool):
        return fallback
    try:
        num = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, num))


def _clean_http_url(value):
    text = str(value or "").strip()
    if not text:
        return ""
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return text
    return ""


def _validate_http_url(value, label="webhook"):
    text = str(value or "").strip()
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"invalid {label} URL scheme (must be http/https)")
    return text


def normalize_config(raw, existing=None):
    prev = existing if isinstance(existing, dict) else {}
    src = raw if isinstance(raw, dict) else {}

    out = default_config()
    out["realtime_risk_alerts"] = bool(
        src.get("realtime_risk_alerts", prev.get("realtime_risk_alerts", False))
    )

    prev_dd = prev.get("daily_digest") if isinstance(prev.get("daily_digest"), dict) else {}
    src_dd = src.get("daily_digest") if isinstance(src.get("daily_digest"), dict) else {}
    prev_hour = _clean_int(prev_dd.get("hour", 9), 9, 0, 23)
    prev_min = _clean_int(prev_dd.get("minute", 30), 30, 0, 59)
    out["daily_digest"] = {
        "enabled": bool(src_dd.get("enabled", prev_dd.get("enabled", False))),
        "hour": _clean_int(src_dd.get("hour", prev_hour), prev_hour, 0, 23),
        "minute": _clean_int(src_dd.get("minute", prev_min), prev_min, 0, 59),
    }

    prev_smtp = prev.get("smtp") if isinstance(prev.get("smtp"), dict) else {}
    src_smtp = src.get("smtp") if isinstance(src.get("smtp"), dict) else {}
    prev_port = _clean_int(prev_smtp.get("port", 587), 587, 1, 65535)
    out["smtp"] = {
        "enabled": bool(src_smtp.get("enabled", prev_smtp.get("enabled", False))),
        "host": str(src_smtp.get("host", prev_smtp.get("host", "")) or "").strip(),
        "port": _clean_int(src_smtp.get("port", prev_port), prev_port, 1, 65535),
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
    raw_bot_url = src_bot["webhook_url"] if "webhook_url" in src_bot else prev_bot.get("webhook_url", "")
    out["astrbot"] = {
        "enabled": bool(src_bot.get("enabled", prev_bot.get("enabled", False))),
        "webhook_url": _clean_http_url(raw_bot_url),
        "token": _merge_secret(
            prev_bot.get("token", ""),
            src_bot.get("token") if "token" in src_bot else None,
            clear_flag=bool(src_bot.get("clear_token")),
        ),
        "target_id": str(src_bot.get("target_id", prev_bot.get("target_id", "")) or "").strip(),
    }

    prev_tg = prev.get("telegram") if isinstance(prev.get("telegram"), dict) else {}
    src_tg = src.get("telegram") if isinstance(src.get("telegram"), dict) else {}
    out["telegram"] = {
        "enabled": bool(src_tg.get("enabled", prev_tg.get("enabled", False))),
        "bot_token": _merge_secret(
            prev_tg.get("bot_token", ""),
            src_tg.get("bot_token") if "bot_token" in src_tg else None,
            clear_flag=bool(src_tg.get("clear_bot_token")),
        ),
        "chat_id": str(src_tg.get("chat_id", prev_tg.get("chat_id", "")) or "").strip(),
    }

    prev_bark = prev.get("bark") if isinstance(prev.get("bark"), dict) else {}
    src_bark = src.get("bark") if isinstance(src.get("bark"), dict) else {}
    raw_bark_url = src_bark["url"] if "url" in src_bark else prev_bark.get("url", "")
    out["bark"] = {
        "enabled": bool(src_bark.get("enabled", prev_bark.get("enabled", False))),
        "url": _clean_http_url(raw_bark_url),
    }

    prev_wh = prev.get("webhook") if isinstance(prev.get("webhook"), dict) else {}
    src_wh = src.get("webhook") if isinstance(src.get("webhook"), dict) else {}
    raw_wh_url = src_wh["url"] if "url" in src_wh else prev_wh.get("url", "")
    out["webhook"] = {
        "enabled": bool(src_wh.get("enabled", prev_wh.get("enabled", False))),
        "url": _clean_http_url(raw_wh_url),
        "token": _merge_secret(
            prev_wh.get("token", ""),
            src_wh.get("token") if "token" in src_wh else None,
            clear_flag=bool(src_wh.get("clear_token")),
        ),
    }

    return out


def public_config(cfg):
    full = normalize_config(cfg, existing=cfg)

    smtp = dict(full["smtp"])
    has_pw = bool(smtp.get("password"))
    smtp["password"] = SECRET_MASK if has_pw else ""
    smtp["has_password"] = has_pw

    bot = dict(full["astrbot"])
    has_bot_tok = bool(bot.get("token"))
    bot["token"] = SECRET_MASK if has_bot_tok else ""
    bot["has_token"] = has_bot_tok

    tg = dict(full["telegram"])
    has_tg_tok = bool(tg.get("bot_token"))
    tg["bot_token"] = SECRET_MASK if has_tg_tok else ""
    tg["has_bot_token"] = has_tg_tok

    bark = dict(full["bark"])

    wh = dict(full["webhook"])
    has_wh_tok = bool(wh.get("token"))
    wh["token"] = SECRET_MASK if has_wh_tok else ""
    wh["has_token"] = has_wh_tok

    return {
        "realtime_risk_alerts": full["realtime_risk_alerts"],
        "daily_digest": dict(full["daily_digest"]),
        "smtp": smtp,
        "astrbot": bot,
        "telegram": tg,
        "bark": bark,
        "webhook": wh,
    }


def load_config(accounts_dir):
    if not accounts_dir:
        return default_config()
    data = wb_settings.load(accounts_dir)
    return normalize_config(data.get(NOTIFY_CONFIG_KEY))


def save_config(accounts_dir, patch):
    if not accounts_dir:
        return normalize_config(patch)
    with wb_settings._lock:
        data = wb_settings.load(accounts_dir)
        existing = normalize_config(data.get(NOTIFY_CONFIG_KEY))
        merged = normalize_config(patch, existing=existing)
        data[NOTIFY_CONFIG_KEY] = merged
        wb_settings.save(accounts_dir, data)
    return merged


# ---------------------------------------------------------------- State

def _state_path(accounts_dir):
    return os.path.join(accounts_dir, STATE_FILENAME) if accounts_dir else ""


def _load_state_unlocked(accounts_dir):
    path = _state_path(accounts_dir)
    default = {"last_digest_date": "", "last_digest_at": 0.0}
    if not path or not os.path.isfile(path):
        return default
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            return default
        date_val = str(raw.get("last_digest_date") or "").strip()
        try:
            at_val = float(raw.get("last_digest_at") or 0.0)
        except (TypeError, ValueError):
            at_val = 0.0
        return {"last_digest_date": date_val, "last_digest_at": at_val}
    except (OSError, ValueError, TypeError):
        return default


def _save_state_unlocked(accounts_dir, state):
    path = _state_path(accounts_dir)
    if not path:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {
        "last_digest_date": str(state.get("last_digest_date") or "").strip(),
        "last_digest_at": float(state.get("last_digest_at") or 0.0),
    }
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def get_state(accounts_dir):
    with _state_lock:
        return _load_state_unlocked(accounts_dir)


# ---------------------------------------------------------------- Alert delivery

def _post_json(url, body, headers, timeout=HTTP_TIMEOUT_SECONDS, http_poster=None):
    if http_poster is not None:
        return http_poster(url, body, headers, timeout)
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(4096)


def _raw_channel_url(config, section, key):
    if not isinstance(config, dict):
        return ""
    sec = config.get(section)
    if not isinstance(sec, dict):
        return ""
    return str(sec.get(key) or "").strip()


def send_alert(title, severity, message, config, smtp_factory=None, http_poster=None):
    """Send an alert across all enabled channels; never raises out of channel errors."""
    cfg = normalize_config(config, existing=config)
    title_s = str(title or "").strip() or "wb-proxy 通知"
    sev_s = str(severity or "info").strip().lower() or "info"
    msg_s = str(message or "")
    sent = {}

    # 1. SMTP
    smtp_cfg = cfg["smtp"]
    if smtp_cfg.get("enabled") and smtp_cfg.get("host") and smtp_cfg.get("to_addr"):
        try:
            msg = EmailMessage()
            msg["Subject"] = f"[wb-proxy][{sev_s.upper()}] {title_s}"
            msg["From"] = smtp_cfg.get("from_addr") or smtp_cfg.get("username") or "wb-proxy@local"
            msg["To"] = smtp_cfg["to_addr"]
            msg.set_content(msg_s)
            if smtp_factory is not None:
                client = smtp_factory(smtp_cfg)
            elif smtp_cfg.get("use_ssl"):
                client = smtplib.SMTP_SSL(smtp_cfg["host"], smtp_cfg["port"], timeout=HTTP_TIMEOUT_SECONDS)
            else:
                client = smtplib.SMTP(smtp_cfg["host"], smtp_cfg["port"], timeout=HTTP_TIMEOUT_SECONDS)
            with client:
                if not smtp_cfg.get("use_ssl") and smtp_cfg.get("starttls"):
                    client.starttls()
                if smtp_cfg.get("username") and smtp_cfg.get("password"):
                    client.login(smtp_cfg["username"], smtp_cfg["password"])
                client.send_message(msg)
            sent["smtp"] = {"ok": True}
        except Exception as exc:
            sent["smtp"] = {"ok": False, "error": str(exc)[:200]}

    # 2. QQ AstrBot webhook
    bot_cfg = cfg["astrbot"]
    bot_raw_url = _raw_channel_url(config, "astrbot", "webhook_url") or bot_cfg.get("webhook_url", "")
    if bot_cfg.get("enabled") and bot_raw_url:
        try:
            bot_url = _validate_http_url(bot_raw_url, "AstrBot webhook")
            body = {
                "title": title_s,
                "severity": sev_s,
                "message": msg_s,
                "target_id": bot_cfg.get("target_id") or "",
            }
            headers = {"Content-Type": "application/json"}
            if bot_cfg.get("token"):
                headers["Authorization"] = f"Bearer {bot_cfg['token']}"
            _post_json(bot_url, body, headers, HTTP_TIMEOUT_SECONDS, http_poster=http_poster)
            sent["astrbot"] = {"ok": True}
        except Exception as exc:
            sent["astrbot"] = {"ok": False, "error": str(exc)[:200]}

    # 3. Telegram Bot API
    tg_cfg = cfg["telegram"]
    if tg_cfg.get("enabled") and tg_cfg.get("bot_token") and tg_cfg.get("chat_id"):
        token = tg_cfg["bot_token"]
        try:
            tg_url = f"https://api.telegram.org/bot{token}/sendMessage"
            body = {
                "chat_id": tg_cfg["chat_id"],
                "text": f"[wb-proxy][{sev_s.upper()}] {title_s}\n\n{msg_s}",
                "disable_web_page_preview": True,
            }
            headers = {"Content-Type": "application/json"}
            _post_json(tg_url, body, headers, HTTP_TIMEOUT_SECONDS, http_poster=http_poster)
            sent["telegram"] = {"ok": True}
        except Exception as exc:
            err_msg = str(exc).replace(token, SECRET_MASK)
            sent["telegram"] = {"ok": False, "error": err_msg[:200]}

    # 4. Bark push
    bark_cfg = cfg["bark"]
    bark_raw_url = _raw_channel_url(config, "bark", "url") or bark_cfg.get("url", "")
    if bark_cfg.get("enabled") and bark_raw_url:
        try:
            bark_url = _validate_http_url(bark_raw_url, "Bark")
            body = {
                "title": title_s,
                "body": msg_s,
                "group": "wb-proxy",
            }
            headers = {"Content-Type": "application/json"}
            _post_json(bark_url, body, headers, HTTP_TIMEOUT_SECONDS, http_poster=http_poster)
            sent["bark"] = {"ok": True}
        except Exception as exc:
            sent["bark"] = {"ok": False, "error": str(exc)[:200]}

    # 5. Generic Webhook
    wh_cfg = cfg["webhook"]
    wh_raw_url = _raw_channel_url(config, "webhook", "url") or wh_cfg.get("url", "")
    if wh_cfg.get("enabled") and wh_raw_url:
        try:
            wh_url = _validate_http_url(wh_raw_url, "webhook")
            body = {
                "title": title_s,
                "severity": sev_s,
                "message": msg_s,
                "source": "wb-proxy",
            }
            headers = {"Content-Type": "application/json"}
            if wh_cfg.get("token"):
                headers["Authorization"] = f"Bearer {wh_cfg['token']}"
            _post_json(wh_url, body, headers, HTTP_TIMEOUT_SECONDS, http_poster=http_poster)
            sent["webhook"] = {"ok": True}
        except Exception as exc:
            sent["webhook"] = {"ok": False, "error": str(exc)[:200]}

    return sent


# ---------------------------------------------------------------- Daily Digest

def _normalize_now(now):
    if now is None:
        return time.time()
    if isinstance(now, time.struct_time):
        return float(wb_time.mktime(now))
    return float(now)


def _account_is_ready(acc):
    ready_fn = getattr(acc, "ready", None)
    if callable(ready_fn):
        try:
            return bool(ready_fn(refresh=False))
        except TypeError:
            try:
                return bool(ready_fn())
            except Exception:
                return False
        except Exception:
            return False
    return bool(
        getattr(acc, "enabled", True)
        and not getattr(acc, "account_banned", False)
        and not getattr(acc, "token_expired", False)
        and getattr(acc, "access_token", "")
    )


def _account_expiring_3d_credits(credits):
    if not isinstance(credits, dict):
        return 0.0
    packages = credits.get("packages")
    if isinstance(packages, list) and packages:
        total = 0.0
        for pkg in packages:
            if not isinstance(pkg, dict):
                continue
            if pkg.get("is_expired"):
                continue
            try:
                remain = float(pkg.get("remain") or 0.0)
            except (TypeError, ValueError):
                remain = 0.0
            if remain <= 0:
                continue
            days_left = pkg.get("days_left")
            if days_left is None or isinstance(days_left, bool):
                continue
            try:
                d_int = int(days_left)
            except (TypeError, ValueError):
                continue
            if 0 <= d_int <= 3:
                total += remain
        return round(total, 2)

    # Fallback when only summary fields exist
    earliest = credits.get("earliest_expiring")
    if isinstance(earliest, dict):
        dl = earliest.get("days_left")
        if dl is not None and not isinstance(dl, bool):
            try:
                if 0 <= int(dl) <= 3:
                    val = float(earliest.get("same_day_remain") or earliest.get("remain") or 0.0)
                    return round(max(0.0, val), 2)
            except (TypeError, ValueError):
                pass

    exp_today = credits.get("expiring_today")
    if isinstance(exp_today, dict):
        try:
            return round(max(0.0, float(exp_today.get("remain") or 0.0)), 2)
        except (TypeError, ValueError):
            return 0.0
    if isinstance(exp_today, (int, float)) and not isinstance(exp_today, bool):
        return round(max(0.0, float(exp_today)), 2)
    return 0.0


def _collect_usage_24h(usage_dir, now_ts):
    stats = {"requests": 0, "success": 0, "failed": 0, "success_rate": 0.0}
    if not usage_dir:
        return stats
    usage_path = os.path.join(usage_dir, "usage.jsonl")
    if not os.path.isfile(usage_path):
        return stats
    cutoff = now_ts - 86400.0
    total = 0
    ok_count = 0
    try:
        with open(usage_path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                raw_ts = row.get("at")
                if raw_ts is None:
                    raw_ts = row.get("ts")
                try:
                    row_ts = float(raw_ts)
                except (TypeError, ValueError):
                    continue
                if row_ts < cutoff or row_ts > now_ts + 60.0:
                    continue
                total += 1
                outcome = str(row.get("outcome") or "").strip().lower()
                if outcome == "completed" or (not outcome and not row.get("error")):
                    ok_count += 1
    except OSError:
        return stats

    stats["requests"] = total
    stats["success"] = ok_count
    stats["failed"] = max(0, total - ok_count)
    stats["success_rate"] = round((ok_count * 100.0 / total), 1) if total > 0 else 0.0
    return stats


def build_daily_digest(pool, accounts_dir, usage_dir, now=None):
    """Build sanitized daily health digest (no raw tokens, secrets, UIDs, or emails)."""
    now_ts = _normalize_now(now)
    date_str = wb_time.day_key(now_ts)

    raw_accounts = getattr(pool, "accounts", None) if pool is not None else None
    if callable(raw_accounts):
        raw_accounts = raw_accounts()
    accounts = list(raw_accounts or [])

    by_realm = {}
    total_accounts = 0
    ready_accounts = 0
    total_remain = 0.0
    total_frozen = 0.0
    expiring_3d_credits = 0.0
    expiring_3d_accounts = 0
    need_relogin_count = 0
    banned_count = 0

    for acc in accounts:
        total_accounts += 1
        realm = str(getattr(acc, "realm", "") or "unknown").strip().lower() or "unknown"
        bucket = by_realm.setdefault(
            realm,
            {"total": 0, "ready": 0, "remain_credits": 0.0, "frozen_credits": 0.0},
        )
        bucket["total"] += 1

        is_ready = _account_is_ready(acc)
        if is_ready:
            ready_accounts += 1
            bucket["ready"] += 1

        if getattr(acc, "account_banned", False):
            banned_count += 1

        credits = getattr(acc, "credits", None)
        exp_ts = 0.0
        try:
            exp_ts = float(getattr(acc, "expires_at", 0.0) or 0.0)
        except (TypeError, ValueError):
            exp_ts = 0.0
        is_relogin = bool(
            getattr(acc, "token_expired", False)
            or (isinstance(credits, dict) and credits.get("need_relogin"))
            or (exp_ts > 0 and exp_ts <= now_ts and not getattr(acc, "refresh_token", ""))
        )
        if is_relogin:
            need_relogin_count += 1

        if isinstance(credits, dict):
            try:
                remain = max(0.0, float(credits.get("remain") or 0.0))
            except (TypeError, ValueError):
                remain = 0.0
            try:
                frozen = max(0.0, float(credits.get("frozen") or 0.0))
            except (TypeError, ValueError):
                frozen = 0.0
            total_remain += remain
            total_frozen += frozen
            bucket["remain_credits"] = round(bucket["remain_credits"] + remain, 2)
            bucket["frozen_credits"] = round(bucket["frozen_credits"] + frozen, 2)

            exp3 = _account_expiring_3d_credits(credits)
            if exp3 > 0:
                expiring_3d_credits += exp3
                expiring_3d_accounts += 1

    usage_24h = _collect_usage_24h(usage_dir, now_ts)

    summary = {
        "date": date_str,
        "accounts_total": total_accounts,
        "accounts_ready": ready_accounts,
        "by_realm": by_realm,
        "credits_remain": round(total_remain, 2),
        "credits_frozen": round(total_frozen, 2),
        "credits_expiring_3d": round(expiring_3d_credits, 2),
        "expiring_3d_accounts": expiring_3d_accounts,
        "need_relogin": need_relogin_count,
        "banned": banned_count,
        "usage_24h": usage_24h,
    }

    realm_parts = [
        f"{realm}: {info['ready']}/{info['total']} 就绪 (余 {info['remain_credits']:.1f}"
        + (f", 冻结 {info['frozen_credits']:.1f}" if info["frozen_credits"] > 0 else "")
        + ")"
        for realm, info in sorted(by_realm.items())
    ]
    realm_line = "；".join(realm_parts) if realm_parts else "无账号"

    lines = [
        f"日期: {date_str}",
        f"账号池: {ready_accounts}/{total_accounts} 就绪 ({realm_line})",
        f"总积分: 剩余 {summary['credits_remain']:.2f} | 冻结 {summary['credits_frozen']:.2f}",
        f"3日内到期积分: {summary['credits_expiring_3d']:.2f} (涉及 {expiring_3d_accounts} 个账号)",
        f"异常账号: 需重登 {need_relogin_count} | 封禁 {banned_count}",
        (
            f"近24h请求: {usage_24h['requests']} 次 "
            f"(成功 {usage_24h['success']}，成功率 {usage_24h['success_rate']:.1f}%)"
        ),
    ]
    title = f"wb-proxy 每日健康简报 ({date_str})"
    return {
        "title": title,
        "message": "\n".join(lines),
        "summary": summary,
    }


def send_daily_digest(pool, accounts_dir, usage_dir, config=None, force=False, now=None,
                      smtp_factory=None, http_poster=None):
    """Send the daily health digest once per calendar day (unless ``force=True``)."""
    now_ts = _normalize_now(now)
    cfg = (
        normalize_config(config, existing=config)
        if config is not None
        else load_config(accounts_dir)
    )
    digest = build_daily_digest(pool, accounts_dir, usage_dir, now=now_ts)
    date_str = digest["summary"]["date"]

    with _state_lock:
        state = _load_state_unlocked(accounts_dir)
        if not force and state.get("last_digest_date") == date_str:
            return {
                "ok": True,
                "sent": False,
                "date": date_str,
                "summary": digest["summary"],
                "notifications": {},
            }

    notifications = send_alert(
        digest["title"],
        "info",
        digest["message"],
        cfg,
        smtp_factory=smtp_factory,
        http_poster=http_poster,
    )
    any_ok = any(isinstance(v, dict) and v.get("ok") for v in notifications.values())
    if any_ok:
        with _state_lock:
            _save_state_unlocked(accounts_dir, {
                "last_digest_date": date_str,
                "last_digest_at": now_ts,
            })

    return {
        "ok": bool(any_ok),
        "sent": bool(any_ok),
        "date": date_str,
        "summary": digest["summary"],
        "notifications": notifications,
    }


def maybe_send_daily_digest(pool, accounts_dir, usage_dir, now=None):
    """Trigger the daily digest if enabled, past configured HH:MM, and not yet sent today."""
    if not accounts_dir:
        return None
    cfg = load_config(accounts_dir)
    dd = cfg.get("daily_digest") or {}
    if not dd.get("enabled"):
        return None
    now_ts = _normalize_now(now)
    lt = wb_time.localtime(now_ts)
    target_minutes = int(dd.get("hour", 9)) * 60 + int(dd.get("minute", 30))
    cur_minutes = lt.tm_hour * 60 + lt.tm_min
    if cur_minutes < target_minutes:
        return None
    date_str = wb_time.day_key(now_ts)
    state = get_state(accounts_dir)
    if state.get("last_digest_date") == date_str:
        return None
    return send_daily_digest(
        pool,
        accounts_dir,
        usage_dir,
        config=cfg,
        force=False,
        now=now_ts,
    )
