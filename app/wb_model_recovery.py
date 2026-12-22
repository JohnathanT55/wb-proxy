#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wb_model_recovery.py — Low-frequency self-healing recovery for 11102 errors (Phase 4B / P4-D2)."""
import json
import os
import threading
import time

DEFAULT_BACKOFF_STEPS = (1800, 3600, 7200, 14400, 21600)  # 30m, 1h, 2h, 4h, 6h
MAX_ENTRIES = 100
STATE_FILENAME = "model_recovery.json"

_lock = threading.Lock()
_entries = {}  # (realm, model) -> dict
_loaded_dir = ""
_last_sweep_at = 0.0


def _state_path(accounts_dir):
    return os.path.join(accounts_dir, STATE_FILENAME) if accounts_dir else ""


def _atomic_write_json(path, payload):
    if not path:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _load_locked(accounts_dir):
    global _loaded_dir, _entries
    if not accounts_dir or _loaded_dir == accounts_dir:
        return
    _loaded_dir = accounts_dir
    _entries = {}
    path = _state_path(accounts_dir)
    if not path or not os.path.isfile(path):
        return
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        items = raw.get("entries") if isinstance(raw, dict) else raw
        if isinstance(items, list):
            for item in items[:MAX_ENTRIES]:
                if not isinstance(item, dict):
                    continue
                realm = str(item.get("realm") or "").strip().lower()
                model = str(item.get("model") or "").strip()
                if realm and model:
                    _entries[(realm, model)] = dict(item)
    except (OSError, ValueError, TypeError):
        pass


def _save_locked(accounts_dir):
    path = _state_path(accounts_dir)
    if not path:
        return
    items = sorted(
        _entries.values(),
        key=lambda e: float(e.get("marked_at") or 0),
        reverse=True,
    )[:MAX_ENTRIES]
    try:
        _atomic_write_json(path, {"entries": items, "updated_at": time.time()})
    except OSError:
        pass


def reset_for_tests():
    global _entries, _loaded_dir, _last_sweep_at
    with _lock:
        _entries = {}
        _loaded_dir = ""
        _last_sweep_at = 0.0


def _backoff_seconds(fail_count, backoff_steps=None):
    steps = tuple(backoff_steps or DEFAULT_BACKOFF_STEPS)
    if not steps:
        return 1800
    idx = max(0, min(int(fail_count) - 1, len(steps) - 1))
    return float(steps[idx])


def record_11102(realm, model, detail="", accounts_dir=None, now=None, backoff_steps=None):
    """Record a model hitting upstream 11102 so background sweep can probe it later."""
    r = str(realm or "").strip().lower()
    m = str(model or "").strip()
    if not r or not m:
        return None
    ts = float(now if now is not None else time.time())
    with _lock:
        _load_locked(accounts_dir)
        key = (r, m)
        existing = _entries.get(key)
        if existing and existing.get("status") == "suspect":
            existing["last_error"] = str(detail or "")[:300]
            existing["hit_count"] = int(existing.get("hit_count") or 1) + 1
            existing["last_hit_at"] = ts
            entry = dict(existing)
        else:
            delay = _backoff_seconds(1, backoff_steps)
            entry = {
                "realm": r,
                "model": m,
                "status": "suspect",
                "marked_at": ts,
                "last_hit_at": ts,
                "last_probe_at": 0.0,
                "next_probe_at": ts + delay,
                "probe_count": 0,
                "fail_count": 1,
                "hit_count": 1,
                "recovered_at": 0.0,
                "last_error": str(detail or "")[:300],
            }
            _entries[key] = entry
            if len(_entries) > MAX_ENTRIES:
                oldest_key = min(
                    _entries.keys(),
                    key=lambda k: float(_entries[k].get("last_hit_at") or _entries[k].get("marked_at") or 0),
                )
                _entries.pop(oldest_key, None)
        _save_locked(accounts_dir)
        return dict(entry)


def record_success(realm, model, accounts_dir=None, now=None):
    """Clear a suspect 11102 marker immediately when real traffic succeeds."""
    r = str(realm or "").strip().lower()
    m = str(model or "").strip()
    if not r or not m:
        return False
    ts = float(now if now is not None else time.time())
    with _lock:
        _load_locked(accounts_dir)
        existing = _entries.get((r, m))
        if not existing or existing.get("status") != "suspect":
            return False
        existing["status"] = "recovered"
        existing["recovered_at"] = ts
        existing["last_error"] = ""
        _save_locked(accounts_dir)
        return True


