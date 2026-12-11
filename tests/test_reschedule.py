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
from conftest import Setup, in_amsterdam
from test_write_lock import is_held, lines, wait_for, worker

from linkedin_publisher import approval, claims, cli, postqueue as queue, reschedule, writelock
from linkedin_publisher.config import ConfigError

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
SLOT_LINES = ["slot: 2026-12-20", 'slot: "2026-12-20"', "slot: 2026-12-20  # Sam 4-12: moved"]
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
    approval.approve(setup.cfg, path, "Sam")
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


@pytest.mark.parametrize("day, clock, grace", [
    ("2026-12-10", "09:20", 90),        # inside the margin: the package would post it in a moment
    ("2026-12-10", "09:30", 90),        # on the edge of the margin
    ("2026-12-10", "08:00", 90),        # past, inside the grace: the package posts it now
    ("2026-12-01", "10:00", 90),        # stranded, past the grace: a publish that just selected it must not meet a moved file
    ("2026-12-01", "10:00", 100000),    # the same, whatever the grace
])
def test_a_current_slot_not_after_now_plus_the_margin_refuses(tmp_path, day, clock, grace):
    setup = Setup(tmp_path)
    path = make(setup, slot=day, slot_time=clock)
    setup.cfg.grace_minutes = grace
    before = path.read_bytes()
    outcome = apply(setup, path)
    assert outcome.status == "geweigerd" and "huidige slot" in outcome.reason and path.read_bytes() == before


def test_the_margin_is_a_parameter(tmp_path):
    setup = Setup(tmp_path)
    path = make(setup, slot="2026-12-10", slot_time="09:20")                   # 20 minutes from NOW
    before = path.read_bytes()
    assert apply(setup, path, margin=30).status == "geweigerd" and path.read_bytes() == before
    assert apply(setup, path, margin=10).status == "toegepast"
    other = make(setup, "b.md", body="Other.")                                 # a new slot 20 minutes from NOW
    assert reschedule.apply(setup.cfg, other, "2026-12-10", "09:20", now=NOW, margin=30, wait=0.3).status == "geweigerd"
    assert reschedule.apply(setup.cfg, other, "2026-12-10", "09:31", now=NOW, wait=0.3).status == "toegepast"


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
    apply(setup, make(setup))
    assert not is_held(setup.cfg.lock_file)
    apply(setup, make(setup, "b.md", body="Other.", slot="2026-12-10", slot_time="09:10"))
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


def test_the_expected_slot_or_time_alone_and_the_weekday_default(tmp_path):
    setup = Setup(tmp_path)
    path = make(setup)
    assert apply(setup, path, expect_slot="2026-12-19").status == "conflict"
    assert apply(setup, path, expect_time="11:00").status == "conflict"
    assert apply(setup, path, expect_time="10:00").status == "toegepast"
    sunday = setup.post("b.md", {"slot": "2026-12-20"}, "Other.")                # 11:00 by configuration
    assert apply(setup, sunday, expect_slot=OLD, expect_time="11:00").status == "toegepast"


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
    code, lines_ = run_cli(setup, capsys, "nope.md", "--slot", "tomorrow", "--time", "14:30")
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
    for value in ("-30", "abc", "1441", "9" * 30):
        code, lines_ = run_cli(setup, capsys, *args, f"--margin={value}")
        assert code == 2 and [line["status"] for line in lines_] == ["geweigerd"]


def test_the_write_never_leaves_this_machine(tmp_path, capsys, linkedin_must_stay_silent):
    setup = Setup(tmp_path)
    path = make(setup, slot=future(5))
    code, _ = run_cli(setup, capsys, str(path), "--slot", future(8), "--time", "14:30")
    assert code == 0 and setup.notifications() == [] and setup.receipt_stages() == []


# ------------------------------------------------------------------ time zones: every time is a UTC moment

def utc(*parts: int) -> dt.datetime:
    return dt.datetime(*parts, tzinfo=dt.UTC)


