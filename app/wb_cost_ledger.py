# -*- coding: utf-8 -*-
"""R4-2: Request cost ledger (average credit per request) and idle weight fairness.

Pure Python stdlib only. Thread-safe with `threading.RLock`.
"""

import collections
import threading
import time

COST_LEDGER_MIN_TOKENS = 50
COST_LEDGER_MIN_ZERO_SAMPLES = 2
COST_LEDGER_TTL_SECONDS = 6 * 3600

_MAX_SAMPLES_PER_PAIR = 512


def idle_bonus(last_used_at, pool_started_at, added_at, now, per_hour, max_bonus):
    """Compute bounded idle weight boost for an account.

    Untouched accounts use ``max(pool_started_at, added_at or 0.0)`` as their
    reference timestamp so they start neutral (``0.0``) at startup or add time
    and accrue weight linearly up to ``max_bonus`` over time.
    """
    try:
        rate = float(per_hour or 0.0)
        cap = float(max_bonus or 0.0)
        now_ts = float(now)
    except (TypeError, ValueError):
        return 0.0
    if rate <= 0.0 or cap <= 0.0:
        return 0.0
    try:
        last_used = float(last_used_at or 0.0)
    except (TypeError, ValueError):
        last_used = 0.0
    try:
        started = float(pool_started_at or 0.0)
    except (TypeError, ValueError):
        started = 0.0
    try:
        added = float(added_at or 0.0)
    except (TypeError, ValueError):
        added = 0.0

    ref_ts = last_used if last_used > 0.0 else max(started, added)
    idle_hours = max(0.0, (now_ts - ref_ts) / 3600.0)
    return min(cap, idle_hours * rate)


class CostLedger:
    """Rolling-window per-(uid, model) credit-per-request ledger."""

    def __init__(
        self,
        ttl_seconds=COST_LEDGER_TTL_SECONDS,
        min_tokens=COST_LEDGER_MIN_TOKENS,
        min_zero_samples=COST_LEDGER_MIN_ZERO_SAMPLES,
    ):
        self.ttl_seconds = max(1.0, float(ttl_seconds))
        self.min_tokens = max(0, int(min_tokens))
        self.min_zero_samples = max(1, int(min_zero_samples))
        self._lock = threading.RLock()
        self._entries = {}

    def _prune_key(self, dq, cutoff):
        while dq and dq[0][0] < cutoff:
            dq.popleft()

    def _sweep_expired(self, cutoff):
        for key in list(self._entries.keys()):
            dq = self._entries[key]
            self._prune_key(dq, cutoff)
            if not dq:
                self._entries.pop(key, None)

    def record(self, uid, model, credit, total_tokens=0, is_probe=False, now=None):
        """Record a completed chat request's credit cost.

        Ignores probe requests and tiny zero-credit requests
        (``total_tokens < COST_LEDGER_MIN_TOKENS and credit <= 0``) so probes
        never bias an account/model into looking free.
        """
        uid_s = str(uid or "").strip()
        model_s = str(model or "").strip()
        if not uid_s or not model_s or is_probe:
            return False
        try:
            credit_val = float(credit if credit is not None else 0.0)
        except (TypeError, ValueError):
            credit_val = 0.0
        if credit_val < 0.0:
            credit_val = 0.0
        try:
            tokens_val = int(total_tokens or 0)
        except (TypeError, ValueError):
            tokens_val = 0

        if tokens_val < self.min_tokens and credit_val <= 0.0:
            return False

        ts = time.time() if now is None else float(now)
        cutoff = ts - self.ttl_seconds
        key = (uid_s, model_s)
        with self._lock:
            dq = self._entries.get(key)
            if dq is None:
                if len(self._entries) > 1024:
                    self._sweep_expired(cutoff)
                dq = collections.deque(maxlen=_MAX_SAMPLES_PER_PAIR)
                self._entries[key] = dq
            else:
                self._prune_key(dq, cutoff)
            dq.append((ts, credit_val))
        return True

    def _sample_summary(self, uid, model, now=None):
        uid_s = str(uid or "").strip()
        model_s = str(model or "").strip()
        if not uid_s or not model_s:
            return 0, 0.0
        ts = time.time() if now is None else float(now)
        cutoff = ts - self.ttl_seconds
        key = (uid_s, model_s)
        with self._lock:
            dq = self._entries.get(key)
            if not dq:
                return 0, 0.0
            self._prune_key(dq, cutoff)
            if not dq:
                self._entries.pop(key, None)
                return 0, 0.0
            count = len(dq)
            total_credit = sum(item[1] for item in dq)
            return count, total_credit

    def avg_credit(self, uid, model, now=None):
        """Return average credit per request for ``(uid, model)``, or None if no samples."""
        count, total_credit = self._sample_summary(uid, model, now=now)
        if count <= 0:
            return None
        return total_credit / float(count)

    def cost_weight(self, uid, model, now=None):
        """Return scheduling weight in [0.25, 4.0] based on average credit per request."""
        count, total_credit = self._sample_summary(uid, model, now=now)
        if count <= 0:
            return 1.0
        avg = total_credit / float(count)
        if avg <= 0.0:
            if count < self.min_zero_samples:
                return 1.0
            return 4.0
        return max(0.25, 2.0 / (1.0 + avg))

    def stats(self, now=None):
        """Return a snapshot of active cost-ledger entries (for diagnostics)."""
        ts = time.time() if now is None else float(now)
        cutoff = ts - self.ttl_seconds
        out = {}
        with self._lock:
            self._sweep_expired(cutoff)
            for (uid_s, model_s), dq in self._entries.items():
                count = len(dq)
                total = sum(item[1] for item in dq)
                avg = total / float(count) if count > 0 else 0.0
                if count <= 0:
                    weight = 1.0
                elif avg <= 0.0:
                    weight = 4.0 if count >= self.min_zero_samples else 1.0
                else:
                    weight = max(0.25, 2.0 / (1.0 + avg))
                out[f"{uid_s}:{model_s}"] = {
                    "uid": uid_s,
                    "model": model_s,
                    "samples": count,
                    "avg_credit": round(avg, 4),
                    "weight": round(weight, 4),
                }
        return out

    def clear(self):
        with self._lock:
            self._entries.clear()
