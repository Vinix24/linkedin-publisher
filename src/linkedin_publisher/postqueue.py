"""The queue: Markdown files with a slot, and what happens to them after posting."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import claims, frontmatter, littletext
from .cloud import local_timezone
from .config import TIME_RE, Config, parse_delay

IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif")
VIDEO_SUFFIXES = (".mp4",)
# LinkedIn's limits for a feed video: MP4, 75 KB to 500 MB, 3 seconds to 30 minutes.
# Size is checked here, before anything is sent. Length only LinkedIn can judge.
VIDEO_MIN_BYTES = 75 * 1024
VIDEO_MAX_BYTES = 500 * 1024 * 1024
DOCUMENT_SUFFIXES = (".pdf",)
# LinkedIn's limits for a document post: PDF, up to 100 MB and 300 pages. Size is
# checked here, before anything is sent. Pages only LinkedIn can judge: counting them
# would need a PDF library.
DOCUMENT_MAX_BYTES = 100 * 1024 * 1024


@dataclass
class Post:
    path: Path
    meta: dict[str, str]
    body: str
    fm_lines: list[str]
    image: Path | None
    due: dt.datetime | None = None
    reason: str = ""
    stranded: bool = False
    video: Path | None = None
    document: Path | None = None
    comment: str | None = None
    comment_path: Path | None = None
    raw: str = ""             # the text of the file as it was read, to see under the lock whether it changed


COMMENT_SUFFIX = ".comment.md"


def comment_path_for(md_path: Path) -> Path:
    """The first comment of a post is a file with the same name: post.md + post.comment.md."""
    return md_path.with_name(md_path.stem + COMMENT_SUFFIX)


def comment_delay(post: Post, cfg: Config) -> int:
    """Minutes between the post and its first comment: the post's ``comment_delay`` field, else the
    ``[community] comment_delay`` default. Raises ValueError when the field is not a delay."""
    raw = post.meta.get("comment_delay")
    return cfg.comment_delay_minutes if raw is None or not raw.strip() else parse_delay(raw)


def find_image(md_path: Path) -> Path | None:
    """An image belongs to a post when it has the same name: post.md + post.png."""
    for suffix in IMAGE_SUFFIXES:
        candidate = md_path.with_suffix(suffix)
        if candidate.exists():
            return candidate
    return None


def find_video(md_path: Path) -> Path | None:
    """A video belongs to a post the same way an image does: post.md + post.mp4."""
    for suffix in VIDEO_SUFFIXES:
        candidate = md_path.with_suffix(suffix)
        if candidate.exists():
            return candidate
    return None


def find_document(md_path: Path) -> Path | None:
    """A PDF belongs to a post the same way an image does: post.md + post.pdf."""
    for suffix in DOCUMENT_SUFFIXES:
        candidate = md_path.with_suffix(suffix)
        if candidate.exists():
            return candidate
    return None


def read_post(md_path: Path) -> Post:
    return parse_post(md_path, md_path.read_text(encoding="utf-8"))


def parse_post(md_path: Path, raw: str) -> Post:
    fm_lines, body = frontmatter.split(raw)
    comment_path = comment_path_for(md_path)
    has_comment = comment_path.exists()
    return Post(path=md_path, meta=frontmatter.parse(fm_lines), body=body.strip(),
                fm_lines=fm_lines, image=find_image(md_path), video=find_video(md_path),
                document=find_document(md_path),
                comment=comment_path.read_text(encoding="utf-8").strip() if has_comment else None,
                comment_path=comment_path if has_comment else None, raw=raw)


@dataclass
class Outgoing:
    """The parts of a post that are handed to LinkedIn, decided by its format."""
    image: Path | None
    video: Path | None
    document: Path | None
    title: str | None
    alt_text: str | None


def outgoing(post: Post) -> Outgoing:
    """A file next to a post that its format does not use is never sent. Posting and the
    approval key both read this, so they cannot disagree about what goes out."""
    fmt = post.meta.get("format")
    document = post.document if fmt == "document" else None
    return Outgoing(
        image=post.image if fmt == "image" else None,
        video=post.video if fmt == "video" else None,
        document=document,
        title=post.meta.get("document_title") if document else post.meta.get("video_title"),
        alt_text=post.meta.get("alt_text"))


def post_text(body: str, notes_headings: tuple[str, ...]) -> str:
    """The part that gets posted: everything up to a line with only ``---`` or
    up to a heading named in notes_headings. What follows is private notes."""
    alternatives = [r"---[ \t]*$"]
    alternatives += [rf"#{{1,6}}[ \t]+{re.escape(h)}\b" for h in notes_headings]
    cut = re.search(rf"^[ \t]*(?:{'|'.join(alternatives)})", body, flags=re.M)
    return (body[:cut.start()] if cut else body).strip()


def content_key(text: str) -> str:
    """Identity of a post by its text, not by its filename.

    A renamed file, or a status someone set back by hand, must not break the
    link with a placement that already happened."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def page_name(post: Post) -> str:
    """The page named in the ``author`` field, or "" for a post that goes out as the member."""
    return (post.meta.get("author") or "").strip()