def test_the_margin_counts_real_minutes_over_the_spring_jump(tmp_path):
    setup = in_amsterdam(Setup(tmp_path))
    path = make(setup, slot="2026-04-05", slot_time="10:00")
    before = path.read_bytes()
    # 01:50 CET is 00:50 UTC. 03:00 CEST is 01:00 UTC: ten minutes ahead, the wall clock says seventy.
    outcome = reschedule.apply(setup.cfg, path, "2026-03-29", "03:00", now=utc(2026, 3, 29, 0, 50), wait=0.3)
    assert outcome.status == "geweigerd" and "30" in outcome.reason and path.read_bytes() == before
    assert reschedule.apply(setup.cfg, path, "2026-03-29", "03:00", now=utc(2026, 3, 29, 0, 30), wait=0.3).status == "geweigerd"
    assert reschedule.apply(setup.cfg, path, "2026-03-29", "03:00", now=utc(2026, 3, 28, 23, 0), wait=0.3).status == "toegepast"
    now_slot = make(setup, "b.md", slot="2026-03-29", slot_time="03:00", body="Other.")      # 01:00 UTC, the wall clock says 70
    outcome = reschedule.apply(setup.cfg, now_slot, "2026-04-02", "10:00", now=utc(2026, 3, 29, 0, 50), wait=0.3)
    assert outcome.status == "geweigerd" and "huidige slot" in outcome.reason


@pytest.mark.parametrize("day, clock, word", [("2026-03-29", "02:40", "does not exist"), ("2026-10-25", "02:45", "twice")])
def test_a_new_slot_in_the_dst_gap_or_fold_is_refused(tmp_path, day, clock, word):
    setup = in_amsterdam(Setup(tmp_path))
    path = make(setup, slot="2026-11-05")
    before = path.read_bytes()
    outcome = reschedule.apply(setup.cfg, path, day, clock, now=utc(2026, 3, 1, 9), wait=0.3)
    assert outcome.status == "geweigerd" and word in outcome.reason and path.read_bytes() == before
    assert reschedule.apply(setup.cfg, path, day, "03:00", now=utc(2026, 3, 1, 9), wait=0.3).status == "toegepast"


def test_a_timezone_that_does_not_exist_is_a_config_error(tmp_path):
    setup = Setup(tmp_path)
    with pytest.raises(ConfigError, match="timezone"):
        in_amsterdam(setup, "Mars/Olympus")


def test_a_claim_under_another_text_hash_blocks_without_a_measure_line(tmp_path):
    setup = Setup(tmp_path)
    path = make(setup, body="Text A.")
    assert claims.take(setup.cfg, queue.post_key(queue.read_post(path), setup.cfg), "a.md")
    path.write_text(path.read_text().replace("Text A.", "Text B."), encoding="utf-8")       # a new hash, no measure line
    before = path.read_bytes()
    assert apply(setup, path).status == "geweigerd" and path.read_bytes() == before


@pytest.mark.parametrize("margin", [-30, "-30", "abc", "", "1.5", "1441", 1441, "99999999999999999999", True, None, 2.5])
def test_a_bad_margin_is_refused_and_writes_nothing(tmp_path, margin):
    setup = Setup(tmp_path)
    path = make(setup)
    before = path.read_bytes()
    outcome = apply(setup, path, margin=margin)
    assert outcome.status == "geweigerd" and "margin" in outcome.reason and path.read_bytes() == before
    assert all(apply(setup, path, margin=good).status == "toegepast" for good in (0, "0", 1440))


# ------------------------------------------------------------------ one JSON exit for every failure

SECRET = "TOPSECRET-token-text"


def machine_run(argv: list[str], capsys) -> tuple[int, list[dict], str]:
    code = cli.main(argv)
    captured = capsys.readouterr()
    return code, [json.loads(line) for line in captured.out.splitlines()], captured.out + captured.err


