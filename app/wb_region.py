# -*- coding: utf-8 -*-
"""L2-2: International region registration and one-time Trial activation.

Modeled on upstream `scripts/global_region.py`:
- POST /billing/area/get-country-code
- POST /billing/area/get-user-area-info
- POST /console/login/account
- GET  /auth/realms/copilot/overseas/user/register?userId=<uid>
- POST /billing/ide/trial  (idempotent on code 14051)

Uses `wb_accounts` helpers lazily so per-account proxy, billing UA, and unit
test mocks work cleanly without circular imports. Only Python stdlib is used.
"""

import json
import urllib.error
import urllib.parse

INTERNATIONAL_REGIONS = (
    ("HK", "中国香港"),
    ("MO", "中国澳门"),
    ("SG", "新加坡"),
    ("TH", "泰国"),
    ("PH", "菲律宾"),
    ("MY", "马来西亚"),
    ("ID", "印度尼西亚"),
)

_INTL_CODES = tuple(code for code, _ in INTERNATIONAL_REGIONS)

GET_COUNTRY_CODE_PATH = "/billing/area/get-country-code"
GET_USER_AREA_INFO_PATH = "/billing/area/get-user-area-info"
LOGIN_ACCOUNT_PATH = "/console/login/account"
OVERSEAS_REGISTER_PATH = "/auth/realms/copilot/overseas/user/register"
IDE_TRIAL_PATH = "/billing/ide/trial"


def _wb_accounts():
    import wb_accounts
    return wb_accounts


def _intl_base():
    cfg = _wb_accounts().get_realm_config("intl")
    return str((cfg or {}).get("billing_upstream") or "https://www.workbuddy.ai").rstrip("/")


def _public_headers(base):
    acct_mod = _wb_accounts()
    cfg = acct_mod.get_realm_config("intl") or {}
    ua = cfg.get("billing_ua")
    if not ua:
        try:
            import wb_identity
            ua = wb_identity.billing_ua("intl")
        except Exception:
            ua = "Mozilla/5.0"
    return {
        "User-Agent": str(ua),
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": base,
        "Referer": base + "/",
    }


def _account_headers(account, base, extra=None):
    headers = {}
    hdr_fn = getattr(account, "headers", None)
    if callable(hdr_fn):
        try:
            headers = dict(hdr_fn("billing") or {})
        except Exception:
            headers = {}
    if not headers:
        headers = _public_headers(base)
        token = str(getattr(account, "access_token", "") or "")
        if token:
            headers["Authorization"] = "Bearer " + token
        uid = str(getattr(account, "uid", "") or "")
        if uid:
            headers["X-User-Id"] = uid
    if extra:
        headers.update(extra)
    return headers


def _read_http_error(exc):
    raw = getattr(exc, "wb_body", None)
    if raw is None:
        try:
            raw = exc.read()
        except Exception:
            raw = b""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace")
    return str(raw or "")


def _parse_json_maybe(text):
    if not text:
        return None
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def _unwrap_nested_data(outer):
    if not isinstance(outer, dict):
        return {}
    raw = outer.get("data")
    if isinstance(raw, str):
        inner = _parse_json_maybe(raw)
        return inner if isinstance(inner, dict) else {}
    if isinstance(raw, dict):
        return raw
    return {}


