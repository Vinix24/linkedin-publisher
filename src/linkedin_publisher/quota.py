"""A day counter for every call made with the community token.

LinkedIn allows 100 calls per member per app per day (reset 00:00 UTC) and sends no rate-limit headers, so the
package counts: per UTC date, in total and per kind, in ``cfg.quota_file``. A call is counted before it is made
(an attempt counts, also when it fails); main-token calls are another app and do not count. The counter never
stops a call: ``beschikbaar_voor_overig = daily_limit - posting_reserve - used_by_other``, never below 0.

The rewrite is a temporary file (synced) and ``os.replace``, under a short lock of its own: a read must not wait behind
a long publish. A counter that cannot be read or written is reported on stderr and the call goes on."""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import sys
from pathlib import Path
from typing import Any

from .config import Config
from .writelock import Budget, LockBusy, write_lock

KINDS = ("comment", "firstcomment", "page_post", "verify", "read_comments", "stats")
POSTING_KINDS = ("comment", "firstcomment", "page_post")    # what the reserve is kept for
KEEP_DAYS = 14
LOCK_WAIT_SECONDS = 5.0


class QuotaUnreadable(ValueError):
    """The counter file exists and is not a counter. It is left as it is, so the evidence stays."""


def utc_date(now: dt.datetime | None = None) -> str:
    """The UTC date of ``now`` (a time with a zone) or of the present. The zone of the process plays no part."""
    moment = now if now is not None else dt.datetime.now(dt.timezone.utc)
    if moment.tzinfo is None:
        raise ValueError("the time of a call must carry a time zone")
    return moment.astimezone(dt.timezone.utc).date().isoformat()


def _empty_day() -> dict[str, Any]:
    return {"total": 0, "kinds": {kind: 0 for kind in KINDS}}


def _whole(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise QuotaUnreadable(f"{where} is not a whole number of calls")
    return value


def _read_day(date: str, day: Any) -> dict[str, Any]:
    """One day, or QuotaUnreadable: not a YYYY-MM-DD date, an unknown kind, a bad number, or kinds not adding to total."""
    if dt.date.fromisoformat(date).isoformat() != date:
        raise QuotaUnreadable(f"{date!r} is not a UTC date (YYYY-MM-DD)")
    out = _empty_day()
    out["total"] = _whole(day["total"], f"{date} total")
    if set(day["kinds"]) - set(KINDS):
        raise QuotaUnreadable(f"{date} has kinds we do not count")
    out["kinds"].update({kind: _whole(n, f"{date} {kind}") for kind, n in day["kinds"].items()})
    if sum(out["kinds"].values()) != out["total"]:
        raise QuotaUnreadable(f"{date}: the kinds do not add up to the total")
    return out


def _load(path: Path) -> dict[str, dict[str, Any]]:
    """The days in the file. No file: no days. Anything that is not a counter raises QuotaUnreadable."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:        # ValueError covers bad JSON and bad UTF-8
        raise QuotaUnreadable(f"{path} cannot be read as a counter ({exc})") from exc
    days = doc.get("days") if isinstance(doc, dict) else None
    if not isinstance(days, dict):
        raise QuotaUnreadable(f"{path} has no 'days' table")
    out: dict[str, dict[str, Any]] = {}
    for date, day in days.items():
        try:
            out[date] = _read_day(date, day)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:    # QuotaUnreadable is a ValueError too
            raise QuotaUnreadable(f"{path}: day {date!r} is not a counter ({exc!r})") from exc
    return out


def _fsync_dir(folder: Path) -> None:
    with contextlib.suppress(OSError), os.fdopen(os.open(folder, os.O_RDONLY)) as handle:  # vnx-silent-except: rename only
        os.fsync(handle.fileno())


def _write(path: Path, days: dict[str, dict[str, Any]]) -> None:
    """Whole file or old file: a temporary file next to it, then a rename over the original."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"days": days}, indent=2, sort_keys=True, allow_nan=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())           # the bytes are on disk before the rename makes them the counter
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def count(cfg: Config, kind: str, now: dt.datetime | None = None) -> bool:
    """Count one call of ``kind`` on the UTC date of ``now``. True when written; False, with the reason on stderr,
    when the counter could not be updated (the call goes on). An unknown kind raises ValueError."""
    if kind not in KINDS:
        raise ValueError(f"unknown kind of call: {kind!r}")
    if now is not None:
        utc_date(now)           # a time without a zone is refused before the lock, not after waiting for it
    try:
        with write_lock(cfg.quota_file.with_suffix(".lock"), budget=Budget(LOCK_WAIT_SECONDS)):
            today = utc_date(now)       # the date is taken once the lock is ours: a wait may have crossed midnight
            first = dt.date.fromisoformat(today) - dt.timedelta(days=KEEP_DAYS - 1)
            days = _load(cfg.quota_file)
            day = days.setdefault(today, _empty_day())
            day["total"] += 1
            day["kinds"][kind] += 1
            _write(cfg.quota_file, {d: v for d, v in days.items() if dt.date.fromisoformat(d) >= first})
    except (QuotaUnreadable, LockBusy, OSError) as exc:
        print(f"WARNING: the call counter was not updated ({exc}). The call goes on.", file=sys.stderr)
        return False
    return True


def status(cfg: Config, now: dt.datetime | None = None) -> dict[str, Any]:
    """Today (UTC) as data. Reads only: no network, no lock. Raises QuotaUnreadable for a bad file."""
    today = utc_date(now)
    day = _load(cfg.quota_file).get(today, _empty_day())
    other = sum(n for kind, n in day["kinds"].items() if kind not in POSTING_KINDS)
    return {"datum": today, "totaal": day["total"], "per_soort": {kind: day["kinds"][kind] for kind in KINDS},
            "daily_limit": cfg.quota_daily_limit, "posting_reserve": cfg.quota_posting_reserve,
            "beschikbaar_voor_overig": max(0, cfg.quota_daily_limit - cfg.quota_posting_reserve - other)}
