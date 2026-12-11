"""The queue as data: one entry per post, for ``queue`` and ``queue --json``.

It only reads. It sends nothing, takes no claim and no lock, writes no receipt and raises no alert, so a program
may run it every few minutes without any effect on the posts. A queue it cannot read completely is an error:
never a list with a post missing."""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

from . import approval, claims
from . import postqueue as queue
from .config import Config

SCHEMA = 1
EXTERNAL = "external"


class QueueListError(Exception):
    """A post in the queue cannot be read. The whole listing fails with it."""


def entries(cfg: Config) -> list[dict[str, Any]]:
    """One entry per post file, in file name order. Raises ``queue.QueueUnreadable`` or ``QueueListError``."""
    states = queue.load_states(cfg)
    zone = queue.slot_zone(cfg)
    out = []
    for path in queue.queue_files(cfg):
        try:
            post = queue.read_post(path)
            key = queue.post_key(post, cfg)
            state = EXTERNAL if approval.is_external(post, cfg) else approval.check(post, cfg)[0]
        except (OSError, UnicodeDecodeError) as exc:
            raise QueueListError(f"{path.name}: cannot be read: {exc}") from exc
        instant = queue.slot_instant(post.meta, cfg)      # the moment publish acts on the slot, DST included
        out.append({
            "file": str(path.resolve()),
            "post_key": key,
            "slot": instant.astimezone(zone).isoformat() if instant else None,   # in the zone of the slots
            "status": states.get(key),                                    # the outcome in the receipts, None without one
            "frontmatter_status": post.meta.get("status") or None,
            "language": None,                                             # the package has no notion of a language
            "approval": state,
            "claim": claims.exists(cfg, key),
            "placed": states.get(key) == "placed",
        })
    return out


def document(cfg: Config, now: dt.datetime | None = None) -> dict[str, Any]:
    moment = now or dt.datetime.now().astimezone()
    return {"schema": SCHEMA, "generated_at": moment.isoformat(timespec="seconds"), "posts": entries(cfg)}


def describe(entry: dict[str, Any]) -> str:
    """One line for a person."""
    slot = dt.datetime.fromisoformat(entry["slot"]).strftime("%Y-%m-%d %H:%M") if entry["slot"] else "no slot"
    notes = [f"approval {entry['approval']}"]
    if entry["status"]:
        notes.append(entry["status"])
    if entry["claim"]:
        notes.append("claim")
    return f"{slot:<16}  {Path(entry['file']).name}  ({', '.join(notes)})"