def author_of(post: Post, cfg: Config) -> str | None:
    """Who a post goes out as: None for the member, the organization URN for a configured page, and
    ``page:<name>`` for a name the configuration does not know (``content_problem`` refuses that post)."""
    name = page_name(post)
    return (cfg.pages.get(name) or f"page:{name}") if name else None


def post_key(post: Post, cfg: Config) -> str:
    """The identity of a post in the receipts and the claims: its text, and for a page post its page too.

    A post without ``author`` has the key of its text alone, as before pages existed, so its receipts still
    count. A page post adds the organization URN, not the name: the same text may go out once as the member
    and once on each page, and renaming the page in the configuration cannot post it twice on the same page."""
    text = post_text(post.body, cfg.notes_headings)
    author = author_of(post, cfg)
    return content_key(text if author is None else f"{author}\0{text}")


def slot_datetime(meta: dict[str, str], cfg: Config) -> dt.datetime | None:
    raw_slot = meta.get("slot")
    if not raw_slot:
        return None
    try:
        day = dt.date.fromisoformat(raw_slot)
    except ValueError:
        return None
    explicit = meta.get("slot_time")
    if explicit:
        match = TIME_RE.match(explicit)
        if not match:
            return None
        hour, minute = int(match.group(1)), int(match.group(2))
    else:
        hour, minute = (int(x) for x in cfg.slot_times[day.weekday()].split(":"))
    return dt.datetime.combine(day, dt.time(hour, minute))


def slot_zone(cfg: Config) -> ZoneInfo:
    """The one zone of every clock in the package: ``[slots] timezone``, else ``TZ`` from the environment when it
    names an IANA zone (the cloud workflow sets it on a runner that has UTC in /etc/localtime), else the zone of
    /etc/localtime, else UTC. ``publish``, ``queue --json`` and ``reschedule`` all take their "now" from it."""
    if cfg.timezone:
        return ZoneInfo(cfg.timezone)
    try:
        return ZoneInfo(os.environ.get("TZ", "").lstrip(":"))
    except (ValueError, OSError, KeyError):         # empty, not a name, or a name this system does not have
        return ZoneInfo(local_timezone())


def wall_now(cfg: Config) -> dt.datetime:
    """Now as naive wall time in ``slot_zone``, what ``publish`` compares a slot with. The fold is kept."""
    return dt.datetime.now(slot_zone(cfg)).replace(tzinfo=None)


def wall_kind(wall: dt.datetime, zone: ZoneInfo) -> str:
    """``ok``, ``gap`` (the wall time never occurs: the clock jumps over it) or ``fold`` (it occurs twice)."""
    first = wall.replace(tzinfo=zone, fold=0)
    second = wall.replace(tzinfo=zone, fold=1)
    if first.utcoffset() != second.utcoffset():
        return "fold" if second.astimezone(dt.UTC) > first.astimezone(dt.UTC) else "gap"
    return "ok"


def wall_instant(wall: dt.datetime, zone: ZoneInfo) -> dt.datetime:
    """The UTC moment a clock showing local time first reaches ``wall``, which is when ``publish`` (it compares
    wall time) treats the slot as reached: the first of a time that happens twice, the end of a jump."""
    wall = wall.replace(tzinfo=None)        # a fold=1 reading (the second 02:40) stays the second one
    while wall_kind(wall, zone) == "gap":
        wall += dt.timedelta(minutes=1)
    return wall.replace(tzinfo=zone).astimezone(dt.UTC)


def slot_instant(meta: dict[str, str], cfg: Config) -> dt.datetime | None:
    """``slot_datetime`` as an aware UTC moment, the one ``publish`` acts on. ``None`` without a usable slot."""
    wall = slot_datetime(meta, cfg)
    return wall_instant(wall, slot_zone(cfg)) if wall else None


