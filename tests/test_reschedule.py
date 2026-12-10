"""``reschedule``: moves the slot of one queued post, writes only the lines ``slot`` and ``slot_time``, takes
the write lock first and refuses whatever could make the package place the post twice or at once.
Nothing here reaches LinkedIn."""
import datetime as dt
import itertools
import json
import re
import time
from pathlib import Path

import pytest
from conftest import Setup
from test_write_lock import is_held, lines, wait_for, worker

from linkedin_publisher import approval, claims, postqueue as queue, reschedule, writelock

NOW = dt.datetime(2026, 12, 10, 9, 0)
NEW_DAY, NEW_TIME = "2026-12-22", "14:30"
OLD = "2026-12-20"


def apply(setup: Setup, path: Path, **kwargs):
    kwargs.setdefault("now", NOW)
    kwargs.setdefault("wait", 0.3)
    return reschedule.apply(setup.cfg, path, NEW_DAY, NEW_TIME, **kwargs)


def make(setup: Setup, name="a.md", slot=OLD, slot_time="10:00", body="Hello world.", **meta) -> Path:
    return setup.post(name, {"slot": slot, "slot_time": slot_time, **meta}, body)


def key_pair(setup: Setup, path: Path) -> tuple[str, str]:
    post = queue.read_post(path)
    return queue.post_key(post, setup.cfg), approval.approval_key(post, setup.cfg)


def without_slot_lines(raw: bytes) -> bytes:
    return b"".join(line for line in raw.splitlines(keepends=True)
                    if not re.match(rb"(slot|slot_time)[ \t]*:", line))


# ------------------------------------------------------------------ a byte outside the two lines never changes

EOLS = ["\n", "\r\n"]
SLOT_LINES = ["slot: 2026-12-20", 'slot: "2026-12-20"', "slot: 2026-12-20  # Vincent 4-12: moved"]
TIME_LINES = [None, "slot_time: 10:00", 'slot_time: "10:00" # morning']
BODIES = ["", "Text.\n", "Text.\n\n---\nNotes\n", "no newline at the end", "Tekst met   en \x0b en é\n"]
CASES = list(itertools.product(EOLS, SLOT_LINES, TIME_LINES, BODIES))


def build(eol: str, slot_line: str, time_line: str | None, body: str) -> bytes:
    front = ["---", "status: queued", 'title: "a # b"  # kept', "# a loose comment", slot_line]
    if time_line:
        front.append(time_line)
    front += ["tags: x # also kept", "---"]
    return (eol.join(front) + eol + eol + body.replace("\n", eol)).encode("utf-8")


@pytest.mark.parametrize("eol, slot_line, time_line, body", CASES)
def test_no_byte_outside_slot_and_slot_time_changes(tmp_path, eol, slot_line, time_line, body):
    setup = Setup(tmp_path)
    path = setup.cfg.queue_dir / "a.md"
    original = build(eol, slot_line, time_line, body)
    path.write_bytes(original)
    keys = key_pair(setup, path) if body.strip() else None
    outcome = apply(setup, path)
    after = path.read_bytes()
    assert outcome.status == "toegepast" and after != original
    assert without_slot_lines(after) == without_slot_lines(original)        # every other byte, line endings too
    post = queue.read_post(path)
    assert post.meta["slot"] == NEW_DAY and post.meta["slot_time"] == NEW_TIME
    assert queue.slot_datetime(post.meta, setup.cfg) == dt.datetime(2026, 12, 22, 14, 30)
    assert eol.encode() in after and (eol == "\r\n" or b"\r" not in after)
    if keys:
        assert key_pair(setup, path) == keys
    assert not list(tmp_path.rglob(".*.reschedule-*"))                      # no temp file is left


def test_the_approval_survives_a_reschedule(tmp_path):
    setup = Setup(tmp_path)
    path = make(setup)
    approval.approve(setup.cfg, path, "Vincent")
    assert apply(setup, path).status == "toegepast"
    assert approval.check(queue.read_post(path), setup.cfg)[0] == approval.APPROVED


