"""One clock and one lock for every writer of a post. Everything counts in the local time of the process, as
``datetime.now()`` does in 0.12.0 (``TZ`` decides). What publish sends is read under the write lock, and so is what
reschedule, approve and measure write. A second process holds the lock and acts in an order the test signals;
nothing here waits for a fixed time and nothing reaches LinkedIn."""
import datetime as dt
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import CLEANUPS, Setup
from test_comment_delay import make as delayed_setup
from test_comment_delay import scheduled_post
from test_measure import NOW as MEASURE_NOW
from test_measure import approve, measure, measured_post, metered  # noqa: F401  (metered is a fixture)
from test_reschedule import apply, key_pair, make
from test_write_lock import WORKER, is_held, lines, wait_for

from linkedin_publisher import approval, cli, measures, writelock
from linkedin_publisher import postqueue as queue
from linkedin_publisher import reschedule

NOW = dt.datetime(2026, 9, 23, 10, 5)        # the post below has its slot at 10:00 on this day
MOVE = ("slot: 2026-09-23", "slot: 2026-09-30")
MOVE_DAY = ("slot: 2026-09-23", "slot: 2026-09-25")


class Handover:
    """A second process with the write lock. ``arm()`` is called when the run under test has chosen what it will
    do and goes for the lock: the holder then changes the post (``move``), and lets go as soon as the run is seen
    polling the lock. ``at_release`` is the post as it was at that moment."""

    def __init__(self, setup: Setup, monkeypatch, move: tuple[str, str] | None = None, path: Path | None = None):
        self.log, self.go, self.release = (setup.tmp_path / n for n in ("holder.log", "go", "release"))
        self.path, self.armed, self.at_release, self.move = path or setup.cfg.queue_dir / "a.md", False, None, move
        extra = [str(self.path), *move, str(self.go)] if move else []
        self.proc = subprocess.Popen([sys.executable, str(WORKER), str(setup.cfg.lock_file), str(self.log), "holder",
                                      "0", "5", *extra, "--release", str(self.release)])
        CLEANUPS.append(lambda: (self.release.touch(), self.proc.wait(15)))     # let go, whatever the test did
        wait_for(lambda: lines(self.log)[:1] == ["holder in"])
        assert is_held(setup.cfg.lock_file)                                    # the starting state, before any wait
        real_sleep = writelock.time.sleep

        def sleep(seconds: float) -> None:
            if self.armed and not self.release.exists():
                self.at_release = self.path.read_bytes()
                self.release.touch()
            real_sleep(seconds)

        monkeypatch.setattr(writelock.time, "sleep", sleep)

    def arm(self) -> None:
        if self.move:
            self.go.touch()
            wait_for(lambda: "holder changed" in lines(self.log))
        self.armed = True

    def finish(self) -> None:
        assert self.armed and self.proc.wait(15) == 0


def when_locking(monkeypatch, action) -> None:
    """``action`` runs when publish has chosen its post and goes for the lock."""
    real = cli.write_lock_or_stop
    monkeypatch.setattr(cli, "write_lock_or_stop", lambda *a: action() or real(*a))


def sent_nothing(setup: Setup) -> bool:
    return setup.receipt_stages() == [] and not list((setup.cfg.receipts_dir / "claims").glob("*"))


# ------------------------------------------------------------------ R3-B1, B2: publish sends what it read under the lock

@pytest.mark.parametrize("by_file", [False, True])
def test_publish_does_not_send_a_post_that_was_moved_while_it_waited_for_the_lock(tmp_path, by_file, linkedin_must_stay_silent, capsys, monkeypatch):
    setup = Setup(tmp_path)
    path = setup.post("a.md", {"slot": "2026-09-23", "slot_time": "10:00"})
    hand = Handover(setup, monkeypatch, MOVE)
    when_locking(monkeypatch, hand.arm)
    assert cli.cmd_publish(setup.cfg, NOW, "post", path if by_file else None) == 1
    hand.finish()
    assert sent_nothing(setup) and "slot: 2026-09-30" in path.read_text()
    assert "changed or disappeared after it was chosen" in capsys.readouterr().out


