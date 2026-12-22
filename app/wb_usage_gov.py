# -*- coding: utf-8 -*-
"""R4-1: Usage log governance — size/age rotation, gzip archival, and cleanup.

Pure Python stdlib only. Coordinates with `wb_usage_io.usage_lock` so active
`append_line()` writes and log rotations never race or drop lines.
"""

import gzip
import json
import os
import re
import threading
import time

import wb_usage_io

DEFAULT_ROTATE_MAX_MB = 32
DEFAULT_ROTATE_MAX_DAYS = 7
DEFAULT_ARCHIVE_KEEP_DAYS = 30

_ARCHIVE_NAME_RE = re.compile(r"^usage-(\d{8})-(\d{6})(?:-(\d+))?\.jsonl\.gz$")
_ROTATE_LOCK = threading.Lock()
_LAST_ROTATION_LOCK = threading.Lock()
_LAST_ROTATION_AT = {}

_REPLACE_RETRIES = 5
_REPLACE_RETRY_SLEEP = 0.05


def archive_dir(usage_dir):
    return os.path.join(str(usage_dir), "archive")


def _resolve_paths(usage_dir_or_log):
    raw = str(usage_dir_or_log)
    if raw.lower().endswith(".jsonl"):
        usage_log = raw
        usage_dir = os.path.dirname(raw) or "."
    else:
        usage_dir = raw
        usage_log = os.path.join(usage_dir, "usage.jsonl")
    return usage_dir, usage_log


def open_usage_binary(path):
    """Open a `.jsonl` or `.jsonl.gz` usage file in binary read mode."""
    if str(path).lower().endswith(".gz"):
        return gzip.open(path, "rb")
    return open(path, "rb")


def _oldest_row_timestamp(usage_log):
    """Return the `at` epoch from the first non-empty row, or file mtime as fallback."""
    try:
        st = os.stat(usage_log)
    except OSError:
        return None
    fallback = float(st.st_mtime)
    try:
        with open_usage_binary(usage_log) as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line.decode("utf-8", "replace"))
                except Exception:
                    return fallback
                if isinstance(row, dict):
                    at = row.get("at")
                    if not isinstance(at, bool) and isinstance(at, (int, float)) and at > 0:
                        return float(at)
                return fallback
    except Exception:
        return fallback
    return fallback


def should_rotate(usage_log, max_mb=DEFAULT_ROTATE_MAX_MB, max_days=DEFAULT_ROTATE_MAX_DAYS, now=None):
    """True when `usage_log` exists, is non-empty, and exceeds size or age threshold."""
    try:
        st = os.stat(usage_log)
    except OSError:
        return False
    if st.st_size <= 0:
        return False

    try:
        mb = int(max_mb)
    except (TypeError, ValueError):
        mb = DEFAULT_ROTATE_MAX_MB
    if mb > 0 and st.st_size >= mb * 1024 * 1024:
        return True

    try:
        days = int(max_days)
    except (TypeError, ValueError):
        days = DEFAULT_ROTATE_MAX_DAYS
    if days > 0:
        now_ts = time.time() if now is None else float(now)
        oldest = _oldest_row_timestamp(usage_log)
        if oldest is not None and oldest < now_ts - days * 86400:
            return True

    return False


def _parsed_archive_timestamp(filename):
    match = _ARCHIVE_NAME_RE.match(filename)
    if not match:
        return None
    stamp_str = match.group(1) + match.group(2)
    try:
        return float(time.mktime(time.strptime(stamp_str, "%Y%m%d%H%M%S")))
    except (ValueError, OverflowError):
        return None


def _archive_sort_key(path):
    name = os.path.basename(path)
    parsed = _parsed_archive_timestamp(name)
    try:
        st = os.stat(path)
        mtime = float(st.st_mtime)
    except OSError:
        mtime = 0.0
    ts = parsed if parsed is not None else mtime
    return (ts, mtime, name)


def _archive_age_timestamp(path):
    name = os.path.basename(path)
    parsed = _parsed_archive_timestamp(name)
    try:
        mtime = float(os.stat(path).st_mtime)
    except OSError:
        return parsed
    if parsed is not None:
        return min(parsed, mtime)
    return mtime