# ------------------------------------------------------------------ refusals write nothing

def test_a_claim_on_the_post_key_refuses(tmp_path):
    setup = Setup(tmp_path)
    path = make(setup)
    assert claims.take(setup.cfg, queue.post_key(queue.read_post(path), setup.cfg), "a.md")
    before = path.read_bytes()
    outcome = apply(setup, path)
    assert outcome.status == "geweigerd" and "claim" in outcome.reason and outcome.exit_code == 2
    assert path.read_bytes() == before


def test_a_placed_receipt_refuses(tmp_path):
    setup = Setup(tmp_path)
    path = make(setup)
    queue.write_receipt(setup.cfg, "placed", queue.read_post(path), post_urn="urn:li:share:1")
    before = path.read_bytes()
    outcome = apply(setup, path)
    assert outcome.status == "geweigerd" and "placed" in outcome.reason
    assert path.read_bytes() == before


@pytest.mark.parametrize("new_day, new_time", [
    ("2026-12-10", "09:29"),    # before now + 30
    ("2026-12-10", "09:30"),    # exactly now + 30: not after it
    ("2026-12-09", "15:00"),    # the past
])
def test_a_new_slot_before_now_plus_the_margin_refuses(tmp_path, new_day, new_time):
    setup = Setup(tmp_path)
    path = make(setup)
    before = path.read_bytes()
    outcome = reschedule.apply(setup.cfg, path, new_day, new_time, now=NOW, wait=0.3)
    assert outcome.status == "geweigerd" and "30" in outcome.reason
    assert path.read_bytes() == before


def test_a_new_slot_just_after_the_margin_is_fine(tmp_path):
    setup = Setup(tmp_path)
    path = make(setup)
    assert reschedule.apply(setup.cfg, path, "2026-12-10", "09:31", now=NOW, wait=0.3).status == "toegepast"


@pytest.mark.parametrize("day, clock", [
    ("2026-12-10", "09:20"),    # inside the margin: the package would post it in a moment
    ("2026-12-10", "09:30"),    # on the edge of the margin
    ("2026-12-10", "08:00"),    # past, inside the grace of 90 minutes: the package posts it now
])
def test_a_current_slot_inside_the_margin_refuses(tmp_path, day, clock):
    setup = Setup(tmp_path)
    path = make(setup, slot=day, slot_time=clock)
    before = path.read_bytes()
    outcome = apply(setup, path)
    assert outcome.status == "geweigerd" and "huidige slot" in outcome.reason
    assert path.read_bytes() == before


def test_a_stranded_post_can_be_moved(tmp_path):
    setup = Setup(tmp_path)
    path = make(setup, slot="2026-12-01", slot_time="10:00")        # long past the grace: it would never be posted
    assert apply(setup, path).status == "toegepast"


def test_the_margin_is_a_parameter(tmp_path):
    setup = Setup(tmp_path)
    path = make(setup, slot="2026-12-10", slot_time="09:20")                   # 20 minutes from NOW
    before = path.read_bytes()
    assert apply(setup, path, margin=30).status == "geweigerd" and path.read_bytes() == before
    assert apply(setup, path, margin=10).status == "toegepast"
    other = make(setup, "b.md", body="Other.")                                 # a new slot 20 minutes from NOW
    assert reschedule.apply(setup.cfg, other, "2026-12-10", "09:20", now=NOW, margin=30, wait=0.3).status == "geweigerd"
    assert reschedule.apply(setup.cfg, other, "2026-12-10", "09:20", now=NOW, margin=10, wait=0.3).status == "toegepast"


