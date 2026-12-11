"""Writers under the write lock, init, and the JSON line of an argument error. Nothing reaches LinkedIn."""
import json
import os
import re
from pathlib import Path

import pytest
from conftest import Setup
from test_comment_delay import make as delayed_setup
from test_comment_delay import scheduled_post
from test_measure import NOW as MEASURE_NOW
from test_measure import approve, measure, measured_post, metered  # noqa: F401  (metered is a fixture)
from test_read_under_lock import MOVE_DAY, Handover, machine

from linkedin_publisher import cli, firstcomment, measures, writelock
from linkedin_publisher import postqueue as queue
from linkedin_publisher import reschedule


def test_a_line_in_the_text_that_starts_with_slot_is_not_exempt_from_the_comparison():
    before = b"---\nslot: 2026-09-23\n---\n\nslot: 41 seats available\n"
    assert reschedule.without_slot_lines(before) != reschedule.without_slot_lines(before.replace(b"41", b"42"))


def test_measure_leaves_a_text_that_a_person_changed_meanwhile_alone(metered, monkeypatch):
    path = measured_post(metered, meta={"measure_line": '"slot: {n} seats available"'}, body="Intro.\n\nslot: 41 seats available\n\nOutro.")
    assert approve(metered) == 0
    hand, real = Handover(metered, monkeypatch, ("slot: 41 seats", "slot: 42 seats")), measures.read_number

    monkeypatch.setattr(measures, "read_number", lambda *a, **k: (lambda value: hand.arm() or value)(real(*a, **k)))
    assert measure(metered, MEASURE_NOW, days_ahead=3) == 0 and metered.meter.calls() == 1
    hand.finish()
    assert b"slot: 42 seats" in hand.at_release and path.read_bytes() == hand.at_release     # nothing of 49 written


NBSP, LS = "\u00a0", "\u2028"
BOUNDARY_FILES = {                       # the frontmatter ends, for the reader of the post, where each of these says
    "closing---nbsp": f"---\nstatus: queued\nslot: 2099-01-05\n---{NBSP}\nslot: 41 seats available\n\n---\n\nEnd.\n",
    "opening---nbsp": f"---{NBSP}\nstatus: queued\nslot: 2099-01-05\n---\nslot: 41 seats available\n\n---\n\nEnd.\n",
    "line separator": f"---\nstatus: queued\nslot: 2099-01-05{LS}---\nslot: 41 seats available\n\n---\n\nEnd.\n",
}


@pytest.mark.parametrize("name", BOUNDARY_FILES)
def test_a_text_change_is_seen_wherever_the_reader_ends_the_frontmatter(name):
    before = BOUNDARY_FILES[name].encode()
    assert reschedule.without_slot_lines(before) != reschedule.without_slot_lines(before.replace(b"41", b"42"))
    assert reschedule.without_slot_lines(before) == reschedule.without_slot_lines(before.replace(b"2099-01-05", b"2099-02-06"))


def odd_boundaries(path, closing: str = "", opening: str = "") -> None:
    raw = path.read_text(encoding="utf-8")
    path.write_text(f"---{opening}\n" + raw[4:].replace("\n---\n", f"\n---{closing}\n", 1), encoding="utf-8")


def test_measure_leaves_a_human_change_alone_when_the_closing_line_has_a_no_break_space(metered, monkeypatch):
    path = measured_post(metered, meta={"measure_line": '"slot: {n} seats available"'}, body="slot: 41 seats available\n\n---\n\nOutro.")
    odd_boundaries(path, closing=NBSP)
    assert approve(metered) == 0
    hand, real = Handover(metered, monkeypatch, ("slot: 41 seats", "slot: 42 seats")), measures.read_number

    monkeypatch.setattr(measures, "read_number", lambda *a, **k: (lambda value: hand.arm() or value)(real(*a, **k)))
    assert measure(metered, MEASURE_NOW, days_ahead=3) == 0
    hand.finish()
    assert b"slot: 42 seats" in hand.at_release and path.read_bytes() == hand.at_release


def test_measure_writes_the_number_into_a_moved_slot_when_the_opening_line_has_a_no_break_space(metered, monkeypatch):
    path = measured_post(metered)
    odd_boundaries(path, opening=NBSP)
    assert approve(metered) == 0
    hand, real = Handover(metered, monkeypatch, MOVE_DAY), measures.read_number

    monkeypatch.setattr(measures, "read_number", lambda *a, **k: (lambda value: hand.arm() or value)(real(*a, **k)))
    assert measure(metered, MEASURE_NOW, days_ahead=3) == 0
    hand.finish()
    assert b"slot: 2026-09-25" in hand.at_release and "There are 49 items left." in queue.read_post(path).body


SOMEONE_APPROVED = ("comment_status: scheduled", "comment_status: scheduled\napproved_by: Sam")
FIXED = ("comment_due: soon", "comment_due: 2099-01-01T10:00:00+00:00")           # a person fixed the time


def bad_due_post(tmp_path, monkeypatch) -> tuple[Setup, Path]:
    setup = delayed_setup(tmp_path, monkeypatch)
    published = scheduled_post(setup)
    published.write_text(re.sub(r"comment_due: \S+", "comment_due: soon", published.read_text()))
    return setup, published


def sweep(setup: Setup, monkeypatch, hand: Handover) -> int:
    # the sweep has read the folder and goes for the lock: the other process changes the file at that moment
    real = firstcomment.scheduled
    monkeypatch.setattr(firstcomment, "scheduled", lambda cfg: (lambda found: hand.arm() or found)(real(cfg)))
    return firstcomment.sweep(setup.cfg, queue.wall_now(), lambda *_: None, lambda *_: None, writelock.Budget(20))