def content_problem(post: Post, cfg: Config) -> str | None:
    """Objections to the content itself, regardless of timing."""
    text = post_text(post.body, cfg.notes_headings)
    if not text:
        return "empty post text"
    if post.comment_path and not post.comment:
        return f"{post.comment_path.name} is empty. Write the first comment in it, or remove the file"
    name = page_name(post)
    if name and name not in cfg.pages:
        return f"author: '{name}' is not a page in the configuration. Add [pages.{name}], or remove the author field"
    if name and post.comment_path:
        return (f"a post that goes out as a page has no first comment. Remove {post.comment_path.name}, "
                "or remove the author field")
    if "comment_delay" in post.meta:
        try:
            parse_delay(post.meta["comment_delay"] or "")
        except ValueError as exc:
            return f"comment_delay: {exc}"
    if post.meta.get("format") == "image":
        if not post.image:
            return "format is image but there is no image file next to the post"
        if not post.meta.get("alt_text"):
            return "image without alt_text"
    if post.meta.get("format") == "video":
        if not post.video:
            return "format is video but there is no .mp4 file next to the post"
        size = post.video.stat().st_size
        if size < VIDEO_MIN_BYTES:
            return f"video is {size} bytes, LinkedIn needs at least 75 KB"
        if size > VIDEO_MAX_BYTES:
            return f"video is {size // (1024 * 1024)} MB, LinkedIn accepts at most 500 MB"
    if post.meta.get("format") == "document":
        if not post.document:
            return "format is document but there is no .pdf file next to the post"
        if not post.meta.get("document_title"):
            return "document without document_title"
        size = post.document.stat().st_size
        if size == 0:
            return "document is an empty file"
        if size > DOCUMENT_MAX_BYTES:
            return f"document is {size // (1024 * 1024)} MB, LinkedIn accepts at most 100 MB"
    leftover = littletext.find_unescaped(littletext.prepare(text))
    if leftover:
        return f"preflight refused: unescaped reserved character ({', '.join(sorted(set(leftover)))})"
    return None


class QueueUnreadable(Exception):
    """The queue folder is missing, or this process may not look inside it."""


def queue_files(cfg: Config) -> list[Path]:
    """The posts in the queue folder.

    A folder that cannot be read is an error, never an empty queue. Path.glob swallows
    the PermissionError, and on macOS a launchd job without Full Disk Access gets exactly
    that for anything under ~/Desktop or ~/Documents. The run then reported "Nothing is
    due" while a post was waiting (26-09-2026, 11:30)."""
    try:
        names = os.listdir(cfg.queue_dir)
    except FileNotFoundError as exc:
        raise QueueUnreadable(f"queue folder not found: {cfg.queue_dir}") from exc
    except PermissionError as exc:
        raise QueueUnreadable(
            f"no permission to read the queue folder {cfg.queue_dir}. On macOS, give the Python "
            "that runs this tool Full Disk Access, or move the queue out of Desktop and "
            "Documents.") from exc
    return sorted(cfg.queue_dir / n for n in names
                  if n.endswith(".md") and not n.endswith(COMMENT_SUFFIX) and n.lower() != "readme.md")


def held_by_earlier_attempt(cfg: Config, post: Post) -> bool:
    """A post with a measure line whose file a claim names, under any text.

    The number of a measure line is the one part of a post that may change after the approval, so
    a digits-only edit by hand after an unclear send attempt (``uncertain``, a crash, ``placed`` with
    a failed move) keeps the approval. The text has a new hash then: no receipt and no claim knows
    it, while the claim of the attempt still names the file. Every other post is judged by its text
    alone, as before."""
    return bool(post.meta.get(cfg.measure_line_field)) and claims.held_for_file(cfg, post.path.name)


def window_problem(post: Post, cfg: Config, now: dt.datetime) -> tuple[str, bool] | None:
    """Why a post with ``post.due`` is not to be posted at ``now`` (wall time): (reason, stranded), or None."""
    expires = post.meta.get(cfg.expires_key)
    if expires:
        try:
            if dt.date.fromisoformat(expires) < now.date():
                return f"{cfg.expires_key} {expires} has passed", False
        except ValueError:
            pass
    due = post.due
    if due > now:
        return f"scheduled for {due:%Y-%m-%d %H:%M}", False
    if now - due > dt.timedelta(minutes=cfg.grace_minutes):
        return (f"slot {due:%Y-%m-%d %H:%M} is more than {cfg.grace_minutes} "
                "minutes ago, not posting late"), True
    return None


