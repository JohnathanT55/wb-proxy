#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wb_account_risk.py — Persistent account risk event center (Phase 4C / P4-C2 / L2-8)."""
import json
import os
import threading
import time
import uuid

EVENTS_FILENAME = "account_risk_events.json"
MAX_EVENTS = 500
DEDUP_WINDOW_SECONDS = 600  # 10 minutes

_lock = threading.Lock()


def _events_path(accounts_dir):
    return os.path.join(accounts_dir, EVENTS_FILENAME) if accounts_dir else ""


def _load_unlocked(accounts_dir):
    path = _events_path(accounts_dir)
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            items = raw.get("events")
        else:
            items = raw
        return [e for e in items if isinstance(e, dict)] if isinstance(items, list) else []
    except (OSError, ValueError, TypeError):
        return []


def _save_unlocked(accounts_dir, events):
    path = _events_path(accounts_dir)
    if not path:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    bounded = events[-MAX_EVENTS:]
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"events": bounded, "updated_at": time.time()}, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def record_event(accounts_dir, uid, realm, kind, severity, title, detail="",
                 nickname="", now=None, dedup_window=DEDUP_WINDOW_SECONDS):
    """Persist an account risk event with duplicate suppression for unacked events."""
    if not accounts_dir:
        return None
    ts = float(now if now is not None else time.time())
    uid_s = str(uid or "").strip()
    realm_s = str(realm or "").strip().lower()
    kind_s = str(kind or "risk").strip()
    sev_s = str(severity or "warning").strip().lower()
    if sev_s not in ("info", "warning", "critical"):
        sev_s = "warning"
    title_s = str(title or kind_s).strip()[:200]
    detail_s = str(detail or "").strip()[:500]
    nick_s = str(nickname or "").strip()[:100]

    with _lock:
        events = _load_unlocked(accounts_dir)
        for ev in reversed(events):
            if (not ev.get("acked")
                    and ev.get("uid") == uid_s
                    and ev.get("kind") == kind_s
                    and ev.get("title") == title_s
                    and (ts - float(ev.get("last_ts") or ev.get("ts") or 0)) <= float(dedup_window)):
                ev["count"] = int(ev.get("count") or 1) + 1
                ev["last_ts"] = ts
                ev["severity"] = sev_s
                if detail_s:
                    ev["detail"] = detail_s
                if nick_s:
                    ev["nickname"] = nick_s
                _save_unlocked(accounts_dir, events)
                return dict(ev)

        event = {
            "id": "rk_" + uuid.uuid4().hex[:12],
            "uid": uid_s,
            "nickname": nick_s,
            "realm": realm_s,
            "kind": kind_s,
            "severity": sev_s,
            "title": title_s,
            "detail": detail_s,
            "ts": ts,
            "last_ts": ts,
            "count": 1,
            "acked": False,
            "acked_at": 0.0,
        }
        events.append(event)
        if len(events) > MAX_EVENTS:
            events = events[-MAX_EVENTS:]
        _save_unlocked(accounts_dir, events)
        return dict(event)


def list_events(accounts_dir, include_acked=True, limit=100):
    if not accounts_dir:
        return []
    cap = max(1, min(int(limit or 100), MAX_EVENTS))
    with _lock:
        events = _load_unlocked(accounts_dir)
    if not include_acked:
        events = [e for e in events if not e.get("acked")]
    events.sort(key=lambda e: float(e.get("last_ts") or e.get("ts") or 0), reverse=True)
    return [dict(e) for e in events[:cap]]


def ack_event(accounts_dir, event_id=None, now=None):
    """Acknowledge one event by id, or all unacked events when ``event_id`` is None."""
    if not accounts_dir:
        return 0
    ts = float(now if now is not None else time.time())
    changed = 0
    with _lock:
        events = _load_unlocked(accounts_dir)
        for ev in events:
            if ev.get("acked"):
                continue
            if event_id is None or ev.get("id") == event_id:
                ev["acked"] = True
                ev["acked_at"] = ts
                changed += 1
        if changed:
            _save_unlocked(accounts_dir, events)
    return changed


def clear_events(accounts_dir):
    if not accounts_dir:
        return 0
    with _lock:
        events = _load_unlocked(accounts_dir)
        count = len(events)
        _save_unlocked(accounts_dir, [])
    return count


def summary(accounts_dir):
    if not accounts_dir:
        return {"total": 0, "unacked": 0, "critical": 0, "warning": 0, "events": []}
    with _lock:
        events = _load_unlocked(accounts_dir)
    unacked = [e for e in events if not e.get("acked")]
    recent = sorted(events, key=lambda e: float(e.get("last_ts") or e.get("ts") or 0), reverse=True)[:100]
    return {
        "total": len(events),
        "unacked": len(unacked),
        "critical": sum(1 for e in unacked if e.get("severity") == "critical"),
        "warning": sum(1 for e in unacked if e.get("severity") == "warning"),
        "events": [dict(e) for e in recent],
    }
