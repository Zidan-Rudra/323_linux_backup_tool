"""Retention policies ("forget"): decide which snapshots to keep.

The original tool could only delete the single oldest archive. Here we use
the grandfather-father-son scheme found in restic and borg:

    keep_last    the N most recent snapshots
    keep_hourly  the newest snapshot of each of the last N hours that have one
    keep_daily   ... of each of the last N days
    keep_weekly  ... of each of the last N ISO weeks
    keep_monthly ... of each of the last N months
    keep_yearly  ... of each of the last N years
    keep_within  everything newer than DURATION before the *newest* snapshot
    keep_tags    snapshots carrying any of these tags are always kept

keep_within is measured from the newest snapshot rather than "now", so a
machine that stopped backing up months ago does not silently lose its
last good snapshots the next time forget runs.

Policies are applied per group (set, hostname, source) so that, say, the
"home" set's snapshots never count towards the "system" set's quota.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .errors import BksysError
from .repository import Snapshot
from .util import format_timedelta


@dataclass
class Policy:
    keep_last: int = 0
    keep_hourly: int = 0
    keep_daily: int = 0
    keep_weekly: int = 0
    keep_monthly: int = 0
    keep_yearly: int = 0
    keep_within: Optional[_dt.timedelta] = None
    keep_tags: List[str] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not any([self.keep_last, self.keep_hourly, self.keep_daily, self.keep_weekly,
                        self.keep_monthly, self.keep_yearly, self.keep_within, self.keep_tags])

    def describe(self) -> str:
        parts = []
        for name in ("last", "hourly", "daily", "weekly", "monthly", "yearly"):
            n = getattr(self, "keep_" + name)
            if n:
                parts.append("%d %s" % (n, name))
        if self.keep_within:
            parts.append("all within %s" % format_timedelta(self.keep_within))
        if self.keep_tags:
            parts.append("tagged %s" % ",".join(self.keep_tags))
        return "keep " + ", ".join(parts) if parts else "(empty policy)"


def _bucket_fns() -> List[Tuple[str, Callable[[_dt.datetime], object]]]:
    return [
        ("hourly", lambda d: (d.year, d.month, d.day, d.hour)),
        ("daily", lambda d: (d.year, d.month, d.day)),
        ("weekly", lambda d: d.isocalendar()[:2]),
        ("monthly", lambda d: (d.year, d.month)),
        ("yearly", lambda d: d.year),
    ]


def apply_policy(snapshots: Sequence[Snapshot], policy: Policy) -> Tuple[List[Snapshot], List[Snapshot], Dict[str, List[str]]]:
    """Return (keep, remove, reasons) for one group of snapshots."""
    if policy.is_empty():
        raise BksysError("refusing to forget with an empty policy: that would delete every snapshot")
    ordered = sorted(snapshots, key=lambda s: (s.datetime, s.id), reverse=True)
    reasons: Dict[str, List[str]] = {s.id: [] for s in ordered}

    for i, s in enumerate(ordered):
        if i < policy.keep_last:
            reasons[s.id].append("last")
        if policy.keep_tags and set(s.tags) & set(policy.keep_tags):
            reasons[s.id].append("tagged")

    for name, fn in _bucket_fns():
        limit = getattr(policy, "keep_" + name)
        if not limit:
            continue
        seen = 0
        last_bucket = object()
        for s in ordered:
            b = fn(s.datetime.astimezone())
            if b != last_bucket:
                last_bucket = b
                if seen < limit:
                    reasons[s.id].append(name)
                seen += 1

    if policy.keep_within and ordered:
        newest = ordered[0].datetime
        for s in ordered:
            if newest - s.datetime <= policy.keep_within:
                reasons[s.id].append("within")

    keep = [s for s in ordered if reasons[s.id]]
    remove = [s for s in ordered if not reasons[s.id]]
    return keep, remove, reasons


def group_key(s: Snapshot) -> Tuple[str, str, str]:
    return (s.set, s.hostname, s.source)


def plan_forget(snapshots: Sequence[Snapshot], policy: Policy) -> Tuple[List[Snapshot], List[Snapshot], Dict[str, List[str]]]:
    groups: Dict[Tuple[str, str, str], List[Snapshot]] = {}
    for s in snapshots:
        groups.setdefault(group_key(s), []).append(s)
    keep_all, remove_all, reasons_all = [], [], {}
    for key in sorted(groups):
        keep, remove, reasons = apply_policy(groups[key], policy)
        keep_all.extend(keep)
        remove_all.extend(remove)
        reasons_all.update(reasons)
    return keep_all, remove_all, reasons_all