def collect(cfg: Config, now: dt.datetime) -> tuple[list[Post], list[Post]]:
    """Return (ready to post, skipped with a reason)."""
    ready: list[Post] = []
    skipped: list[Post] = []
    states = load_states(cfg)
    for md_path in queue_files(cfg):
        try:
            post = read_post(md_path)
        except OSError as exc:
            # One unreadable file must not stop the rest of the queue.
            skipped.append(Post(md_path, {}, "", [], None, reason=f"read error: {exc}"))
            continue

        # First and strongest check: a receipt that proves this text was placed.
        # This covers a post that went live but whose file could not be moved.
        state = states.get(post_key(post, cfg))
        if state == "placed":
            post.reason = "a receipt shows this was already posted, file is ignored"
            skipped.append(post)
            continue
        if state in UNCERTAIN_STAGES:
            post.reason = ("an earlier attempt may have gone through. Check LinkedIn. If the post "
                           f"is not there: linkedin-publisher publish --post --file {post.path} --retry")
            skipped.append(post)
            continue

        if claims.exists(cfg, post_key(post, cfg)):
            post.reason = ("a claim exists: another run is sending it, or an earlier run ended without "
                           "an outcome. Check LinkedIn. If the post is not there: "
                           f"linkedin-publisher publish --post --file {post.path} --retry")
            skipped.append(post)
            continue

        if held_by_earlier_attempt(cfg, post):
            post.reason = ("an earlier attempt of this post left a claim for another version of its text, for "
                           "instance the number changed by hand. It may have gone through. Check LinkedIn. "
                           f"If the post is not there: linkedin-publisher publish --post --file {post.path} --retry")
            skipped.append(post)
            continue

        status = post.meta.get("status")
        if status != cfg.ready_status:
            post.reason = f"status is {status or 'empty'}, not {cfg.ready_status}"
            skipped.append(post)
            continue

        due = slot_datetime(post.meta, cfg)
        if due is None:
            post.reason = "no usable slot in the frontmatter"
            skipped.append(post)
            continue
        post.due = due

        window = window_problem(post, cfg, now)
        if window:
            post.reason, post.stranded = window
            skipped.append(post)
            continue

        problem = content_problem(post, cfg)
        if problem:
            post.reason = problem
            skipped.append(post)
            continue
        ready.append(post)

    ready.sort(key=lambda p: p.due or now)
    return ready, skipped


def _unique_target(directory: Path, name: str, with_comment: bool = False) -> Path:
    """Never overwrite a file that is already in the published folder. With ``with_comment`` the
    comment file that will sit next to the target must be free as well."""
    stem, suffix = Path(name).stem, Path(name).suffix
    candidate, counter = directory / name, 2
    while candidate.exists() or (with_comment and comment_path_for(candidate).exists()):
        candidate = directory / f"{stem}-{counter}{suffix}"
        counter += 1
    return candidate


def move_to_published(post: Post, cfg: Config, post_url: str, posted_on: dt.date) -> Path:
    managed = {"status", "slot", "slot_time", cfg.expires_key, "posted_date", "linkedin_url"}
    kept = []
    for line in post.fm_lines:
        match = frontmatter.KEY_RE.match(line)
        if match and match.group(1) in managed:
            continue
        kept.append(line)
    kept += [f"status: {cfg.published_status}",
             f"posted_date: {posted_on.isoformat()}",
             f"linkedin_url: {post_url}"]
    new_raw = "---\n" + "\n".join(kept) + "\n---\n\n" + post.body.strip() + "\n"

    cfg.published_dir.mkdir(parents=True, exist_ok=True)
    target = _unique_target(cfg.published_dir, post.path.name, with_comment=bool(post.comment_path))
    target.write_text(new_raw, encoding="utf-8")
    post.path.unlink()
    for media in (post.image, post.video, post.document):
        if media:
            shutil.move(str(media), str(_unique_target(cfg.published_dir, media.name)))
    if post.comment_path:
        shutil.move(str(post.comment_path), str(comment_path_for(target)))   # the comment follows the final name of the post
    return target


# ---------------------------------------------------------------- receipts
#
# Every attempt leaves a line behind, before the file is moved. If the move
# fails afterwards, the proof that the post is live is already on disk, and
# collect() will never offer that text again.