def _clear_account_error_safely(account, model):
    if account is None:
        return
    clear_err = getattr(account, "clear_error", None)
    if callable(clear_err):
        try:
            clear_err(keep_caps=True)
        except TypeError:
            clear_err()
    # Only drop 11102-style notes; never wipe 6004 model cooldowns.
    clear_note = getattr(account, "clear_model_11102", None)
    if callable(clear_note):
        try:
            clear_note(model)
        except Exception:
            pass


def _pick_account_for_realm(pool, realm):
    if pool is None:
        return None
    pick = getattr(pool, "pick", None)
    if callable(pick):
        try:
            acc = pick(realm=realm)
            if acc is not None:
                return acc
        except TypeError:
            pass
    accounts = getattr(pool, "accounts", None)
    if callable(accounts):
        accounts = accounts()
    for acc in (accounts or []):
        if (getattr(acc, "realm", "") or "").lower() == realm and getattr(acc, "enabled", True):
            if getattr(acc, "access_token", ""):
                return acc
    return None


def run_recovery_sweep(pool, probe_fn, now=None, max_probes=2, accounts_dir=None,
                       force=False, backoff_steps=None):
    """Probe due suspect models with low-frequency exponential backoff."""
    global _last_sweep_at
    ts = float(now if now is not None else time.time())
    limit = max(1, int(max_probes or 2))
    with _lock:
        _load_locked(accounts_dir)
        _last_sweep_at = ts
        due = [
            dict(entry)
            for entry in _entries.values()
            if entry.get("status") == "suspect"
            and (force or ts >= float(entry.get("next_probe_at") or 0))
        ]
    due.sort(key=lambda e: float(e.get("next_probe_at") or 0))
    targets = due[:limit]

    results = []
    for item in targets:
        realm = item["realm"]
        model = item["model"]
        account = _pick_account_for_realm(pool, realm)
        if account is None:
            results.append({"realm": realm, "model": model, "ok": False, "skipped": "no_account"})
            continue
        ok = False
        err_text = ""
        try:
            outcome = probe_fn(account, model)
            if isinstance(outcome, dict):
                ok = bool(outcome.get("ok"))
                err_text = str(outcome.get("error") or "")
            else:
                ok = bool(outcome)
        except Exception as exc:
            ok = False
            err_text = str(exc)

        with _lock:
            _load_locked(accounts_dir)
            entry = _entries.get((realm, model))
            if entry is None:
                continue
            entry["last_probe_at"] = ts
            entry["probe_count"] = int(entry.get("probe_count") or 0) + 1
            if ok:
                entry["status"] = "recovered"
                entry["recovered_at"] = ts
                entry["last_error"] = ""
            else:
                fail_count = int(entry.get("fail_count") or 1) + 1
                entry["fail_count"] = fail_count
                entry["next_probe_at"] = ts + _backoff_seconds(fail_count, backoff_steps)
                entry["last_error"] = err_text[:300]
            _save_locked(accounts_dir)

        if ok:
            _clear_account_error_safely(account, model)
        results.append({
            "realm": realm,
            "model": model,
            "ok": ok,
            "error": "" if ok else err_text[:200],
        })

    return {
        "ok": True,
        "swept_at": ts,
        "checked": len(results),
        "recovered": sum(1 for r in results if r.get("ok")),
        "results": results,
    }


def status(accounts_dir=None):
    with _lock:
        _load_locked(accounts_dir)
        suspect = [dict(e) for e in _entries.values() if e.get("status") == "suspect"]
        recovered = [dict(e) for e in _entries.values() if e.get("status") == "recovered"]
        suspect.sort(key=lambda e: float(e.get("next_probe_at") or 0))
        recovered.sort(key=lambda e: float(e.get("recovered_at") or 0), reverse=True)
        return {
            "last_sweep_at": _last_sweep_at,
            "suspect_count": len(suspect),
            "recovered_count": len(recovered),
            "suspect": suspect,
            "recovered": recovered[:20],
        }
