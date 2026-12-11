"""Move the slot of one queued post: write ``slot`` and ``slot_time`` in its frontmatter and nothing else.

The slot is in neither the approval key nor the post key, so a moved post keeps both. What this must prevent is a
post placed twice, or placed at once. In this order: the write lock (as ``publish``, same wait); a ``slot`` or
``slot_time`` that is not one plain line refuses; a slot that is already the new one is "toegepast" without a
write (that confirms the wanted state only, ``placed`` and ``claim`` say whether the post is still movable);
a placed receipt or any claim on the file refuses; the compare-and-swap ("conflict"); a new or current slot not
after now + margin refuses, with a "now" read after the lock was taken. Times are UTC moments computed from the
local time of the process, as ``publish`` reads it, and a new wall time that does not exist or happens twice is refused. One JSON line per outcome, nothing to LinkedIn."""
from __future__ import annotations

import datetime as dt
import re
from typing import Callable
from dataclasses import dataclass
from pathlib import Path

from . import approval, claims, frontmatter
from . import postqueue as queue
from . import writelock
from .api import PublisherError
from .config import TIME_RE, Config

DEFAULT_MARGIN_MINUTES = 30
MAX_MARGIN_MINUTES = 1440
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
    placed: bool | None = None      # a placed receipt exists for the post; None when it was not looked at
    claim: bool | None = None       # a claim names the post or its file; None when it was not looked at

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.status]

    def line(self) -> dict:
        return {"status": self.status, "file": self.file, "slot": self.slot, "time": self.time,
                "current_slot": self.current_slot, "placed": self.placed, "claim": self.claim,
                "reason": self.reason}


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


def margin_of(value: int | str) -> int:
    """The margin as whole minutes, 0 to ``MAX_MARGIN_MINUTES``. Anything else raises ValueError."""
    whole = isinstance(value, int) and not isinstance(value, bool) or isinstance(value, str) and re.fullmatch(r"[0-9]{1,6}", value)
    if not whole or not 0 <= int(value) <= MAX_MARGIN_MINUTES:
        raise ValueError(f"the margin must be a whole number of minutes from 0 to {MAX_MARGIN_MINUTES}")
    return int(value)


_SLOT_KEY = re.compile(r"(slot|slot_time)[ \t]*:(.*)$")
_COMMENT = re.compile(r"[ \t]+#.*$")
_SLOT_LINE = re.compile(r"(slot|slot_time)[ \t]*:")


def without_slot_lines(raw: bytes) -> bytes:
    """The file without its ``slot`` and ``slot_time`` lines in the frontmatter: what a ``reschedule`` does not
    touch. A line of the text that starts with ``slot:`` is not one of them: a change there is a person at work.
    The frontmatter ends where ``frontmatter.closing_index`` says, as for the reader of the post."""
    lines = raw.decode("utf-8", "surrogateescape").splitlines(keepends=True)
    closing = frontmatter.closing_index(lines) or 0
    kept = [line for i, line in enumerate(lines) if not (0 < i < closing and _SLOT_LINE.match(line))]
    return "".join(kept).encode("utf-8", "surrogateescape")


def single_line_problem(raw: str) -> str | None:
    """Why ``slot`` or ``slot_time`` is not one plain line in the frontmatter, or None. Rewriting such a value
    would drop the lines that belong to it."""
    lines = raw.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    closing = frontmatter.closing_index(lines) or len(lines)
    for i in range(1, closing):
        match = _SLOT_KEY.match(lines[i])
        if not match:
            continue
        value = _COMMENT.sub("", match.group(2)).strip()
        goes_on = i + 1 < closing and lines[i + 1][:1] in (" ", "\t") and lines[i + 1].strip()
        open_quote = value[:1] in ("'", '"') and (len(value) < 2 or value[-1] != value[0])
        if value[:1] in ("|", ">", "[", "{") or open_quote or goes_on:
            return f"{match.group(1)} is not a single plain line in the frontmatter"
    return None


