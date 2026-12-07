"""How much of your Claude plan crew is using, shown as plan usage rather than money.

Two sources:
- Claude's own rate-limit report (sent with agent runs): whether the current
  5-hour/weekly window is OK, when it resets, and a % only when Claude reports one
  (it does so as you approach a limit).
- crew's own meter: what today's agent runs consumed, as a share of the daily
  allowance in crew.config.yaml (`budget.per_day_usd`). This is a meter only, used to
  pause runaway jobs before they eat your weekly limit; nothing is ever billed.
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

WINDOW_NAMES = {
    "five_hour": "5-hour",
    "seven_day": "weekly",
    "seven_day_opus": "weekly Opus",
    "seven_day_sonnet": "weekly Sonnet",
}


def bar(frac: float, width: int = 10, ascii_only: bool = False) -> str:
    frac = min(max(frac, 0.0), 1.0)
    full = round(frac * width)
    if frac > 0 and full == 0:
        full = 1
    if ascii_only:
        return "[" + "#" * full + "-" * (width - full) + "]"
    return "▰" * full + "▱" * (width - full)


def crew_share(budget: dict[str, Any]) -> float:
    cap = float(budget.get("day_cap") or 0)
    return float(budget.get("day_spent") or 0) / cap if cap > 0 else 0.0


def _hhmm(ts: Any) -> str:
    return datetime.fromtimestamp(float(ts)).strftime("%H:%M")


def plan_status(rate_info: dict[str, Any] | None, quota_until: Any = None) -> tuple[str, str]:
    """(text, level) for the Pro plan; level is ok | warn | limit | unknown."""
    if quota_until and float(quota_until) > time.time():
        return f"limit reached, resumes {_hhmm(quota_until)}", "limit"
    ri = rate_info or {}
    if not ri:
        return "no report yet", "unknown"
    window = WINDOW_NAMES.get(str(ri.get("limit_type") or ""), "usage")
    resets = ri.get("resets_at")
    reset_txt = f", resets {_hhmm(resets)}" if resets and float(resets) > time.time() else ""
    util = ri.get("utilization")
    pct = f"{float(util):.0%} of {window} limit" if util is not None else ""
    status = ri.get("status")
    if status == "rejected":
        return f"{window} limit reached{reset_txt}", "limit"
    if status == "allowed_warning":
        return f"{pct or f'near {window} limit'}{reset_txt}", "warn"
    return f"{pct or f'OK ({window} window)'}{reset_txt}", "ok"


def extra_usage(rate_info: dict[str, Any] | None) -> str | None:
    """'off' when Claude confirms nothing can be billed beyond the plan, 'ON' if it could."""
    s = (rate_info or {}).get("overage_status")
    if s == "rejected":
        return "off"
    if s in ("allowed", "allowed_warning"):
        return "ON"
    return None
