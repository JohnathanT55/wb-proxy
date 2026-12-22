#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wb_modelmap.py — Authoritative model modalities & fallback model mapping (Phase 4B / P4-D1)."""
import fnmatch
import json
import os
import threading

DEFAULT_MODALITIES_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "native_modalities.json"
)

_lock = threading.Lock()
_cache = {"path": "", "mtime": -1.0, "data": None}


def _empty_table():
    return {
        "non_chat_prefixes": [],
        "non_chat_suffixes": [],
        "non_chat_keywords": [],
        "media_only_tags": [
            "text-to-image", "image-to-image",
            "text-to-video", "image-to-video",
        ],
        "models": {},
    }


def load_modalities(path=None):
    target = path or DEFAULT_MODALITIES_PATH
    try:
        mtime = os.path.getmtime(target)
    except OSError:
        return _empty_table()
    with _lock:
        if _cache["path"] == target and _cache["mtime"] == mtime and _cache["data"] is not None:
            return _cache["data"]
        try:
            with open(target, encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError, TypeError):
            return _empty_table()
        if not isinstance(raw, dict):
            return _empty_table()
        models = {}
        raw_models = raw.get("models")
        if isinstance(raw_models, dict):
            for k, v in raw_models.items():
                mk = str(k or "").strip().lower()
                if mk and isinstance(v, dict):
                    models[mk] = {
                        "chat": bool(v.get("chat", True)),
                        "input": [str(x).lower() for x in (v.get("input") or []) if x],
                        "output": [str(x).lower() for x in (v.get("output") or []) if x],
                    }
        data = {
            "non_chat_prefixes": [str(x).lower() for x in (raw.get("non_chat_prefixes") or []) if x],
            "non_chat_suffixes": [str(x).lower() for x in (raw.get("non_chat_suffixes") or []) if x],
            "non_chat_keywords": [str(x).lower() for x in (raw.get("non_chat_keywords") or []) if x],
            "media_only_tags": [str(x).lower() for x in (raw.get("media_only_tags") or []) if x],
            "models": models,
        }
        _cache["path"] = target
        _cache["mtime"] = mtime
        _cache["data"] = data
        return data


def model_modalities(model_id, path=None):
    key = str(model_id or "").strip().lower()
    if not key:
        return None
    table = load_modalities(path)
    entry = table["models"].get(key)
    return dict(entry) if entry is not None else None


def is_non_chat_model(model_id, meta=None, path=None):
    """Return True when the model is non-chat per native_modalities.json or catalog metadata."""
    key = str(model_id or "").strip().lower()
    if not key:
        return True
    table = load_modalities(path)
    entry = table["models"].get(key)
    if entry is not None:
        return not entry.get("chat", True)

    if any(key.startswith(prefix) for prefix in table["non_chat_prefixes"]):
        return True
    if any(key.endswith(suffix) for suffix in table["non_chat_suffixes"]):
        return True
    if any(kw in key for kw in table["non_chat_keywords"]):
        return True

    if isinstance(meta, dict):
        if meta.get("videoGeneration") or meta.get("imageGeneration"):
            tags = {str(t).strip().lower() for t in (meta.get("tags") or []) if t}
            if "chat" not in tags:
                return True
        tags = {str(t).strip().lower() for t in (meta.get("tags") or []) if t}
        media_tags = set(table["media_only_tags"])
        if tags and tags.issubset(media_tags):
            return True
    return False


def clean_fallback_map(raw):
    """Sanitize a ``{pattern: fallback_model}`` dict, ignoring blank/self entries."""
    if not isinstance(raw, dict):
        return {}
    cleaned = {}
    for k, v in raw.items():
        pat = str(k or "").strip()
        target = str(v or "").strip()
        if not pat or not target:
            continue
        if len(pat) > 128 or len(target) > 128:
            continue
        if pat == target:
            continue
        cleaned[pat] = target
        if len(cleaned) >= 64:
            break
    return cleaned


def resolve_fallback_model(requested_model, available_ids, fallback_map):
    """Resolve a fallback model when ``requested_model`` is unavailable.

    Precedence: available passthrough -> exact match -> glob/prefix match (longest first) -> ``*``.
    Returns ``(resolved_model, did_fallback)``.
    """
    req = str(requested_model or "").strip()
    if not req:
        return req, False
    avail = {str(m).strip() for m in (available_ids or ()) if m}
    avail_lower = {m.lower(): m for m in avail}
    if req in avail or req.lower() in avail_lower:
        return req, False

    rules = clean_fallback_map(fallback_map)
    if not rules:
        return req, False

    # 1. Exact key match (case-sensitive, then case-insensitive)
    target = rules.get(req)
    if target is None:
        req_l = req.lower()
        for pat, tgt in rules.items():
            if "*" not in pat and "?" not in pat and pat.lower() == req_l:
                target = tgt
                break

    # 2. Glob / prefix match (excluding bare '*'), longest pattern first
    if target is None:
        req_l = req.lower()
        globs = [(pat, tgt) for pat, tgt in rules.items()
                 if pat != "*" and ("*" in pat or "?" in pat)]
        globs.sort(key=lambda pair: len(pair[0]), reverse=True)
        for pat, tgt in globs:
            if fnmatch.fnmatchcase(req_l, pat.lower()):
                target = tgt
                break

    # 3. Catch-all wildcard
    if target is None and "*" in rules:
        target = rules["*"]

    if not target or target == req or target.lower() == req.lower():
        return req, False
    if avail and target not in avail and target.lower() not in avail_lower:
        # Still avoid bouncing to an equally unavailable model when catalog is known.
        return req, False
    return target, True
