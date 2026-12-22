#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wb_compat.py — Inbound chat protocol compatibility helpers (Phase 4A / P4-A1)."""


def clamp_max_tokens(body, model="", max_output_cap=None):
    """Clamp ``body['max_tokens']`` to safe lower/upper bounds in place.

    Returns ``(changed, old_value, new_value)``.
    """
    if not isinstance(body, dict) or "max_tokens" not in body:
        return False, None, None
    raw = body.get("max_tokens")
    if isinstance(raw, bool) or raw is None:
        return False, None, None
    try:
        current = int(raw)
    except (TypeError, ValueError):
        return False, None, None

    is_gpt = str(model or "").strip().lower().startswith("gpt-")
    floor = 16 if is_gpt else 1
    target = current
    if target < floor:
        target = floor
    try:
        cap = int(max_output_cap) if max_output_cap is not None else 0
    except (TypeError, ValueError):
        cap = 0
    if cap > 0 and target > cap:
        target = cap
    if target != current:
        body["max_tokens"] = target
        return True, current, target
    return False, current, current


def _normalize_image_part(part):
    if not isinstance(part, dict):
        return part
    ptype = str(part.get("type") or "").strip().lower()
    if ptype == "image_url":
        image_url = part.get("image_url")
        if isinstance(image_url, str) and image_url.strip():
            out = dict(part)
            out["image_url"] = {"url": image_url.strip()}
            return out
        if isinstance(image_url, dict):
            return part
        return part

    if ptype == "input_image":
        image_url = part.get("image_url")
        if isinstance(image_url, str) and image_url.strip():
            payload = {"url": image_url.strip()}
            detail = part.get("detail")
            if isinstance(detail, str) and detail.strip():
                payload["detail"] = detail.strip()
            return {"type": "image_url", "image_url": payload}
        if isinstance(image_url, dict) and str(image_url.get("url") or "").strip():
            payload = dict(image_url)
            if "detail" not in payload and isinstance(part.get("detail"), str) and part["detail"].strip():
                payload["detail"] = part["detail"].strip()
            return {"type": "image_url", "image_url": payload}
        return part

    if ptype == "image":
        source = part.get("source")
        if isinstance(source, dict):
            stype = str(source.get("type") or "").strip().lower()
            if stype == "base64":
                data = str(source.get("data") or "").strip()
                if data:
                    media_type = str(source.get("media_type") or "image/png").strip() or "image/png"
                    if data.startswith("data:"):
                        url = data
                    else:
                        url = f"data:{media_type};base64,{data}"
                    return {"type": "image_url", "image_url": {"url": url}}
            elif stype == "url":
                url = str(source.get("url") or "").strip()
                if url:
                    return {"type": "image_url", "image_url": {"url": url}}
        image_url = part.get("image_url")
        if isinstance(image_url, str) and image_url.strip():
            return {"type": "image_url", "image_url": {"url": image_url.strip()}}
        if isinstance(image_url, dict) and str(image_url.get("url") or "").strip():
            return {"type": "image_url", "image_url": dict(image_url)}
    return part


def normalize_chat_images(messages):
    """Normalize non-standard multimodal image parts into OpenAI ``image_url`` dicts."""
    if not isinstance(messages, list):
        return messages
    out = []
    for msg in messages:
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            out.append(msg)
            continue
        changed = False
        new_parts = []
        for part in msg["content"]:
            normalized = _normalize_image_part(part)
            if normalized is not part:
                changed = True
            new_parts.append(normalized)
        if changed:
            copied = dict(msg)
            copied["content"] = new_parts
            out.append(copied)
        else:
            out.append(msg)
    return out


def apply_reasoning_fallback_to_message(message):
    """Copy ``reasoning_content`` into empty ``content`` when no tool calls exist."""
    if not isinstance(message, dict):
        return False
    if message.get("tool_calls"):
        return False
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        return False
    reasoning = message.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning.strip():
        message["content"] = reasoning
        return True
    return False