def test_publish_still_sends_a_post_nobody_touched_after_the_wait(tmp_path, monkeypatch):
    setup = Setup(tmp_path)
    setup.post("a.md", {"slot": "2026-09-23", "slot_time": "10:00"})
    setup.install_fake_linkedin(monkeypatch)
    hand = Handover(setup, monkeypatch)
    when_locking(monkeypatch, hand.arm)
    assert cli.cmd_publish(setup.cfg, NOW, "post", None) == 0
    hand.finish()
    assert len(setup.sends) == 1


def test_publish_reads_the_clock_again_after_the_lock_over_a_jump_of_the_clock(tmp_path, process_zone, capsys, monkeypatch):
    process_zone("America/Nuuk")             # 28-03-2026 the clock jumps from 22:59 to 00:00 the next day
    setup = Setup(tmp_path)
    setup.install_fake_linkedin(monkeypatch)
    setup.post("a.md", {"slot": "2026-03-28", "slot_time": "22:50", "expires": "2026-03-28"})
    clock = {"now": dt.datetime(2026, 3, 28, 22, 59)}
    monkeypatch.setattr(queue, "wall_now", lambda *_: clock["now"])
    hand = Handover(setup, monkeypatch)
    when_locking(monkeypatch, lambda: clock.update(now=dt.datetime(2026, 3, 29, 0, 1)) or hand.arm())
    assert setup.run("publish", "--post") == 1
    hand.finish()
    assert setup.sends == [] and sent_nothing(setup) and "has passed" in capsys.readouterr().out


# ------------------------------------------------------------------ R3-B3: reschedule reads now after the lock

def test_the_margin_is_judged_with_a_clock_read_after_the_lock(tmp_path, monkeypatch):
    setup = Setup(tmp_path)
    path = make(setup, slot="2099-01-06")
    hand = Handover(setup, monkeypatch)
    before = path.read_bytes()
    hand.arm()
    # 09:35 is outside the margin at 09:00, which is what a clock read before the lock says, and inside it at 09:10
    def clock() -> dt.datetime:
        return dt.datetime(2099, 1, 5, 9, 10 if "holder out" in lines(hand.log) else 0)

    outcome = reschedule.apply(setup.cfg, path, "2099-01-05", "09:35", margin=30, wait=10, now=clock)
    hand.finish()
    assert outcome.status == "geweigerd" and "nu + 30" in outcome.reason and path.read_bytes() == before


# ------------------------------------------------------------------ R3-B4: approve and measure write under the lock

def test_approve_waits_for_the_lock_and_keeps_the_slot_that_was_written_meanwhile(tmp_path, monkeypatch):
    setup = Setup(tmp_path)
    path = make(setup, slot="2026-12-20")
    hand = Handover(setup, monkeypatch, ("slot: 2026-12-20", "slot: 2026-12-22"))
    hand.arm()
    assert setup.run("approve", "--file", str(path), "--by", "Sam") == 0
    hand.finish()
    assert b"slot: 2026-12-22" in hand.at_release and b"approved" not in hand.at_release     # nothing written while held
    post = queue.read_post(path)
    assert post.meta["slot"] == "2026-12-22" and approval.check(post, setup.cfg)[0] == approval.APPROVED


def test_measure_waits_for_the_lock_and_writes_the_number_into_the_moved_post(metered, monkeypatch):
    path = measured_post(metered)
    assert approve(metered) == 0
    hand = Handover(metered, monkeypatch, MOVE_DAY)
    real = measures.read_number

    def number_then_the_lock(*args, **kwargs):          # the command has run: the next step is the lock
        value = real(*args, **kwargs)
        hand.arm()
        return value

    monkeypatch.setattr(measures, "read_number", number_then_the_lock)
    assert measure(metered, MEASURE_NOW, days_ahead=3) == 0 and metered.meter.calls() == 1
    hand.finish()
    post = queue.read_post(path)
    assert b"slot: 2026-09-25" in hand.at_release and b"49 items" not in hand.at_release      # not written while held
    assert post.meta["slot"] == "2026-09-25" and "There are 49 items left." in post.body
    assert approval.check(post, metered.cfg)[0] == approval.APPROVED and metered.receipt_stages() == ["measured"]