@pytest.mark.parametrize("move, outcome", [(SOMEONE_APPROVED, "failed"), (FIXED, "scheduled")])
def test_the_sweep_writes_a_bad_comment_due_only_under_the_lock_and_judges_it_again(tmp_path, monkeypatch, move, outcome):
    setup, published = bad_due_post(tmp_path, monkeypatch)
    hand = Handover(setup, monkeypatch, move, path=published)
    assert sweep(setup, monkeypatch, hand) == 0
    hand.finish()
    assert hand.at_release is not None and b"comment_status: failed" not in hand.at_release     # waited for the lock first
    after = queue.read_post(published).meta
    assert after["comment_status"] == outcome and (after.get("approved_by") == "Sam") == (outcome == "failed")


APPROVED_EXAMPLE = b"---\nstatus: queued\nslot: 2026-01-05\napproved_by: Sam\n---\n\nApproved text.\n"


def example(folder: Path) -> Path:
    return folder / "queue" / "2026-01-05-example.md"


def test_init_does_not_overwrite_an_example_post_that_appears_while_it_runs(tmp_path, monkeypatch, capsys):
    # another init got there first and a person approved the file: it appears when this run first looks or writes
    target = example(tmp_path)
    appeared = []

    def rival() -> None:
        if not appeared:
            appeared.append(True)
            target.write_bytes(APPROVED_EXAMPLE)

    real_exists, real_open = Path.exists, os.open

    def exists(self, *args, **kwargs):
        found = real_exists(self, *args, **kwargs)
        if self == target and not found:
            rival()
        return found

    def opening(path, flags, *args, **kwargs):
        if Path(path) == target and flags & os.O_CREAT:
            rival()
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", exists)
    monkeypatch.setattr(os, "open", opening)
    assert cli.main(["init", str(tmp_path)]) == 0
    assert appeared and target.read_bytes() == APPROVED_EXAMPLE
    assert "created queue/2026-01-05-example.md" not in capsys.readouterr().out


def one_json_line(argv: list[str], capsys, tmp_path) -> tuple[int, dict]:
    code, out = machine(["--config", str(Setup(tmp_path).config_path), *argv], capsys)
    assert len(out) == 1
    return code, json.loads(out[0])


@pytest.mark.parametrize("argv", [
    ["queue", "--json=true"], ["queue", "--json=1", "--bogus"], ["queue", "--js", "--bogus"],
    ["queue", "--jso", "--bogus"], ["queue", "--j", "--bogus"], ["queue", "--json", "--bogus"],
    ["queue", "--bogus", "--json"], ["queue", "--json", "extra"], ["--bogus", "queue", "--json"]])
def test_every_queue_json_argument_error_is_the_queue_schema_and_exit_2(tmp_path, capsys, argv):
    code, doc = one_json_line(argv, capsys, tmp_path)
    assert code == 2 and doc["status"] == "error" and doc["error"]


@pytest.mark.parametrize("argv", [["reschedule", "--bogus"], ["reschedule", "a.md", "--slot=2099-01-05", "--tim", "10:00", "--margi", "x", "--nope"]])
def test_a_reschedule_argument_error_is_the_reschedule_schema_and_exit_2(tmp_path, capsys, argv):
    code, doc = one_json_line(argv, capsys, tmp_path)
    assert code == 2 and doc["status"] == "geweigerd" and doc["reason"]


def test_a_value_that_is_named_like_a_command_is_not_the_command(tmp_path, capsys):
    code, out = machine(["--config", "reschedule", "queue", "--json", "--bogus"], capsys)
    assert code == 2 and len(out) == 1 and json.loads(out[0])["status"] == "error"
    code, out = machine(["--config", "reschedule", "publish", "--bogus"], capsys)
    assert code == 2 and out == []                                           # the plain argparse error


@pytest.mark.parametrize("argv", [["queue", "--bogus"], ["queue", "--bogus", "extra"], ["publish", "--json"], ["precheck", "--bogus"],
                                  ["--config", "queue", "approve"], ["nonsense"], ["--bogus", "queue"]])
def test_every_other_argument_error_stays_the_plain_argparse_error(tmp_path, capsys, argv):
    with pytest.raises(SystemExit) as stop:
        cli.main(argv)
    captured = capsys.readouterr()
    assert stop.value.code == 2 and captured.out == "" and "error:" in captured.err


def test_an_error_is_the_same_whatever_a_config_value_is_called(tmp_path, capsys):
    for value in ("queue", str(Setup(tmp_path).config_path)):
        with pytest.raises(SystemExit) as stop:
            cli.main(["--config", value, "--json", "queue", "--bogus"])
        captured = capsys.readouterr()
        assert stop.value.code == 2 and captured.out == "" and "error:" in captured.err


@pytest.mark.parametrize("argv", [["--version=bad", "reschedule", "a.md", "--slot", "2099-01-05", "--time", "10:00"],
                                  ["--version=bad", "queue", "--json"]])
def test_an_error_before_argparse_has_chosen_a_command_is_the_plain_error(tmp_path, capsys, argv):
    with pytest.raises(SystemExit) as stop:
        cli.main(argv)
    captured = capsys.readouterr()
    assert stop.value.code == 2 and captured.out == "" and "error:" in captured.err