def fetch_countries(proxy="", intl_only=True):
    """Fetch selectable countries from upstream.

    Returns ``(ok, list_of_country_dicts, msg)``.
    Each entry contains ``EnName``, ``Name``, ``IOS2``, ``IOS3``, ``Code``.
    """
    base = _intl_base()
    url = base + GET_COUNTRY_CODE_PATH
    body = json.dumps({"filterForbidden": 1}).encode("utf-8")
    try:
        outer = _wb_accounts().http_json(
            url,
            data=body,
            method="POST",
            headers=_public_headers(base),
            timeout=20,
            proxy=proxy or "",
        )
    except urllib.error.HTTPError as exc:
        raw = _read_http_error(exc)
        parsed = _parse_json_maybe(raw)
        msg = parsed.get("msg") if isinstance(parsed, dict) and parsed.get("msg") else f"http {exc.code}"
        return False, [], str(msg)
    except Exception as exc:
        return False, [], str(exc)

    if not isinstance(outer, dict) or outer.get("code") != 0:
        code = outer.get("code") if isinstance(outer, dict) else None
        msg = outer.get("msg") if isinstance(outer, dict) else None
        return False, [], str(msg or f"code={code}")

    inner = _unwrap_nested_data(outer)
    data_node = inner.get("data") if isinstance(inner.get("data"), dict) else inner
    all_lst = data_node.get("list") if isinstance(data_node, dict) else None
    if not isinstance(all_lst, list):
        all_lst = []
    all_lst = [c for c in all_lst if isinstance(c, dict)]

    if intl_only:
        by_ios2 = {}
        for item in all_lst:
            ios2 = str(item.get("IOS2") or "").strip().upper()
            if ios2 in _INTL_CODES and ios2 not in by_ios2:
                by_ios2[ios2] = item
        filtered = [by_ios2[code] for code in _INTL_CODES if code in by_ios2]
        return True, filtered, "ok"

    return True, all_lst, "ok"


def detect_region(account):
    """Detect current account area via ``/billing/area/get-user-area-info``.

    Returns ``{"ok": bool, "ios2": str, "en_name": str, "msg": str}``.
    """
    base = _intl_base()
    url = base + GET_USER_AREA_INFO_PATH
    body = json.dumps({"action": "getUserAreaInfo"}).encode("utf-8")
    proxy = str(getattr(account, "proxy", "") or "")
    try:
        outer = _wb_accounts().http_json(
            url,
            data=body,
            method="POST",
            headers=_account_headers(account, base),
            timeout=20,
            proxy=proxy,
        )
    except urllib.error.HTTPError as exc:
        raw = _read_http_error(exc)
        parsed = _parse_json_maybe(raw)
        msg = parsed.get("msg") if isinstance(parsed, dict) and parsed.get("msg") else f"http {exc.code}"
        return {"ok": False, "ios2": "", "en_name": "", "msg": str(msg)}
    except Exception as exc:
        return {"ok": False, "ios2": "", "en_name": "", "msg": str(exc)}

    if not isinstance(outer, dict) or outer.get("code") != 0:
        code = outer.get("code") if isinstance(outer, dict) else None
        msg = outer.get("msg") if isinstance(outer, dict) else None
        return {"ok": False, "ios2": "", "en_name": "", "msg": str(msg or f"code={code}")}

    inner = _unwrap_nested_data(outer)
    data = inner.get("data") if isinstance(inner.get("data"), dict) else inner
    if not isinstance(data, dict):
        data = {}
    ios2 = str(data.get("IOS2") or data.get("ios2") or "")
    en_name = str(data.get("enName") or data.get("EnName") or data.get("en_name") or "")
    return {"ok": True, "ios2": ios2, "en_name": en_name, "msg": "ok"}


def registration_status(account):
    """Query/activate overseas registration status for an intl account.

    Returns ``{"ok": bool, "registered": bool, "needs_region": bool, "msg": str}``.
    For non-intl accounts, returns ``ok=True, registered=True, needs_region=False``.
    """
    if getattr(account, "realm", "") != "intl":
        return {"ok": True, "registered": True, "needs_region": False, "msg": "non-intl realm"}

    base = _intl_base()
    uid = str(getattr(account, "uid", "") or "")
    qs = urllib.parse.urlencode({"userId": uid})
    url = f"{base}{OVERSEAS_REGISTER_PATH}?{qs}"
    proxy = str(getattr(account, "proxy", "") or "")
    headers = _account_headers(account, base, extra={"X-User-Id": uid})

    try:
        body = _wb_accounts().http_json(
            url,
            data=None,
            method="GET",
            headers=headers,
            timeout=20,
            retries=1,
            proxy=proxy,
        )
    except urllib.error.HTTPError as exc:
        raw = _read_http_error(exc)
        parsed = _parse_json_maybe(raw)
        if isinstance(parsed, dict):
            code = parsed.get("code")
            msg = str(parsed.get("msg") or "")
            if code in (200, 0):
                return {"ok": True, "registered": True, "needs_region": False, "msg": "register success"}
            if code == 500 or "region required" in msg.lower() or "region required" in raw.lower():
                return {
                    "ok": False,
                    "registered": False,
                    "needs_region": True,
                    "msg": msg or f"http {exc.code}",
                }
            return {
                "ok": False,
                "registered": False,
                "needs_region": False,
                "msg": msg or f"http {exc.code}",
            }
        low = raw.lower()
        if exc.code == 500 or "region required" in low:
            return {
                "ok": False,
                "registered": False,
                "needs_region": True,
                "msg": raw[:150] or f"http {exc.code}",
            }
        return {
            "ok": False,
            "registered": False,
            "needs_region": False,
            "msg": raw[:150] or f"http {exc.code}",
        }
    except Exception as exc:
        return {"ok": False, "registered": False, "needs_region": False, "msg": str(exc)}

    if not isinstance(body, dict):
        return {"ok": False, "registered": False, "needs_region": False, "msg": "invalid response"}
    code = body.get("code")
    msg = str(body.get("msg") or "")
    if code in (200, 0):
        return {"ok": True, "registered": True, "needs_region": False, "msg": "register success"}
    if code == 500 or "region required" in msg.lower():
        return {"ok": False, "registered": False, "needs_region": True, "msg": msg or f"code={code}"}
    return {"ok": False, "registered": False, "needs_region": False, "msg": msg or f"code={code}"}