@pytest.mark.parametrize("command", ["approve", "measure"])
def test_a_lock_that_stays_held_gives_exit_6_and_leaves_the_file_as_it_was(metered, capsys, command):
    path = measured_post(metered)
    assert approve(metered) == 0
    release = metered.tmp_path / "never"
    proc = subprocess.Popen([sys.executable, str(WORKER), str(metered.cfg.lock_file), str(metered.tmp_path / "h.log"),
                             "h", "0", "5", "--release", str(release)])
    try:
        wait_for(lambda: is_held(metered.cfg.lock_file))
        before = path.read_bytes()
        code = (metered.run("approve", "--file", str(path), "--by", "Sam", "--lock-wait", "0.3") if command == "approve"
                else cli.cmd_measure(metered.cfg, MEASURE_NOW, 3, lock_wait=0.3))
        assert code == 6
    finally:
        release.touch()
        proc.wait(15)
    assert path.read_bytes() == before and metered.receipt_stages() == []


# ------------------------------------------------------------------ R3-B5: the wait is a finite number from 0 to 3600

BAD_WAITS = ["abc", "nan", "inf", "-inf", "-1", "-1e3", "1e309", "3601", ""]


def machine(argv: list[str], capsys) -> tuple[int, list[str]]:
    try:
        code = cli.main(argv)
    except SystemExit as stop:
        code = stop.code
    return code, capsys.readouterr().out.splitlines()


@pytest.mark.parametrize("joined", [False, True])
@pytest.mark.parametrize("value", BAD_WAITS)
def test_reschedule_refuses_a_bad_lock_wait_with_one_json_line(tmp_path, capsys, value, joined):
    setup = Setup(tmp_path)
    path = make(setup, slot="2099-01-01")
    before = path.read_bytes()
    wait = [f"--lock-wait={value}"] if joined else ["--lock-wait", value]
    code, out = machine(["--config", str(setup.config_path), "reschedule", str(path), "--slot", "2099-01-05", "--time", "10:00", *wait], capsys)
    assert code == 2 and [json.loads(line)["status"] for line in out] == ["geweigerd"]
    assert path.read_bytes() == before and not is_held(setup.cfg.lock_file)


@pytest.mark.parametrize("argv", [
    ["reschedule"], ["reschedule", "a.md"], ["reschedule", "a.md", "--slot", "2099-01-05"],
    ["reschedule", "a.md", "--slot", "2099-01-05", "--time"], ["reschedule", "a.md", "--slot", "2099-01-05", "--time", "10:00", "--margin"],
    ["reschedule", "a.md", "--slot", "2099-01-05", "--time", "10:00", "--margin", "-5"],
    ["reschedule", "a.md", "--slot", "2099-01-05", "--time", "10:00", "--bogus"], ["queue", "--json", "--bogus"]])
def test_every_argument_error_of_a_machine_command_is_one_json_line_and_exit_2(tmp_path, capsys, argv):
    code, out = machine(["--config", str(Setup(tmp_path).config_path), *argv], capsys)
    assert code == 2 and len(out) == 1 and json.loads(out[0])["status"] in ("geweigerd", "error")


def test_the_commands_for_a_person_keep_the_usage_message(tmp_path, capsys):
    setup = Setup(tmp_path)
    with pytest.raises(SystemExit) as stop:
        setup.run("approve")
    captured = capsys.readouterr()
    assert stop.value.code == 2 and captured.out == "" and "usage:" in captured.err