def write_receipt(cfg: Config, stage: str, post: Post | None = None, *,
                  post_urn: str | None = None, post_url: str | None = None,
                  error: str | None = None, key: str | None = None, file_name: str | None = None,
                  ref: str | None = None, fields: dict[str, Any] | None = None) -> None:
    """Append-only NDJSON, one file per day.

    stage: attempt | placed | uncertain | failed | preflight-rejected | move-failed | one of
    NOTE_STAGES (the comment stages included; their ref is the comment id). Without a post, key and file_name say which post it is about (a claim has
    no post file to read). ref says which version of the subject a note is about, so a note
    is written once per version and not once per run. fields are added to the row as they are."""
    now = dt.datetime.now(dt.UTC)
    row: dict[str, Any] = {
        "event": "linkedin_publish",
        "stage": stage,
        "file": post.path.name if post else file_name,
        "content_key": post_key(post, cfg) if post else key,
        "timestamp": now.isoformat(),
        "post_urn": post_urn,
        "post_url": post_url,
        "error": error,
    }
    if ref is not None:
        row["ref"] = ref
    row.update(fields or {})
    cfg.receipts_dir.mkdir(parents=True, exist_ok=True)
    with (cfg.receipts_dir / f"{now:%Y-%m-%d}.ndjson").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


UNCERTAIN_STAGES = {"attempt", "uncertain"}
# Notes tell a person something once. They are not outcomes and must never stand in for one.
COMMENT_STAGES = frozenset({"comment-attempt", "comment-placed", "comment-failed", "comment-uncertain"})
# A scheduled comment is a note about the future, not an outcome: it never counts as placed or attempted.
NOTE_STAGES = frozenset({"stranded", "approval-missing", "approval-mismatch", "claim-unresolved",
                         "measured", "measure-failed", "check-failed", "precheck",
                         "comment-scheduled", "page-problem", "comment-retry",
                         "comment-claim-recovered"}) | COMMENT_STAGES


def _receipt_rows(cfg: Config):
    if not cfg.receipts_dir.is_dir():
        return
    for receipt_file in sorted(cfg.receipts_dir.glob("*.ndjson")):
        for line in receipt_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def load_states(cfg: Config) -> dict[str, str]:
    """Latest outcome per content key, in the order the receipts were written.

    'placed' is final: nothing that comes after it can make a post postable again.
    'attempt' without an outcome after it means the run stopped while sending, which
    counts as uncertain. A note (NOTE_STAGES) changes no outcome."""
    states: dict[str, str] = {}
    for row in _receipt_rows(cfg):
        key, stage = row.get("content_key"), row.get("stage")
        if not key or not stage or stage in NOTE_STAGES:
            continue
        if states.get(key) == "placed":
            continue
        states[key] = stage
    return states


COMMENT_OUTCOMES = COMMENT_STAGES - {"comment-attempt"}


def rows_of(cfg: Config, key: str) -> list[dict[str, Any]]:
    """Every receipt row of one content key, in the order it was written."""
    return [row for row in _receipt_rows(cfg) if isinstance(row, dict) and row.get("content_key") == key]


def written_since(row: dict[str, Any], moment: dt.datetime) -> bool:
    """Whether a receipt row was written at or after ``moment``, which is timezone-aware. A timestamp without a
    zone is UTC: that is what the receipts are written in."""
    try:
        stamp = dt.datetime.fromisoformat(str(row.get("timestamp")))
    except ValueError:
        return False
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.UTC)) >= moment


def load_comment_states(cfg: Config) -> dict[str, str]:
    """Latest comment stage per content key. The comment of a post has its own stages and never
    changes the state of the post itself: load_states ignores them. 'comment-placed' is final."""
    states: dict[str, str] = {}
    for row in _receipt_rows(cfg):
        key, stage = row.get("content_key"), row.get("stage")
        if key and stage in COMMENT_STAGES and states.get(key) != "comment-placed":
            states[key] = stage
    return states


def placed_urn(cfg: Config, key: str) -> str | None:
    """The post URN from the 'placed' receipt of a post, or None when it was never placed."""
    urns = [row.get("post_urn") for row in _receipt_rows(cfg)
            if row.get("stage") == "placed" and row.get("content_key") == key and row.get("post_urn")]
    return urns[-1] if urns else None


def load_placed_keys(cfg: Config) -> set[str]:
    return {key for key, stage in load_states(cfg).items() if stage == "placed"}


def load_uncertain_keys(cfg: Config) -> set[str]:
    return {key for key, stage in load_states(cfg).items() if stage in UNCERTAIN_STAGES}


def load_stranded_keys(cfg: Config) -> set[str]:
    return {row["content_key"] for row in _receipt_rows(cfg)
            if row.get("stage") == "stranded" and row.get("content_key")}


def load_notes(cfg: Config, stage: str) -> set[tuple[str, str]]:
    """(content key, ref) of every note of this stage that was already written."""
    return {(row["content_key"], row.get("ref") or "") for row in _receipt_rows(cfg)
            if row.get("stage") == stage and row.get("content_key")}