@pytest.mark.parametrize("command", [["reschedule", "a.md", "--slot", "2030-01-01", "--time", "10:00"], ["queue", "--json"]])
def test_a_missing_config_file_or_queue_folder_is_a_json_error(tmp_path, capsys, command):
    code, lines_, _ = machine_run(["--config", str(tmp_path / "nope.toml"), *command], capsys)
    assert code == 1 and len(lines_) == 1 and lines_[0]["status"] == "error"
    setup = Setup(tmp_path)
    setup.cfg.queue_dir.rmdir()
    code, lines_, _ = machine_run(["--config", str(setup.config_path), *command], capsys)
    assert code == 1 and len(lines_) == 1 and lines_[0]["status"] == "error"


@pytest.mark.parametrize("where", ["a.comment.md", ".receipts/bad.ndjson"])
def test_a_file_that_is_not_utf8_is_a_json_error_without_its_content(tmp_path, capsys, where):
    setup = Setup(tmp_path)
    path = make(setup, slot=future(5))
    target = setup.cfg.queue_dir / where if where.endswith("comment.md") else setup.cfg.receipts_dir / "bad.ndjson"
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(b"\xff\xfe " + SECRET.encode())
    code, lines_, everything = machine_run(["--config", str(setup.config_path), "reschedule", str(path),
                                            "--slot", future(8), "--time", "14:30"], capsys)
    assert code == 1 and lines_[0]["status"] == "error" and SECRET not in everything


@pytest.mark.parametrize("lines_", [
    "slot: |\n  2026-12-20\nslot_time: 10:00",
    "slot: >-\n  2026-12-20\n  more\nslot_time: 10:00",
    "slot: 2026-12-20\n  continued on the next line\nslot_time: 10:00",
    'slot: "2026-12-20\nslot_time: 10:00',
    "slot: [2026-12-20]\nslot_time: 10:00",
    "slot: 2026-12-20\nslot_time: |\n  10:00",
])
def test_a_slot_that_is_not_one_plain_line_is_refused_without_writing(tmp_path, lines_):
    setup = Setup(tmp_path)
    path = setup.cfg.queue_dir / "a.md"
    path.write_bytes(f"---\nstatus: queued\n{lines_}\ntags: x\n---\n\nText.\n".encode())
    before = path.read_bytes()
    outcome = apply(setup, path)
    assert outcome.status == "geweigerd" and "single plain line" in outcome.reason and path.read_bytes() == before


def test_an_applied_repeat_tells_whether_the_post_is_still_movable(tmp_path):
    setup = Setup(tmp_path)
    path = make(setup, slot=NEW_DAY, slot_time=NEW_TIME)
    queue.write_receipt(setup.cfg, "placed", queue.read_post(path), post_urn="urn:li:share:1")
    line = apply(setup, path).line()
    assert line["status"] == "toegepast" and line["placed"] is True and line["claim"] is False
    other = make(setup, "b.md", slot=NEW_DAY, slot_time=NEW_TIME, body="Other.")
    assert claims.take(setup.cfg, queue.post_key(queue.read_post(other), setup.cfg), "b.md")
    line = apply(setup, other).line()
    assert line["status"] == "toegepast" and line["claim"] is True and line["placed"] is False
    plain = apply(setup, make(setup, "c.md", body="Third.")).line()
    assert plain["placed"] is False and plain["claim"] is False


def test_the_file_argument_is_a_path_or_a_name_next_to_the_config(tmp_path, capsys, monkeypatch):
    setup = Setup(tmp_path)
    make(setup, slot=future(5))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    code, _ = run_cli(setup, capsys, "queue/a.md", "--slot", future(8), "--time", "14:30")
    assert code == 0
    code, _ = run_cli(setup, capsys, "a.md", "--slot", future(9), "--time", "14:30")
    assert code == 2                                                         # a bare name is not looked up in queue/
    reschedule_help = [a for a in cli.build_parser()._subparsers._group_actions[0].choices["reschedule"]._actions
                       if a.dest == "file"][0].help
    assert "folder of the configuration" in reschedule_help and "queue folder" not in reschedule_help