@pytest.mark.parametrize("command", [["publish"], ["measure"], ["approve", "--file", "a.md", "--by", "Sam"], ["comment", "--on", "x", "--text", "y"]])
@pytest.mark.parametrize("value", BAD_WAITS[:-1])
def test_the_human_commands_refuse_a_bad_lock_wait(tmp_path, capsys, command, value):
    with pytest.raises(SystemExit) as stop:
        Setup(tmp_path).run(*command, f"--lock-wait={value}")
    assert stop.value.code == 2 and "write lock" in capsys.readouterr().err


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1.0])
def test_the_budget_itself_refuses_a_wait_that_never_ends(value):
    with pytest.raises(ValueError):
        writelock.Budget(value)
    assert writelock.Budget(0).left() <= 0 and writelock.wait_of("3600") == 3600.0


# ------------------------------------------------------------------ R3-B2, B3: the local time of the process, nothing else

ZONES = ["UTC0", "Europe/Amsterdam", "America/Nuuk", "Asia/Kolkata"]


def views(setup: Setup, capsys, offset: int) -> tuple[bool, bool, str]:
    """For a slot ``offset`` minutes from ``datetime.now()`` (as 0.12.0): is it due for ``publish``, past in
    ``queue --json``, and what does ``reschedule`` (margin 5) say."""
    slot = (dt.datetime.now() + dt.timedelta(minutes=offset)).replace(second=0, microsecond=0)
    path = setup.post("a.md", {"slot": f"{slot:%Y-%m-%d}", "slot_time": f"{slot:%H:%M}"})
    due = setup.run("publish") == 0 and "DRY RUN a.md" in capsys.readouterr().out
    setup.run("queue", "--json")
    shown = dt.datetime.fromisoformat(json.loads(capsys.readouterr().out)["posts"][0]["slot"])
    code = setup.run("reschedule", str(path), "--slot", "2099-01-05", "--time", "10:00", "--margin", "5")
    reason = json.loads(capsys.readouterr().out)["reason"]
    path.unlink()
    return due, shown <= dt.datetime.now(dt.UTC), reason if code == 2 else "applied"


def comment_due_at(setup: Setup, published: Path, minutes: int) -> int:
    """``comment_due`` set to ``minutes`` from now in UTC, then a scheduled publish: the comments placed so far."""
    due = (dt.datetime.now(dt.UTC) + dt.timedelta(minutes=minutes)).isoformat(timespec="seconds")
    published.write_text(re.sub(r"comment_due: \S+", f"comment_due: {due}", published.read_text()))
    assert setup.run("publish", "--post") == 0
    return len(setup.sent)


@pytest.mark.parametrize("zone", ZONES)
def test_publish_queue_reschedule_and_the_comment_sweep_agree_on_the_time_of_the_process(tmp_path, monkeypatch, capsys, process_zone, zone):
    process_zone(zone)
    setup = delayed_setup(tmp_path, monkeypatch)
    past = views(setup, capsys, -12)
    assert past[:2] == (True, True) and "huidige slot" in past[2]
    assert views(setup, capsys, 12) == (False, False, "applied")
    published = scheduled_post(setup)
    capsys.readouterr()
    assert comment_due_at(setup, published, 12) == 0 and comment_due_at(setup, published, -12) == 1


# ------------------------------------------------------------------ A1: the second 02:40 is 01:40 UTC

def test_a_naive_now_in_the_second_hour_keeps_its_fold(tmp_path, amsterdam):
    setup = Setup(tmp_path)
    path = make(setup, slot="2026-12-20")
    second = dt.datetime(2026, 10, 25, 2, 40, fold=1)       # 01:40 UTC; 03:00 is 02:00 UTC, twenty minutes later
    assert queue.wall_instant(second) == dt.datetime(2026, 10, 25, 1, 40, tzinfo=dt.UTC)
    before = path.read_bytes()
    outcome = reschedule.apply(setup.cfg, path, "2026-10-25", "03:00", now=second, wait=0.3)
    assert outcome.status == "geweigerd" and "nu + 30" in outcome.reason and path.read_bytes() == before
