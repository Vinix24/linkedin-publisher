"""One clock and one lock for every writer of a post: publish, queue --json and reschedule count in the same zone;
what publish sends is read under the write lock, and so is what reschedule and approve write. A second process holds
the lock and changes the slot, the way a reschedule does. Nothing here reaches LinkedIn."""
import datetime as dt
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import Setup, in_amsterdam
from test_reschedule import apply, key_pair, make, run_cli
from test_write_lock import WORKER, is_held, lines, wait_for

from linkedin_publisher import approval, cli, writelock
from linkedin_publisher import postqueue as queue
from linkedin_publisher import reschedule

NOW = dt.datetime(2026, 9, 23, 10, 5)        # the post below has its slot at 10:00 on this day
LOG_BUSY = "Another run holds the write lock"


def holder(setup: Setup, hold: float, move: tuple[str, str] | None = None, go: Path | None = None) -> subprocess.Popen:
    """A real second process with the lock. With ``move`` it changes that text in the post (a new slot), at once or,
    with ``go``, when that file appears."""
    log, wait = setup.tmp_path / "holder.log", 5
    log.unlink(missing_ok=True)
    extra = [str(setup.cfg.queue_dir / "a.md"), *move, *([str(go)] if go else [])] if move else []
    proc = subprocess.Popen([sys.executable, str(WORKER), str(setup.cfg.lock_file), str(log), "holder", str(hold), str(wait), *extra])
    wait_for(lambda: lines(log)[:1] == ["holder in"])
    return proc


def sent_nothing(setup: Setup) -> bool:
    return setup.receipt_stages() == [] and not list((setup.cfg.receipts_dir / "claims").glob("*"))


# ------------------------------------------------------------------ B2: publish sends what it read under the lock

@pytest.mark.parametrize("by_file", [False, True])
def test_publish_does_not_send_a_post_that_was_moved_while_it_waited_for_the_lock(tmp_path, by_file, linkedin_must_stay_silent, capsys, monkeypatch):
    setup = Setup(tmp_path)
    path = setup.post("a.md", {"slot": "2026-09-23", "slot_time": "10:00"})
    chosen = tmp_path / "chosen"            # publish has read the post and goes for the lock: only now it is moved
    real = cli.write_lock_or_stop
    monkeypatch.setattr(cli, "write_lock_or_stop", lambda *a: chosen.touch() or real(*a))
    proc = holder(setup, 1.0, ("slot: 2026-09-23", "slot: 2026-09-30"), go=chosen)
    started = time.monotonic()
    code = cli.cmd_publish(setup.cfg, NOW, "post", path if by_file else None)
    assert time.monotonic() - started >= 0.5 and proc.wait() == 0           # it did wait for the lock
    assert code == 1 and sent_nothing(setup)
    assert "slot: 2026-09-30" in path.read_text() and path.exists()
    assert "changed or disappeared after it was chosen" in capsys.readouterr().out


def test_publish_still_sends_a_post_nobody_touched_after_the_wait(tmp_path, monkeypatch):
    setup = Setup(tmp_path)
    setup.post("a.md", {"slot": "2026-09-23", "slot_time": "10:00"})
    setup.install_fake_linkedin(monkeypatch)
    proc = holder(setup, 0.5)
    assert cli.cmd_publish(setup.cfg, NOW, "post", None) == 0 and proc.wait() == 0
    assert len(setup.sends) == 1


def test_a_queued_post_is_judged_again_with_a_clock_read_after_the_lock(tmp_path, linkedin_must_stay_silent):
    setup = Setup(tmp_path)
    path = setup.post("a.md", {"slot": "2026-09-23", "slot_time": "23:50", "expires": "2026-09-23"})
    before_midnight = dt.datetime(2026, 9, 23, 23, 59, 59, 400000)           # the post expires with this day
    proc = holder(setup, 1.0)
    assert cli.cmd_publish(setup.cfg, before_midnight, "post", None) == 1 and proc.wait() == 0
    assert sent_nothing(setup) and path.exists()


# ------------------------------------------------------------------ B3: reschedule reads now after the lock