def test_a_missing_file_a_foreign_file_and_a_bad_slot_are_refused(tmp_path):
    setup = Setup(tmp_path)
    assert apply(setup, setup.cfg.queue_dir / "nope.md").status == "geweigerd"
    elsewhere = tmp_path / "elsewhere.md"
    elsewhere.write_text("---\nslot: 2026-12-20\n---\n\nText.\n")
    assert apply(setup, elsewhere).status == "geweigerd"
    path = make(setup)
    before = path.read_bytes()
    for day, clock in [("2026-13-40", "10:00"), ("2026-12-22", "25:00"), ("2026-12-22", "9")]:
        assert reschedule.apply(setup.cfg, path, day, clock, now=NOW, wait=0.3).status == "geweigerd"
    assert path.read_bytes() == before
    bare = setup.cfg.queue_dir / "bare.md"
    bare.write_text("No frontmatter here.\n")
    assert apply(setup, bare).status == "geweigerd" and bare.read_text() == "No frontmatter here.\n"


# ------------------------------------------------------------------ the write lock

@pytest.fixture
def holder(tmp_path):
    log = tmp_path / "holder.log"
    proc = worker(tmp_path / ".publisher.lock", log, "holder", -1, 5)
    wait_for(lambda: lines(log) == ["holder in"])
    yield proc
    proc.kill()
    proc.wait()


def test_while_publish_holds_the_lock_nothing_is_written_and_it_says_busy(tmp_path, holder):
    setup = Setup(tmp_path)
    path = make(setup)
    before = path.read_bytes()
    started = time.monotonic()
    outcome = apply(setup, path, wait=0.4)
    assert time.monotonic() - started >= 0.4
    assert outcome.status == "bezet" and outcome.exit_code == 6
    assert path.read_bytes() == before and is_held(setup.cfg.lock_file)


def test_the_lock_comes_before_every_check(tmp_path, holder):
    setup = Setup(tmp_path)
    path = make(setup)
    queue.write_receipt(setup.cfg, "placed", queue.read_post(path))          # a refusal is waiting behind the lock
    assert apply(setup, path).status == "bezet"
    assert apply(setup, setup.cfg.queue_dir / "nope.md").status == "bezet"


def test_the_lock_is_given_back(tmp_path):
    setup = Setup(tmp_path)
    path = make(setup)
    apply(setup, path)
    assert not is_held(setup.cfg.lock_file)
    refused = make(setup, "b.md", body="Other.", slot="2026-12-10", slot_time="09:10")
    apply(setup, refused)
    assert not is_held(setup.cfg.lock_file)


def test_the_default_wait_is_the_one_of_publish(tmp_path, monkeypatch):
    setup = Setup(tmp_path)
    path = make(setup)
    waited = []
    real = writelock.write_lock
    monkeypatch.setattr(reschedule.writelock, "write_lock",
                        lambda lock, wait=None, budget=None: waited.append(wait) or real(lock, wait, budget))
    reschedule.apply(setup.cfg, path, NEW_DAY, NEW_TIME, now=NOW)
    assert waited == [None]                                                   # None: writelock.WAIT_SECONDS, 300


# ------------------------------------------------------------------ compare and swap

def test_a_different_expected_slot_is_a_conflict_and_writes_nothing(tmp_path):
    setup = Setup(tmp_path)
    path = make(setup)
    before = path.read_bytes()
    outcome = apply(setup, path, expect_slot="2026-12-19", expect_time="10:00")
    assert outcome.status == "conflict" and outcome.exit_code == 3 and path.read_bytes() == before
    assert apply(setup, path, expect_slot=OLD, expect_time="11:00").status == "conflict"
    assert path.read_bytes() == before


def test_the_expected_slot_can_be_given_without_the_time_and_the_other_way_round(tmp_path):
    setup = Setup(tmp_path)
    path = make(setup)
    assert apply(setup, path, expect_slot="2026-12-19").status == "conflict"
    assert apply(setup, path, expect_time="11:00").status == "conflict"
    assert apply(setup, path, expect_time="10:00").status == "toegepast"


def test_the_expected_time_counts_the_weekday_default_when_the_file_has_no_slot_time(tmp_path):
    setup = Setup(tmp_path)
    path = setup.post("a.md", {"slot": "2026-12-20"})                          # a Sunday: 11:00 by configuration
    assert apply(setup, path, expect_slot=OLD, expect_time="11:00").status == "toegepast"


