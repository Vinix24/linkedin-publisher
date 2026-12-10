"""Move the slot of one queued post: write ``slot`` and ``slot_time`` in its frontmatter and nothing else.

The slot is in neither the approval key nor the post key, so a moved post keeps its approval and its identity
in the receipts. What this must prevent is a post that is placed twice, or placed at once because its new slot
is already behind us. So, in this order:

1. the write lock, the same one ``publish`` takes and with the same wait, before anything is looked at;
2. the post is read under the lock. If its slot is already the new one nothing is written and the answer is
   "toegepast": a repeat after a crash does not write again;
3. a claim or a ``placed`` receipt for the post refuses it;
4. the compare-and-swap: when the caller says which slot it expects and the file has another, "conflict";
5. a new slot that is not after now + margin refuses, and so does a current slot that is within the margin
   while the package would still place it (its grace has not run out): the next run would post it.

Every outcome is one JSON line on stdout. Nothing here goes to LinkedIn."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from pathlib import Path

from . import approval, claims, frontmatter
from . import postqueue as queue
from . import writelock
from .api import PublisherError
from .config import TIME_RE, Config

DEFAULT_MARGIN_MINUTES = 30
APPLIED, REFUSED, CONFLICT, BUSY, ERROR = "toegepast", "geweigerd", "conflict", "bezet", "error"
EXIT_CODES = {APPLIED: 0, ERROR: 1, REFUSED: 2, CONFLICT: 3, BUSY: 6}


@dataclass
class Outcome:
    status: str
    reason: str = ""
    file: str | None = None
    slot: str | None = None
    time: str | None = None
    current_slot: str | None = None

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.status]

    def line(self) -> dict:
        return {"status": self.status, "file": self.file, "slot": self.slot, "time": self.time,
                "current_slot": self.current_slot, "reason": self.reason}


def _day(value: str) -> dt.date:
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"'{value}' is not a date in YYYY-MM-DD format") from None


def _clock(value: str) -> str:
    match = TIME_RE.match(value)
    if not match:
        raise ValueError(f"'{value}' is not a time in HH:MM format")
    return f"{int(match.group(1)):02d}:{match.group(2)}"


def apply(cfg: Config, path: Path, slot: str, time: str, *, expect_slot: str | None = None,
          expect_time: str | None = None, margin: int = DEFAULT_MARGIN_MINUTES, wait: float | None = None,
          now: dt.datetime | None = None) -> Outcome:
    """Move the post at ``path`` to ``slot`` (YYYY-MM-DD) and ``time`` (HH:MM). ``now`` is local wall time, like
    the slots. ``wait`` is how long to wait for the write lock (default: that of ``publish``)."""
    name = path.name
    try:
        new_day, new_time = _day(slot), _clock(time)
        want_day = _day(expect_slot) if expect_slot else None
        want_time = _clock(expect_time) if expect_time else None
    except ValueError as exc:
        return Outcome(REFUSED, str(exc), name)
    target = dt.datetime.combine(new_day, dt.time(*map(int, new_time.split(":"))))
    shown = {"file": name, "slot": new_day.isoformat(), "time": new_time}

    try:
        with writelock.write_lock(cfg.lock_file, wait):
            return _under_lock(cfg, path, new_day, new_time, target, want_day, want_time, margin,
                               now or dt.datetime.now(), shown)
    except writelock.LockBusy as exc:
        return Outcome(BUSY, f"lock bezet na {int(exc.seconds)} s, niets geschreven", **shown)
    except (PublisherError, OSError) as exc:
        return Outcome(ERROR, str(exc), **shown)


def _under_lock(cfg: Config, path: Path, new_day: dt.date, new_time: str, target: dt.datetime,
                want_day: dt.date | None, want_time: str | None, margin: int, now: dt.datetime,
                shown: dict) -> Outcome:
    def out(status: str, reason: str = "", current: dt.datetime | None = None) -> Outcome:
        return Outcome(status, reason, current_slot=current.isoformat() if current else None, **shown)

    if path.name not in {p.name for p in queue.queue_files(cfg)} or path.parent.resolve() != cfg.queue_dir.resolve():
        return out(REFUSED, f"{path.name} is not a post in the queue folder {cfg.queue_dir}")
    try:
        original = path.read_bytes()
        raw = original.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return out(REFUSED, f"cannot read the file as UTF-8 text: {exc}")
    post = queue.parse_post(path, raw)
    current = queue.slot_datetime(post.meta, cfg)
    if current == target and post.meta.get("slot_time") == new_time and post.meta.get("slot") == new_day.isoformat():
        return out(APPLIED, "het slot staat er al, niets geschreven", current)

    key = queue.post_key(post, cfg)
    if queue.load_states(cfg).get(key) == "placed":
        return out(REFUSED, "a placed receipt exists for this post", current)
    if claims.exists(cfg, key) or queue.held_by_earlier_attempt(cfg, post):
        return out(REFUSED, "a claim exists for this post: it is being sent, or an earlier attempt is unresolved", current)

    if (want_day and (current is None or current.date() != want_day)) or \
            (want_time and (current is None or f"{current:%H:%M}" != want_time)):
        return out(CONFLICT, "het huidige slot is niet het verwachte slot", current)

    earliest = now + dt.timedelta(minutes=margin)
    if target <= earliest:
        return out(REFUSED, f"het nieuwe slot ligt niet na nu + {margin} minuten", current)
    if current is not None and current <= earliest and now - current <= dt.timedelta(minutes=cfg.grace_minutes):
        return out(REFUSED, f"het huidige slot valt binnen nu + {margin} minuten: het package plaatst de post nu", current)

    before = (key, approval.check(post, cfg)[1])
    try:
        updated = frontmatter.set_fields(raw, {"slot": new_day.isoformat(), "slot_time": new_time})
    except ValueError as exc:
        return out(REFUSED, f"{exc}. The slot is written into the frontmatter", current)
    moved = queue.parse_post(path, updated)
    if (queue.post_key(moved, cfg), approval.check(moved, cfg)[1]) != before or \
            queue.slot_datetime(moved.meta, cfg) != target:
        raise PublisherError("the new frontmatter would change the identity of the post or not give the new slot. "
                             "Nothing was written")
    approval.replace_file(path, original, updated.encode("utf-8"), what="reschedule", command="reschedule")
    return out(APPLIED, "", current)