def _resolve_country(region_code, proxy=""):
    code = str(region_code or "").strip().upper()
    if not code:
        return None, "region_code required"

    in_intl = code in _INTL_CODES
    ok, countries, _ = fetch_countries(proxy=proxy, intl_only=False)
    if ok and countries:
        for item in countries:
            ios2 = str(item.get("IOS2") or "").strip().upper()
            ios3 = str(item.get("IOS3") or "").strip().upper()
            c_code = str(item.get("Code") or "").strip().upper()
            if code in (ios2, ios3, c_code):
                return {
                    "IOS2": str(item.get("IOS2") or ios2 or code),
                    "EnName": str(item.get("EnName") or item.get("Name") or code),
                    "Code": str(item.get("Code") or code),
                }, ""
        if not in_intl:
            return None, f"unsupported region_code: {code}"

    if in_intl:
        return {"IOS2": code, "EnName": code, "Code": code}, ""

    return None, f"unsupported region_code: {code}"


def submit_region(account, region_code):
    """Submit international account region and verify via ``registration_status``.

    Returns ``{"ok": bool, "registered": bool, "needs_region": bool, "region": str, "msg": str}``.
    """
    if getattr(account, "realm", "") != "intl":
        return {
            "ok": True,
            "registered": True,
            "needs_region": False,
            "region": "",
            "msg": "non-intl realm",
        }

    proxy = str(getattr(account, "proxy", "") or "")
    country, err = _resolve_country(region_code, proxy=proxy)
    if country is None:
        return {
            "ok": False,
            "registered": False,
            "needs_region": True,
            "region": str(region_code or "").strip().upper(),
            "msg": err,
        }

    base = _intl_base()
    url = base + LOGIN_ACCOUNT_PATH
    payload = {
        "attributes": {
            "countryCode": [str(country["Code"])],
            "countryFullName": [str(country["EnName"])],
            "countryName": [str(country["IOS2"])],
        }
    }
    data = json.dumps(payload).encode("utf-8")

    try:
        res = _wb_accounts().http_json(
            url,
            data=data,
            method="POST",
            headers=_account_headers(account, base),
            timeout=20,
            retries=1,
            proxy=proxy,
        )
    except urllib.error.HTTPError as exc:
        raw = _read_http_error(exc)
        parsed = _parse_json_maybe(raw)
        msg = parsed.get("msg") if isinstance(parsed, dict) and parsed.get("msg") else (raw[:150] or f"http {exc.code}")
        return {
            "ok": False,
            "registered": False,
            "needs_region": True,
            "region": country["IOS2"],
            "msg": str(msg),
        }
    except Exception as exc:
        return {
            "ok": False,
            "registered": False,
            "needs_region": True,
            "region": country["IOS2"],
            "msg": str(exc),
        }

    if not isinstance(res, dict) or res.get("code") not in (0, 200):
        code = res.get("code") if isinstance(res, dict) else None
        msg = res.get("msg") if isinstance(res, dict) else None
        return {
            "ok": False,
            "registered": False,
            "needs_region": True,
            "region": country["IOS2"],
            "msg": str(msg or f"code={code}"),
        }

    reg = registration_status(account)
    return {
        "ok": bool(reg.get("ok") and reg.get("registered")),
        "registered": bool(reg.get("registered")),
        "needs_region": bool(reg.get("needs_region")),
        "region": country["IOS2"],
        "msg": str(reg.get("msg") or "ok"),
    }