def test_a_repeat_after_a_crash_writes_nothing_and_says_applied(tmp_path):
    setup = Setup(tmp_path)
    path = make(setup)
    assert apply(setup, path, expect_slot=OLD, expect_time="10:00").status == "toegepast"
    done = path.read_bytes()
    mtime = path.stat().st_mtime_ns
    again = apply(setup, path, expect_slot=OLD, expect_time="10:00")
    assert again.status == "toegepast" and again.exit_code == 0 and "al" in again.reason
    assert path.read_bytes() == done and path.stat().st_mtime_ns == mtime


# ------------------------------------------------------------------ the command

def run_cli(setup: Setup, capsys, *args: str) -> tuple[int, list[dict]]:
    code = setup.run("reschedule", *args)
    out = capsys.readouterr().out.splitlines()
    return code, [json.loads(line) for line in out]


def future(days: int) -> str:
    return (dt.date.today() + dt.timedelta(days=days)).isoformat()


def test_the_command_prints_one_json_line_and_exits_by_outcome(tmp_path, capsys, linkedin_must_stay_silent):
    setup = Setup(tmp_path)
    path = make(setup, slot=future(5))
    code, lines_ = run_cli(setup, capsys, str(path), "--slot", future(8), "--time", "14:30",
                           "--expect-slot", future(5), "--expect-time", "10:00")
    assert code == 0 and len(lines_) == 1
    assert lines_[0]["status"] == "toegepast" and lines_[0]["file"] == "a.md"
    assert lines_[0]["slot"] == future(8) and lines_[0]["time"] == "14:30"
    code, lines_ = run_cli(setup, capsys, str(path), "--slot", future(9), "--time", "14:30", "--expect-slot", future(5))
    assert code == 3 and [line["status"] for line in lines_] == ["conflict"]
    code, lines_ = run_cli(setup, capsys, str(path), "--slot", "2020-01-01", "--time", "14:30")
    assert code == 2 and lines_[0]["status"] == "geweigerd" and lines_[0]["reason"]
    code, lines_ = run_cli(setup, capsys, "nope.md", "--slot", future(8), "--time", "14:30")
    assert code == 2 and lines_[0]["status"] == "geweigerd"


def test_the_command_says_busy_with_exit_6(tmp_path, capsys, holder):
    setup = Setup(tmp_path)
    path = make(setup, slot=future(5))
    before = path.read_bytes()
    code, lines_ = run_cli(setup, capsys, str(path), "--slot", future(8), "--time", "14:30", "--lock-wait", "0.3")
    assert code == 6 and [line["status"] for line in lines_] == ["bezet"]
    assert path.read_bytes() == before


def test_the_command_takes_the_margin_as_a_parameter(tmp_path, capsys):
    setup = Setup(tmp_path)
    path = make(setup, slot=future(5))
    soon = (dt.datetime.now() + dt.timedelta(minutes=10)).replace(second=0, microsecond=0)
    args = (str(path), "--slot", f"{soon:%Y-%m-%d}", "--time", f"{soon:%H:%M}")
    assert run_cli(setup, capsys, *args)[0] == 2
    assert run_cli(setup, capsys, *args, "--margin", "1")[0] == 0


def test_a_usage_mistake_still_gets_a_json_line(tmp_path, capsys):
    setup = Setup(tmp_path)
    path = make(setup, slot=future(5))
    code, lines_ = run_cli(setup, capsys, str(path), "--slot", "tomorrow", "--time", "14:30")
    assert code == 2 and lines_[0]["status"] == "geweigerd"


def test_the_write_never_leaves_this_machine(tmp_path, capsys, linkedin_must_stay_silent):
    setup = Setup(tmp_path)
    path = make(setup, slot=future(5))
    code, _ = run_cli(setup, capsys, str(path), "--slot", future(8), "--time", "14:30")
    assert code == 0 and setup.notifications() == [] and setup.receipt_stages() == []
