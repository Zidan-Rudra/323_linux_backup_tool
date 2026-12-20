import datetime as dt
import time

import pytest

from bksys.errors import BksysError
from bksys.repository import Snapshot
from bksys.retention import Policy, apply_policy, plan_forget

TZ = dt.timezone(dt.timedelta(hours=6))


@pytest.fixture(autouse=True)
def local_timezone(monkeypatch):
    """Policies group snapshots by local day, so pin the zone the test data uses."""
    with monkeypatch.context() as m:
        m.setenv("TZ", "UTC-6")  # POSIX sign convention: this is UTC+06:00
        time.tzset()
        yield
    time.tzset()


def snap(ts, set_name="system", tags=()):
    t = dt.datetime.fromisoformat(ts).replace(tzinfo=TZ)
    return Snapshot(id=t.strftime("%Y%m%d-%H%M%S-0000"), time=t.isoformat(), hostname="h",
                    source="/", tree="0" * 64, set=set_name, tags=list(tags))


def ids(snaps):
    return sorted(s.id[:15] for s in snaps)


def test_empty_policy_is_refused():
    with pytest.raises(BksysError):
        apply_policy([snap("2026-01-01T00:00:00")], Policy())


def test_keep_last():
    snaps = [snap("2026-01-0%dT10:00:00" % d) for d in range(1, 6)]
    keep, remove, _ = apply_policy(snaps, Policy(keep_last=2))
    assert ids(keep) == ["20260104-100000", "20260105-100000"]
    assert len(remove) == 3


def test_keep_daily_keeps_newest_of_each_day():
    snaps = [snap("2026-03-01T08:00:00"), snap("2026-03-01T20:00:00"),
             snap("2026-03-02T09:00:00"), snap("2026-03-02T21:00:00"),
             snap("2026-03-03T07:00:00")]
    keep, remove, reasons = apply_policy(snaps, Policy(keep_daily=2))
    assert ids(keep) == ["20260302-210000", "20260303-070000"]
    assert all("daily" in reasons[s.id] for s in keep)


def test_gfs_combination():
    snaps = []
    day = dt.datetime(2026, 1, 1, 3, 0)
    for i in range(120):          # 120 daily backups
        snaps.append(snap((day + dt.timedelta(days=i)).isoformat()))
    keep, remove, reasons = apply_policy(snaps, Policy(keep_daily=7, keep_weekly=4, keep_monthly=6))
    daily = [s for s in keep if "daily" in reasons[s.id]]
    weekly = [s for s in keep if "weekly" in reasons[s.id]]
    monthly = [s for s in keep if "monthly" in reasons[s.id]]
    assert len(daily) == 7 and len(weekly) == 4 and len(monthly) == 4  # Jan..Apr only
    assert len(keep) == len({s.id for s in keep})
    assert len(keep) + len(remove) == 120
    assert max(snaps, key=lambda s: s.time).id in {s.id for s in keep}


def test_keep_within_is_relative_to_newest_snapshot():
    snaps = [snap("2020-05-01T00:00:00"), snap("2020-05-05T00:00:00"), snap("2020-05-10T00:00:00")]
    keep, remove, _ = apply_policy(snaps, Policy(keep_within=dt.timedelta(days=6)))
    # even though these are years old, the latest ones survive
    assert ids(keep) == ["20200505-000000", "20200510-000000"]


def test_tagged_snapshots_are_kept():
    snaps = [snap("2026-01-01T00:00:00", tags=["pinned"]), snap("2026-01-02T00:00:00"),
             snap("2026-01-03T00:00:00")]
    keep, _, _ = apply_policy(snaps, Policy(keep_last=1, keep_tags=["pinned"]))
    assert ids(keep) == ["20260101-000000", "20260103-000000"]


def test_policy_applies_per_set():
    snaps = [snap("2026-01-01T00:00:00", "system"), snap("2026-01-02T00:00:00", "system"),
             snap("2026-01-01T12:00:00", "home")]
    keep, remove, _ = plan_forget(snaps, Policy(keep_last=1))
    assert {(s.set, s.id[:15]) for s in keep} == {("system", "20260102-000000"), ("home", "20260101-120000")}
    assert len(remove) == 1


def test_describe():
    p = Policy(keep_daily=7, keep_weekly=4, keep_within=dt.timedelta(days=2), keep_tags=["x"])
    assert p.describe() == "keep 7 daily, 4 weekly, all within 2d, tagged x"