def _has_trial_idempotent_code(body_or_text):
    if isinstance(body_or_text, dict):
        if str(body_or_text.get("code")) == "14051":
            return True
        return "14051" in json.dumps(body_or_text, ensure_ascii=False)
    return "14051" in str(body_or_text or "")


def claim_trial(account):
    """Claim one-time ``/billing/ide/trial`` pack for an intl account.

    Handles idempotent code ``14051`` in both HTTP 200 JSON and HTTP 4xx responses.
    Returns ``{"ok": bool, "already": bool, "skipped": bool, "msg": str}``.
    """
    if getattr(account, "realm", "") != "intl":
        return {"ok": True, "already": False, "skipped": True, "msg": "non-intl realm skipped"}

    base = _intl_base()
    uid = str(getattr(account, "uid", "") or "")
    url = base + IDE_TRIAL_PATH
    proxy = str(getattr(account, "proxy", "") or "")
    headers = _account_headers(account, base, extra={"X-User-Id": uid})

    try:
        body = _wb_accounts().http_json(
            url,
            data=b"{}",
            method="POST",
            headers=headers,
            timeout=20,
            retries=1,
            proxy=proxy,
        )
    except urllib.error.HTTPError as exc:
        raw = _read_http_error(exc)
        parsed = _parse_json_maybe(raw)
        if _has_trial_idempotent_code(parsed if parsed is not None else raw):
            return {"ok": True, "already": True, "skipped": False, "msg": "trial 已领取（幂等）"}
        if isinstance(parsed, dict):
            msg = str(parsed.get("msg") or f"http {exc.code}")
        else:
            msg = f"http {exc.code}: {raw[:120]}" if raw else f"http {exc.code}"
        return {"ok": False, "already": False, "skipped": False, "msg": msg}
    except Exception as exc:
        return {"ok": False, "already": False, "skipped": False, "msg": str(exc)}

    if not isinstance(body, dict):
        return {"ok": False, "already": False, "skipped": False, "msg": "invalid response"}
    if body.get("code") == 0:
        return {"ok": True, "already": False, "skipped": False, "msg": "trial 已领取"}
    if _has_trial_idempotent_code(body):
        return {"ok": True, "already": True, "skipped": False, "msg": "trial 已领取（幂等）"}
    msg = body.get("msg") or json.dumps(body, ensure_ascii=False)[:150]
    return {"ok": False, "already": False, "skipped": False, "msg": str(msg)}


def complete_intl_onboarding(account, region_code=None):
    """Best-effort onboarding for intl accounts: register -> submit region -> claim trial."""
    if getattr(account, "realm", "") != "intl":
        return {
            "ok": True,
            "registered": True,
            "needs_region": False,
            "skipped": True,
            "region": "",
            "trial": {"ok": True, "already": False, "skipped": True, "msg": "non-intl realm skipped"},
            "msg": "non-intl realm skipped",
        }

    reg = registration_status(account)
    submitted_region = ""
    if reg.get("needs_region") and region_code:
        sub = submit_region(account, region_code)
        submitted_region = sub.get("region", "")
        reg = {
            "ok": bool(sub.get("ok")),
            "registered": bool(sub.get("registered")),
            "needs_region": bool(sub.get("needs_region")),
            "msg": str(sub.get("msg") or ""),
        }

    trial_res = None
    if reg.get("registered"):
        trial_res = claim_trial(account)

    return {
        "ok": bool(reg.get("ok") and reg.get("registered")),
        "registered": bool(reg.get("registered")),
        "needs_region": bool(reg.get("needs_region")),
        "skipped": False,
        "region": submitted_region or (str(region_code or "").strip().upper() if region_code else ""),
        "trial": trial_res,
        "msg": str(reg.get("msg") or ""),
    }