def apply(cfg: Config, path: Path, slot: str, time: str, *, expect_slot: str | None = None,
          expect_time: str | None = None, margin: int | str = DEFAULT_MARGIN_MINUTES, wait: float | None = None,
          now: dt.datetime | Callable[[], dt.datetime] | None = None) -> Outcome:
    """Move the post at ``path`` to ``slot`` (YYYY-MM-DD) and ``time`` (HH:MM), local time of this
    process (``TZ``, as ``datetime.now()`` reads it). ``now`` is a moment: aware, or naive local time, or a function that returns one, which is
    called after the write lock is taken. ``wait`` is how long to wait for the write lock (default: that of
    ``publish``)."""
    name = path.name
    try:
        new_day, new_time = _day(slot), _clock(time)
        want_day = _day(expect_slot) if expect_slot else None
        want_time = _clock(expect_time) if expect_time else None
        minutes = margin_of(margin)
        wait = None if wait is None else writelock.wait_of(wait)
    except ValueError as exc:
        return Outcome(REFUSED, str(exc), name)
    target = dt.datetime.combine(new_day, dt.time(*map(int, new_time.split(":"))))
    shown = {"file": name, "slot": new_day.isoformat(), "time": new_time}
    kind = queue.wall_kind(target)
    if kind != "ok":
        why = "does not exist: the clock jumps over it" if kind == "gap" else "happens twice: the clock goes back over it"
        return Outcome(REFUSED, f"{new_day.isoformat()} {new_time} {why} in the local time of this computer. Choose another time", **shown)
    try:
        with writelock.write_lock(cfg.lock_file, wait):
            return _under_lock(cfg, path, new_day, new_time, target, want_day, want_time, minutes, now, shown)
    except writelock.LockBusy as exc:
        return Outcome(BUSY, f"lock bezet na {int(exc.seconds)} s, niets geschreven", **shown)
    except (PublisherError, queue.QueueUnreadable, OSError) as exc:
        return Outcome(ERROR, str(exc), **shown)
    except Exception as exc:    # a file the package cannot make sense of: say which kind, never what it holds
        return Outcome(ERROR, f"{type(exc).__name__}: a file of the queue or the receipts cannot be read", **shown)


def _under_lock(cfg: Config, path: Path, new_day: dt.date, new_time: str, target: dt.datetime,
                want_day: dt.date | None, want_time: str | None, margin: int, now,
                shown: dict) -> Outcome:
    seen: dict = {}

    def out(status: str, reason: str = "", current: dt.datetime | None = None) -> Outcome:
        return Outcome(status, reason, current_slot=current.isoformat() if current else None, **seen, **shown)

    if path.name not in {p.name for p in queue.queue_files(cfg)} or path.parent.resolve() != cfg.queue_dir.resolve():
        return out(REFUSED, f"{path.name} is not a post in the queue folder {cfg.queue_dir}")
    try:
        original = path.read_bytes()
        raw = original.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return out(REFUSED, f"cannot read the file as UTF-8 text: {type(exc).__name__}")
    problem = single_line_problem(raw)
    if problem:
        return out(REFUSED, f"{problem}. Nothing was written")
    post = queue.parse_post(path, raw)
    current = queue.slot_datetime(post.meta, cfg)
    key = queue.post_key(post, cfg)
    seen["placed"] = queue.load_states(cfg).get(key) == "placed"
    seen["claim"] = claims.exists(cfg, key) or claims.held_for_file(cfg, path.name)
    if current == target and post.meta.get("slot_time") == new_time and post.meta.get("slot") == new_day.isoformat():
        return out(APPLIED, "het slot staat er al, niets geschreven. Dit bevestigt het slot, niet dat de post "
                            "nog verzetbaar is: zie placed en claim", current)

    if seen["placed"]:
        return out(REFUSED, "a placed receipt exists for this post", current)
    if seen["claim"]:
        return out(REFUSED, "a claim exists for this post or its file: it is being sent, or an earlier attempt "
                            "is unresolved", current)

    if (want_day and (current is None or current.date() != want_day)) or \
            (want_time and (current is None or f"{current:%H:%M}" != want_time)):
        return out(CONFLICT, "het huidige slot is niet het verwachte slot", current)

    moment = now() if callable(now) else now or queue.wall_now()       # read under the lock, not before it
    moment = queue.wall_instant(moment) if moment.tzinfo is None else moment.astimezone(dt.UTC)
    earliest = moment + dt.timedelta(minutes=margin)
    if queue.wall_instant(target) <= earliest:
        return out(REFUSED, f"het nieuwe slot ligt niet na nu + {margin} minuten", current)
    if current is not None and queue.wall_instant(current) <= earliest:
        return out(REFUSED, f"het huidige slot ligt niet na nu + {margin} minuten: het package plaatst de post nu "
                            "of heeft het gemist. Een verzet zou het niet veilig terugzetten", current)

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