def test_the_margin_is_judged_with_a_clock_read_after_the_lock(tmp_path):
    setup = Setup(tmp_path)
    path = make(setup)
    start, t0 = dt.datetime(2026, 12, 10, 9, 0, tzinfo=dt.UTC), time.monotonic()

    def fast_clock() -> dt.datetime:                    # one real second is ten minutes
        return start + dt.timedelta(minutes=10 * (time.monotonic() - t0))

    proc = holder(setup, 1.5)
    before = path.read_bytes()
    outcome = reschedule.apply(setup.cfg, path, "2026-12-10", "09:35", now=fast_clock, margin=30, wait=10)
    assert proc.wait() == 0
    assert outcome.status == "geweigerd" and "nu + 30" in outcome.reason     # 09:35 was outside the margin only before the wait
    assert path.read_bytes() == before


# ------------------------------------------------------------------ B4: approve reads, checks and writes under the lock

def test_approve_waits_for_the_lock_and_keeps_the_slot_that_was_written_meanwhile(tmp_path):
    setup = Setup(tmp_path)
    path = make(setup, slot="2026-12-20")
    proc = holder(setup, 1.5, ("slot: 2026-12-20", "slot: 2026-12-22"))
    held = path.read_bytes()
    result: list[int] = []
    thread = threading.Thread(target=lambda: result.append(setup.run("approve", "--file", str(path), "--by", "Sam")))
    thread.start()
    while True:
        now_bytes = path.read_bytes()
        if "holder out" in lines(setup.tmp_path / "holder.log"):
            break
        assert now_bytes == held                         # while the lock is held approve changes no byte
        time.sleep(0.01)
    thread.join(15)
    assert proc.wait() == 0 and result == [0]
    post = queue.read_post(path)
    assert post.meta["slot"] == "2026-12-22" and approval.check(post, setup.cfg)[0] == approval.APPROVED


def test_approve_says_busy_with_exit_6_and_writes_nothing(tmp_path, capsys):
    setup = Setup(tmp_path)
    path = make(setup)
    proc = holder(setup, -1)
    before = path.read_bytes()
    try:
        assert setup.run("approve", "--file", str(path), "--by", "Sam", "--lock-wait", "0.3") == 6
    finally:
        proc.kill()
        proc.wait()
    assert path.read_bytes() == before and "Nothing was written" in capsys.readouterr().err


# ------------------------------------------------------------------ B5: the wait is a finite number from 0 to 3600

BAD_WAITS = ["abc", "nan", "inf", "-inf", "-1", "1e309", "3601", ""]


@pytest.mark.parametrize("value", BAD_WAITS)
def test_reschedule_refuses_a_bad_lock_wait_with_a_json_line(tmp_path, capsys, value):
    setup = Setup(tmp_path)
    path = make(setup, slot="2099-01-01")
    before = path.read_bytes()
    code, out = run_cli(setup, capsys, str(path), "--slot", "2099-01-05", "--time", "10:00", f"--lock-wait={value}")
    assert code == 2 and [line["status"] for line in out] == ["geweigerd"] and "wait" in out[0]["reason"]
    assert path.read_bytes() == before and not is_held(setup.cfg.lock_file)


@pytest.mark.parametrize("command", [["publish"], ["approve", "--file", "a.md", "--by", "Sam"], ["comment", "--on", "x", "--text", "y"]])
@pytest.mark.parametrize("value", BAD_WAITS[:-1])
def test_the_human_commands_refuse_a_bad_lock_wait(tmp_path, capsys, command, value):
    setup = Setup(tmp_path)
    with pytest.raises(SystemExit) as stop:
        setup.run(*command, f"--lock-wait={value}")
    assert stop.value.code == 2 and "write lock" in capsys.readouterr().err


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1.0])
def test_the_budget_itself_refuses_a_wait_that_never_ends(value):
    with pytest.raises(ValueError):
        writelock.Budget(value)
    assert writelock.Budget(0).left() <= 0 and writelock.wait_of("3600") == 3600.0


# ------------------------------------------------------------------ B1: one zone for publish, queue and reschedule