def _next_archive_path(arch_dir, now_ts):
    base_stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now_ts))
    candidate = os.path.join(arch_dir, f"usage-{base_stamp}.jsonl.gz")
    if not os.path.exists(candidate):
        return candidate
    idx = 1
    while True:
        candidate = os.path.join(arch_dir, f"usage-{base_stamp}-{idx}.jsonl.gz")
        if not os.path.exists(candidate):
            return candidate
        idx += 1


def cleanup_archives(usage_dir, keep_days=DEFAULT_ARCHIVE_KEEP_DAYS, now=None):
    """Delete `.jsonl.gz` archives older than `keep_days` (0 keeps indefinitely)."""
    try:
        days = int(keep_days)
    except (TypeError, ValueError):
        days = DEFAULT_ARCHIVE_KEEP_DAYS
    if days <= 0:
        return 0
    arch_dir = archive_dir(usage_dir)
    if not os.path.isdir(arch_dir):
        return 0
    now_ts = time.time() if now is None else float(now)
    cutoff = now_ts - days * 86400
    removed = 0
    for name in os.listdir(arch_dir):
        if not name.lower().endswith(".jsonl.gz"):
            continue
        full = os.path.join(arch_dir, name)
        if not os.path.isfile(full):
            continue
        ts = _archive_age_timestamp(full)
        if ts is not None and ts < cutoff:
            try:
                os.unlink(full)
                removed += 1
            except FileNotFoundError:
                pass
            except OSError:
                pass
    return removed


def list_archive_segments(usage_dir, since=None):
    """Return retained `.jsonl.gz` archive paths ordered oldest-first.

    When `since` is given, only archives with ``mtime >= since`` are returned.
    """
    arch_dir = archive_dir(usage_dir)
    if not os.path.isdir(arch_dir):
        return []
    since_ts = None if since is None else float(since)
    segments = []
    for name in os.listdir(arch_dir):
        if not name.lower().endswith(".jsonl.gz"):
            continue
        full = os.path.join(arch_dir, name)
        if not os.path.isfile(full):
            continue
        if since_ts is not None:
            try:
                if os.stat(full).st_mtime < since_ts:
                    continue
            except OSError:
                continue
        segments.append(full)
    segments.sort(key=_archive_sort_key)
    return segments


def archive_signature(usage_dir):
    """Return ordered tuple ``((name, size, mtime_ns), ...)`` of retained archives."""
    sig = []
    for full in list_archive_segments(usage_dir):
        try:
            st = os.stat(full)
            sig.append((os.path.basename(full), int(st.st_size), int(st.st_mtime_ns)))
        except OSError:
            continue
    return tuple(sig)


