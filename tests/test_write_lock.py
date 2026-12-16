"""One writer at a time: the lock is real (separate processes), it falls with a killed holder, and every path
that writes to LinkedIn takes it before it claims, refreshes a token or sends. Nothing here reaches LinkedIn."""
import datetime as dt
import fcntl
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import CLEANUPS
from test_comment_command import DIGEST, POST_LINK, TEXT, lp, run  # noqa: F401  (lp is a fixture)
from test_comment_delay import make, scheduled_post, tick
from test_first_comment import with_comment

from linkedin_publisher import api, claims, cli, firstcomment, linkcomment, writelock

WORKER = Path(__file__).with_name("lock_worker.py")


def worker(lock: Path, log: Path, tag: str, hold: float, wait: float) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, str(WORKER), str(lock), str(log), tag, str(hold), str(wait)])


def lines(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def wait_for(condition, seconds=15.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.01)
    pytest.fail("timed out waiting for the other process")


def is_held(lock: Path) -> bool:
    """True when somebody else holds the lock right now. Uses its own descriptor, so it also sees this process."""
    fd = os.open(lock, os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


@pytest.fixture
def lock(tmp_path) -> Path:
    return tmp_path / ".publisher.lock"     # where the test setups put cfg.lock_file


@pytest.fixture
def quick(monkeypatch):
    """A busy lock gives up after a third of a second instead of five minutes."""
    monkeypatch.setattr(writelock, "WAIT_SECONDS", 0.3)


@pytest.fixture
def holder(lock, tmp_path):
    """A real second process that holds the lock until the test ends."""
    log = tmp_path / "holder.log"
    proc = worker(lock, log, "holder", -1, 5)
    wait_for(lambda: lines(log) == ["holder in"])
    yield proc
    proc.kill()
    proc.wait()


# ------------------------------------------------------------------ the lock itself

def test_the_default_wait_is_five_minutes():
    assert writelock.WAIT_SECONDS == 300


def test_two_processes_are_never_inside_together(lock, tmp_path):
    log = tmp_path / "order.log"
    first = worker(lock, log, "a", 1.0, 30)
    wait_for(lambda: lines(log) == ["a in"])
    second = worker(lock, log, "b", 0.2, 30)
    assert first.wait(30) == 0 and second.wait(30) == 0
    assert lines(log) == ["a in", "a out", "b in", "b out"]


def test_a_wait_that_runs_out_gives_up_and_the_holder_is_left_alone(lock, tmp_path):
    held, release = tmp_path / "held.log", tmp_path / "release"
    first = subprocess.Popen([sys.executable, str(WORKER), str(lock), str(held), "a", "0", "30", "--release", str(release)])
    CLEANUPS.append(lambda: (release.touch(), first.wait(15)))
    wait_for(lambda: lines(held) == ["a in"])
    log = tmp_path / "second.log"
    started = time.monotonic()
    second = worker(lock, log, "b", 0, 0.5)
    assert second.wait(30) == 7
    assert time.monotonic() - started >= 0.5
    assert lines(log) == ["b busy"]
    assert lock.read_text().strip() == str(first.pid)      # the loser did not wipe the holder's pid
    release.touch()                                         # the holder lets go on this signal, not after a time
    assert first.wait(30) == 0


def test_a_holder_that_still_waits_for_go_ends_on_the_release_signal_and_changes_nothing(lock, tmp_path):
    post, held, release = tmp_path / "post.md", tmp_path / "held.log", tmp_path / "release"
    post.write_bytes(b"slot: old\n")
    holder = subprocess.Popen([sys.executable, str(WORKER), str(lock), str(held), "a", "0", "5",
                               str(post), "old", "new", str(tmp_path / "go"), "--release", str(release)])
    CLEANUPS.append(lambda: (release.touch(), holder.wait(15)))
    wait_for(lambda: lines(held) == ["a in"])               # it holds the lock and waits for go
    release.touch()                                         # the test ended before it armed the holder
    assert holder.wait(15) == 0 and post.read_bytes() == b"slot: old\n" and lines(held) == ["a in", "a out"]
    assert not is_held(lock)


def test_a_holder_that_is_killed_frees_the_lock_at_once(lock, tmp_path):
    log = tmp_path / "killed.log"
    child = worker(lock, log, "child", -1, 5)
    wait_for(lambda: lines(log) == ["child in"])
    assert is_held(lock)
    os.kill(child.pid, signal.SIGKILL)
    child.wait(10)
    started = time.monotonic()
    with writelock.write_lock(lock, 5):
        pass
    assert time.monotonic() - started < 1.0       # no wait, no age check, no stale file to remove


def test_the_pid_is_written_while_held_and_the_file_is_never_removed(lock):
    with writelock.write_lock(lock, 1):
        assert lock.read_text().strip() == str(os.getpid())
    assert lock.exists() and lock.read_text() == ""
    with writelock.write_lock(lock, 1):
        pass
    assert lock.exists()


def test_the_lock_is_released_when_the_block_raises(lock):
    with pytest.raises(RuntimeError):
        with writelock.write_lock(lock, 1):
            raise RuntimeError("boom")
    assert not is_held(lock)


def test_an_old_touched_lock_file_does_not_block(lock):
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.touch()
    os.utime(lock, (time.time(), time.time()))       # what the old mechanism left behind: fresh, and nobody holds it
    with writelock.write_lock(lock, 0.5):
        pass


# ------------------------------------------------------------------ comment

def test_comment_with_a_busy_lock_is_busy_exit_6_and_sends_nothing(lp, capsys, monkeypatch, holder):
    monkeypatch.setattr(writelock, "WAIT_SECONDS", 1)

    def forbidden(*_a, **_k):
        raise AssertionError("LinkedIn or the token must not be touched")

    for name in ("ensure_access_token", "place_comment", "place_reply", "read_comments"):
        monkeypatch.setattr(api, name, forbidden)
    monkeypatch.setattr(api, "read_tokens", forbidden)
    code, out = run(lp, capsys, "--on", POST_LINK, "--text", TEXT, "--text-digest", DIGEST)
    assert code == 6 and linkcomment.EXIT_CODES["busy"] == 6
    assert out["status"] == "busy" and out["error"] == "lock bezet na 1 s, niets verstuurd"
    assert lp.calls == [] and lp.receipt_stages() == []
    assert claims.keys(lp.cfg) == []


def test_a_comment_is_placed_while_the_lock_is_held_and_it_is_free_afterwards(lp, capsys, monkeypatch):
    seen = []
    monkeypatch.setattr(api, "place_comment", lambda _c, _cr, _t, urn, text, url=None, kind="comment":
                        seen.append(is_held(lp.cfg.lock_file)) or "901")
    code, out = run(lp, capsys, "--on", POST_LINK, "--text", TEXT, "--text-digest", DIGEST)
    assert code == 0 and out["status"] == "placed"
    assert seen == [True]
    assert not is_held(lp.cfg.lock_file) and lp.cfg.lock_file.exists()


def test_a_refused_comment_does_not_wait_for_the_lock(lp, capsys, monkeypatch, holder):
    monkeypatch.setattr(writelock, "WAIT_SECONDS", 30)
    started = time.monotonic()
    code, out = run(lp, capsys, "--on", POST_LINK, "--text", TEXT, "--text-digest", "0" * 64)
    assert code == 2 and out["status"] == "refused"
    assert time.monotonic() - started < 5


def test_dry_run_and_verify_write_nothing_and_do_not_need_the_lock(lp, capsys, monkeypatch, holder):
    monkeypatch.setattr(writelock, "WAIT_SECONDS", 30)
    started = time.monotonic()
    code, out = run(lp, capsys, "--on", POST_LINK, "--text", TEXT, "--text-digest", DIGEST, "--dry-run")
    assert code == 0 and out["status"] == "dry-run"
    monkeypatch.setattr(api, "read_comments", lambda *_a: [])
    monkeypatch.setattr(api, "read_tokens", lambda _cfg, app="main": {"access_token": "c", "author_urn": "urn:li:person:me",
                                                                      "access_expires_at": "2999-01-01T00:00:00"})
    monkeypatch.setattr(api, "ensure_access_token", lambda _cfg, _creds, tokens, *_a: tokens)
    code, out = run(lp, capsys, "--on", POST_LINK, "--text", TEXT, "--text-digest", DIGEST, "--verify")
    assert code == 4 and out["status"] == "not-found"
    assert time.monotonic() - started < 5


def test_retry_unclear_takes_the_lock_too(lp, capsys, monkeypatch, holder):
    monkeypatch.setattr(writelock, "WAIT_SECONDS", 0.3)
    code, out = run(lp, capsys, "--on", POST_LINK, "--text", TEXT, "--text-digest", DIGEST, "--retry-unclear")
    assert code == 6 and out["status"] == "busy" and lp.calls == []


def test_busy_is_in_the_help_and_the_readme():
    subparsers = next(a for a in cli.build_parser()._actions if a.dest == "command")
    assert "6 busy" in " ".join(subparsers.choices["comment"].format_help().split())
    readme = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
    assert "| 6 | busy" in readme


# ------------------------------------------------------------------ publish

def test_publish_with_a_busy_lock_stops_with_exit_1_before_the_claim(setup, monkeypatch, quick, holder, capsys):
    setup.install_fake_linkedin(monkeypatch)
    path = setup.post()
    refreshed = []
    monkeypatch.setattr(api, "ensure_access_token", lambda *_a: refreshed.append(1))
    assert setup.run("publish", "--post", "--file", str(path)) == 1
    assert setup.sends == [] and refreshed == []
    assert setup.receipt_stages() == []
    assert claims.keys(setup.cfg) == []
    assert path.exists()
    assert "lock" in setup.cfg.log_file.read_text().lower()


def test_a_scheduled_post_run_with_a_busy_lock_stops_too(setup, monkeypatch, quick, holder):
    setup.install_fake_linkedin(monkeypatch)
    setup.post(meta={"slot_time": "10:00"})
    assert cli.cmd_publish(setup.cfg, dt.datetime(2026, 9, 23, 10, 5), "post", None) == 1
    assert setup.sends == [] and setup.receipt_stages() == []


def test_publish_sends_while_it_holds_the_lock_and_leaves_the_file_behind(setup, monkeypatch):
    setup.install_fake_linkedin(monkeypatch)
    seen = []
    real = api.publish
    monkeypatch.setattr(api, "publish", lambda *a, **k: seen.append(is_held(setup.cfg.lock_file)) or real(*a, **k))
    path = setup.post()
    assert setup.run("publish", "--post", "--file", str(path)) == 0
    assert seen == [True]
    assert setup.cfg.lock_file.exists() and not is_held(setup.cfg.lock_file)


def test_a_run_that_fails_to_send_releases_the_lock(setup, monkeypatch):
    setup.install_fake_linkedin(monkeypatch, fail_with=api.PublisherError("no"))
    path = setup.post()
    assert setup.run("publish", "--post", "--file", str(path)) == 1
    assert not is_held(setup.cfg.lock_file)


def test_a_dry_run_and_notify_do_not_need_the_lock(setup, monkeypatch, holder):
    monkeypatch.setattr(writelock, "WAIT_SECONDS", 30)
    setup.install_fake_linkedin(monkeypatch)
    setup.post(meta={"slot_time": "10:00"})
    started = time.monotonic()
    assert cli.cmd_publish(setup.cfg, dt.datetime(2026, 9, 23, 10, 5), "dry", None) == 0
    assert cli.cmd_publish(setup.cfg, dt.datetime(2026, 9, 23, 10, 5), "notify", None) == 0
    assert time.monotonic() - started < 5 and setup.sends == []


def test_comment_retry_takes_the_lock_before_it_does_anything(setup, monkeypatch, quick, holder):
    path = setup.post()
    monkeypatch.setattr(firstcomment, "retry", lambda *_a: pytest.fail("the retry must wait for the lock"))
    assert setup.run("publish", "--comment-retry", "--file", str(path)) == 1


def test_comment_retry_runs_while_it_holds_the_lock(setup, monkeypatch):
    path = setup.post()
    seen = []
    monkeypatch.setattr(firstcomment, "retry", lambda *_a: seen.append(is_held(setup.cfg.lock_file)) or firstcomment.PLACED)
    assert setup.run("publish", "--comment-retry", "--file", str(path)) == 0
    assert seen == [True] and not is_held(setup.cfg.lock_file)


def test_the_first_comment_after_a_post_goes_out_under_the_same_hold(tmp_path, monkeypatch):
    setup = make(tmp_path, monkeypatch)
    seen = []
    monkeypatch.setattr(api, "place_comment", lambda _c, _cr, _t, urn, text, url=None, kind="comment":
                        seen.append(is_held(setup.cfg.lock_file)) or "777")
    path = with_comment(setup)
    assert setup.run("publish", "--post", "--file", str(path)) == 0
    assert seen == [True]


def test_a_due_scheduled_comment_waits_for_the_lock_and_is_left_for_the_next_run(tmp_path, monkeypatch):
    setup = make(tmp_path, monkeypatch)
    published = scheduled_post(setup)
    monkeypatch.setattr(writelock, "WAIT_SECONDS", 0.3)
    lock_log = tmp_path / "sweep.log"
    proc = worker(setup.cfg.lock_file, lock_log, "holder", -1, 5)
    try:
        wait_for(lambda: lines(lock_log) == ["holder in"])
        tick(setup, 31)
        assert setup.sent == []
        assert firstcomment.scheduled(setup.cfg)                  # still waiting, untouched
        assert [s for s in setup.receipt_stages() if s.startswith("comment-")] == ["comment-scheduled"]
    finally:
        proc.kill()
        proc.wait()
    assert published.exists()
    tick(setup, 31)
    assert len(setup.sent) == 1 and not firstcomment.scheduled(setup.cfg)


def test_a_lost_claim_still_leaves_the_lock_free(setup, monkeypatch):
    setup.install_fake_linkedin(monkeypatch)
    path = setup.post()
    monkeypatch.setattr(claims, "take", lambda *_a: False)
    assert setup.run("publish", "--post", "--file", str(path)) == 1
    assert not is_held(setup.cfg.lock_file)


# ------------------------------------------------------------------ one wait for the whole scheduled run

def busy_lines(setup) -> list[str]:
    return [line for line in setup.cfg.log_file.read_text().splitlines() if "write lock" in line]


def due_now_post(setup, name="b.md", body="A second post."):
    now = dt.datetime.now()
    return setup.post(name, meta={"slot": now.date().isoformat(), "slot_time": now.strftime("%H:%M")}, body=body)


@pytest.fixture
def scheduled(tmp_path, monkeypatch):
    """A post that is live with a first comment due in 30 minutes, a real process that holds the lock for
    good, and a wait of half a second. `sent` and `sends` count what would have reached LinkedIn."""
    setup = make(tmp_path, monkeypatch)
    scheduled_post(setup)
    monkeypatch.setattr(writelock, "WAIT_SECONDS", 0.5)
    log = tmp_path / "holder.log"
    proc = worker(setup.cfg.lock_file, log, "holder", -1, 5)
    wait_for(lambda: lines(log) == ["holder in"])
    setup.proc, setup.sent_before, setup.sends_before = proc, len(setup.sent), len(setup.sends)
    yield setup
    proc.kill()
    proc.wait()


def test_a_scheduled_comment_and_a_held_lock_stop_the_run_with_exit_1(scheduled):
    started = time.monotonic()
    assert tick(scheduled, 31) == 1
    assert time.monotonic() - started < 1.5
    assert len(busy_lines(scheduled)) == 1
    assert len(scheduled.sent) == scheduled.sent_before and len(scheduled.sends) == scheduled.sends_before
    assert firstcomment.scheduled(scheduled.cfg)                  # the comment stays scheduled


def test_a_due_comment_and_a_due_post_wait_once_not_twice(scheduled):
    due_now_post(scheduled)
    started = time.monotonic()
    assert tick(scheduled, 31) == 1
    waited = time.monotonic() - started
    assert 0.5 <= waited < 0.9                                    # one budget of 0.5 s, not two
    assert len(busy_lines(scheduled)) == 1
    assert len(scheduled.sent) == scheduled.sent_before and len(scheduled.sends) == scheduled.sends_before
    assert firstcomment.scheduled(scheduled.cfg) and (scheduled.cfg.queue_dir / "b.md").exists()


def test_a_lock_that_frees_after_the_sweep_gave_up_does_not_let_the_run_post(scheduled):
    due_now_post(scheduled)

    def free_the_lock_when_the_sweep_has_given_up():
        wait_for(lambda: scheduled.cfg.log_file.exists() and busy_lines(scheduled))
        scheduled.proc.kill()

    thread = threading.Thread(target=free_the_lock_when_the_sweep_has_given_up)
    thread.start()
    try:
        assert tick(scheduled, 31) == 1
    finally:
        thread.join(10)
    scheduled.proc.wait(10)
    assert len(scheduled.sends) == scheduled.sends_before and len(scheduled.sent) == scheduled.sent_before
    assert (scheduled.cfg.queue_dir / "b.md").exists()
    assert firstcomment.scheduled(scheduled.cfg)


def test_one_budget_is_shared_by_every_acquisition_of_a_run(lock, monkeypatch):
    monkeypatch.setattr(writelock, "WAIT_SECONDS", 0.4)
    budget = writelock.Budget()
    holder = subprocess.Popen([sys.executable, str(WORKER), str(lock), str(lock.with_name("h.log")), "h", "-1", "5"])
    try:
        wait_for(lambda: lock.with_name("h.log").exists())
        started = time.monotonic()
        for _ in range(3):
            with pytest.raises(writelock.LockBusy):
                with writelock.write_lock(lock, budget=budget):
                    pass
        assert 0.4 <= time.monotonic() - started < 0.8
    finally:
        holder.kill()
        holder.wait()
    with writelock.write_lock(lock, budget=budget):          # a free lock is taken whatever is left of the budget
        pass