def set_process_zone(name: str) -> None:
    os.environ["TZ"] = name
    time.tzset()


@pytest.fixture
def process_zone():
    old = os.environ.get("TZ")
    yield set_process_zone
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


def wall(zone: str, minutes: int) -> dt.datetime:
    from zoneinfo import ZoneInfo
    return (dt.datetime.now(ZoneInfo(zone)) + dt.timedelta(minutes=minutes)).replace(tzinfo=None, second=0, microsecond=0)


def three_views(setup: Setup, capsys, zone: str, offset: int) -> tuple[bool, bool, str]:
    """For a post with its slot ``offset`` minutes from now in ``zone``: does the real ``publish`` find it due, is the
    slot of ``queue --json`` already past, and what does ``reschedule`` (margin 5) say about the current slot."""
    slot = wall(zone, offset)
    path = setup.post("a.md", {"slot": f"{slot:%Y-%m-%d}", "slot_time": f"{slot:%H:%M}"})
    due = setup.run("publish") == 0 and "DRY RUN a.md" in capsys.readouterr().out
    setup.run("queue", "--json")
    shown = dt.datetime.fromisoformat(json.loads(capsys.readouterr().out)["posts"][0]["slot"])
    code = setup.run("reschedule", str(path), "--slot", "2099-01-05", "--time", "10:00", "--margin", "5")
    reason = json.loads(capsys.readouterr().out)["reason"]
    path.unlink()
    return due, shown <= dt.datetime.now(dt.UTC), reason if code == 2 else "applied"


def test_publish_queue_and_reschedule_use_the_zone_of_the_configuration(tmp_path, capsys, process_zone):
    setup = in_amsterdam(Setup(tmp_path), "Asia/Kolkata")
    process_zone("America/Los_Angeles")                     # the computer is somewhere else
    early_due, early_past, early_reason = three_views(setup, capsys, "Asia/Kolkata", -12)
    later_due, later_past, later_reason = three_views(setup, capsys, "Asia/Kolkata", 12)
    assert (early_due, early_past) == (True, True) and "huidige slot" in early_reason
    assert (later_due, later_past) == (False, False) and later_reason == "applied"


def test_without_a_configured_zone_the_environment_zone_wins_over_etc_localtime(tmp_path, capsys, process_zone, monkeypatch):
    setup = Setup(tmp_path)                                 # a cloud runner: TZ set, /etc/localtime says another zone
    process_zone("Europe/Amsterdam")
    monkeypatch.setattr(queue, "local_timezone", lambda: "Asia/Tokyo")
    assert queue.slot_zone(setup.cfg).key == "Europe/Amsterdam"
    assert three_views(setup, capsys, "Europe/Amsterdam", -12)[:2] == (True, True)
    assert three_views(setup, capsys, "Europe/Amsterdam", 12)[:2] == (False, False)


def test_an_unusable_zone_in_the_environment_falls_back_to_etc_localtime(tmp_path, process_zone, monkeypatch):
    monkeypatch.setattr(queue, "local_timezone", lambda: "Asia/Tokyo")
    for value in ("", "Not/AZone", "UTC0", "../etc"):
        process_zone(value)
        assert queue.slot_zone(Setup(tmp_path).cfg).key == "Asia/Tokyo"


# ------------------------------------------------------------------ A1: the second 02:40 is 01:40 UTC

def test_a_naive_now_in_the_second_hour_keeps_its_fold(tmp_path):
    setup = in_amsterdam(Setup(tmp_path))
    path = make(setup, slot="2026-12-20")
    second = dt.datetime(2026, 10, 25, 2, 40, fold=1)       # 01:40 UTC; 03:00 is 02:00 UTC, twenty minutes later
    assert queue.wall_instant(second, queue.slot_zone(setup.cfg)) == dt.datetime(2026, 10, 25, 1, 40, tzinfo=dt.UTC)
    before = path.read_bytes()
    outcome = reschedule.apply(setup.cfg, path, "2026-10-25", "03:00", now=second, wait=0.3)
    assert outcome.status == "geweigerd" and "nu + 30" in outcome.reason and path.read_bytes() == before