def rotate_usage_log(
    usage_dir,
    max_mb=DEFAULT_ROTATE_MAX_MB,
    max_days=DEFAULT_ROTATE_MAX_DAYS,
    keep_days=DEFAULT_ARCHIVE_KEEP_DAYS,
    force=False,
    now=None,
):
    """Atomically rotate `usage.jsonl` to `archive/usage-YYYYMMDD-HHMMSS.jsonl.gz`.

    Acquires `wb_usage_io.usage_lock(usage_log)` only long enough to verify and
    `os.replace` the active log to a staging path (with bounded Windows
    `PermissionError` retries). Compression runs outside the append lock under
    `_ROTATE_LOCK` so live appends never block on gzip.
    """
    resolved_dir, usage_log = _resolve_paths(usage_dir)
    now_ts = time.time() if now is None else float(now)

    with _ROTATE_LOCK:
        staging_path = None
        with wb_usage_io.usage_lock(usage_log):
            try:
                st = os.stat(usage_log)
            except OSError:
                st = None
            if st is None or st.st_size <= 0:
                cleaned = cleanup_archives(resolved_dir, keep_days=keep_days, now=now_ts)
                return {
                    "rotated": False,
                    "reason": "empty_or_missing",
                    "archive": None,
                    "cleaned": cleaned,
                }
            if not force and not should_rotate(
                usage_log, max_mb=max_mb, max_days=max_days, now=now_ts
            ):
                cleaned = cleanup_archives(resolved_dir, keep_days=keep_days, now=now_ts)
                return {
                    "rotated": False,
                    "reason": "not_due",
                    "archive": None,
                    "cleaned": cleaned,
                }

            candidate_staging = os.path.join(
                resolved_dir,
                ".usage.rotating.%d.%d.%d.jsonl"
                % (os.getpid(), threading.get_ident(), int(time.time() * 1000)),
            )
            moved = False
            for attempt in range(_REPLACE_RETRIES):
                try:
                    os.replace(usage_log, candidate_staging)
                    moved = True
                    break
                except PermissionError:
                    if attempt + 1 < _REPLACE_RETRIES:
                        time.sleep(_REPLACE_RETRY_SLEEP)
                except FileNotFoundError:
                    break
            if not moved:
                return {
                    "rotated": False,
                    "reason": "locked",
                    "archive": None,
                    "cleaned": 0,
                }
            staging_path = candidate_staging

        arch_dir = archive_dir(resolved_dir)
        os.makedirs(arch_dir, exist_ok=True)
        final_gz = _next_archive_path(arch_dir, now_ts)
        tmp_gz = "%s.%d.%d.tmp" % (final_gz, os.getpid(), threading.get_ident())
        try:
            with open(staging_path, "rb") as src, gzip.open(tmp_gz, "wb") as dst:
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    dst.write(chunk)
            os.replace(tmp_gz, final_gz)
            os.unlink(staging_path)
        except Exception as exc:
            try:
                if os.path.exists(tmp_gz):
                    os.unlink(tmp_gz)
            except OSError:
                pass
            return {
                "rotated": False,
                "reason": "compress_failed",
                "error": str(exc),
                "archive": None,
                "cleaned": 0,
            }

        cleaned = cleanup_archives(resolved_dir, keep_days=keep_days, now=now_ts)
        try:
            gz_bytes = int(os.path.getsize(final_gz))
        except OSError:
            gz_bytes = 0

        norm_dir = os.path.normcase(os.path.abspath(resolved_dir))
        with _LAST_ROTATION_LOCK:
            _LAST_ROTATION_AT[norm_dir] = now_ts

        return {
            "rotated": True,
            "archive": final_gz,
            "archive_name": os.path.basename(final_gz),
            "bytes": gz_bytes,
            "cleaned": cleaned,
            "at": now_ts,
        }


def governance_status(
    usage_dir,
    max_mb=None,
    max_days=None,
    keep_days=None,
    accounts_dir=None,
):
    """Return current usage log & archive governance metrics."""
    resolved_dir, usage_log = _resolve_paths(usage_dir)

    if accounts_dir and (max_mb is None or max_days is None or keep_days is None):
        try:
            import wb_settings
            if max_mb is None and hasattr(wb_settings, "usage_rotate_max_mb"):
                max_mb = wb_settings.usage_rotate_max_mb(accounts_dir)
            if max_days is None and hasattr(wb_settings, "usage_rotate_max_days"):
                max_days = wb_settings.usage_rotate_max_days(accounts_dir)
            if keep_days is None and hasattr(wb_settings, "usage_archive_keep_days"):
                keep_days = wb_settings.usage_archive_keep_days(accounts_dir)
        except Exception:
            pass

    if max_mb is None:
        max_mb = DEFAULT_ROTATE_MAX_MB
    if max_days is None:
        max_days = DEFAULT_ROTATE_MAX_DAYS
    if keep_days is None:
        keep_days = DEFAULT_ARCHIVE_KEEP_DAYS

    try:
        active_bytes = int(os.path.getsize(usage_log))
        active_exists = True
    except OSError:
        active_bytes = 0
        active_exists = False

    segments = list_archive_segments(resolved_dir)
    archive_bytes = 0
    archives = []
    for seg in segments:
        try:
            st = os.stat(seg)
            sz = int(st.st_size)
            mt = float(st.st_mtime)
        except OSError:
            continue
        archive_bytes += sz
        archives.append({
            "name": os.path.basename(seg),
            "bytes": sz,
            "mtime": mt,
        })

    norm_dir = os.path.normcase(os.path.abspath(resolved_dir))
    with _LAST_ROTATION_LOCK:
        last_rot = _LAST_ROTATION_AT.get(norm_dir)

    return {
        "active_exists": active_exists,
        "active_bytes": active_bytes,
        "archive_count": len(archives),
        "archive_bytes": archive_bytes,
        "archives": archives,
        "last_rotation_at": last_rot,
        "should_rotate": should_rotate(usage_log, max_mb=max_mb, max_days=max_days),
        "settings": {
            "usage_rotate_max_mb": int(max_mb),
            "usage_rotate_max_days": int(max_days),
            "usage_archive_keep_days": int(keep_days),
        },
    }
