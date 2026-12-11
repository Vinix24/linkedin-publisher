"""``queue --json``: the queue as one JSON document, for a program that mirrors the planning. It only reads:
no network, no alert, no receipt, no claim, no lock file. Nothing here reaches LinkedIn."""
import datetime as dt
import fcntl
import json
import os
from pathlib import Path

import pytest
from conftest import Setup, in_amsterdam, snapshot
from test_write_lock import is_held

from linkedin_publisher import approval, claims, postqueue as queue

ENTRY_KEYS = {"file", "post_key", "slot", "status", "language", "approval", "claim", "placed"}
EXTERNAL = ('[approval]\nrequired = true\nexternal_route_field = "route_note"\n'
            'external_route_text = "runs via a cron"\n')


def run_json(setup: Setup, capsys, *extra: str) -> tuple[int, dict]:
    code = setup.run("queue", "--json", *extra)
    return code, json.loads(capsys.readouterr().out)


def by_file(doc: dict) -> dict:
    return {Path(entry["file"]).name: entry for entry in doc["posts"]}


def state_of(folder: Path) -> dict:
    """Bytes and modification time of every file and folder, so a touch counts as a change."""
    return {str(p.relative_to(folder)): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in sorted(folder.rglob("*"))} | {".": (folder.stat().st_mtime_ns, None)}


def test_every_post_has_its_entry_with_the_slot_as_the_package_computes_it(tmp_path, capsys):
    setup = Setup(tmp_path)
    setup.post("a.md", {"slot": "2026-09-23"})                        # weekday default 10:00
    setup.post("b.md", {"slot": "2026-09-27"})                        # a Sunday, configured at 11:00
    setup.post("c.md", {"slot": "2026-09-24", "slot_time": "16:30"})
    setup.post("d.md", {"slot": "not-a-date"})
    setup.post("e.md", {"status": "draft"}, body="Another.")
    code, doc = run_json(setup, capsys)
    assert code == 0 and doc["schema"] == 1
    entries = by_file(doc)
    assert sorted(entries) == ["a.md", "b.md", "c.md", "d.md", "e.md"]
    for name, entry in entries.items():
        assert set(entry) >= ENTRY_KEYS and Path(entry["file"]).is_absolute()
        post = queue.read_post(setup.cfg.queue_dir / name)
        expected = queue.slot_datetime(post.meta, setup.cfg)
        if expected is None:
            assert entry["slot"] is None
        else:
            parsed = dt.datetime.fromisoformat(entry["slot"])
            assert parsed.tzinfo is not None
            assert parsed.replace(tzinfo=None) == expected            # the same wall time, with a zone on it
        assert entry["post_key"] == queue.post_key(post, setup.cfg)
        assert entry["language"] is None                              # the package does not know a language


def test_status_claim_and_placed_come_from_the_receipts_and_claims(tmp_path, capsys):
    setup = Setup(tmp_path)
    placed = setup.post("placed.md", body="One.")
    claimed = setup.post("claimed.md", body="Two.")
    setup.post("plain.md", body="Three.")
    queue.write_receipt(setup.cfg, "placed", queue.read_post(placed), post_urn="urn:li:share:1")
    assert claims.take(setup.cfg, queue.post_key(queue.read_post(claimed), setup.cfg), "claimed.md")
    entries = by_file(run_json(setup, capsys)[1])
    assert (entries["placed.md"]["status"], entries["placed.md"]["placed"]) == ("placed", True)
    assert (entries["claimed.md"]["claim"], entries["claimed.md"]["placed"], entries["claimed.md"]["status"]) == \
        (True, False, None)
    assert (entries["plain.md"]["claim"], entries["plain.md"]["placed"], entries["plain.md"]["status"]) == \
        (False, False, None)


def test_the_approval_state_is_the_one_approval_py_gives(tmp_path, capsys):
    setup = Setup(tmp_path, extra_toml=EXTERNAL)
    setup.post("missing.md", body="One.")
    signed = setup.post("approved.md", body="Two.")
    changed = setup.post("mismatch.md", body="Three.")
    setup.post("external.md", {"route_note": '"runs via a cron in a session"'}, body="Four.")
    approval.approve(setup.cfg, signed, "Sam")
    approval.approve(setup.cfg, changed, "Sam")
    changed.write_text(changed.read_text().replace("Three.", "Three, edited."), encoding="utf-8")
    entries = by_file(run_json(setup, capsys)[1])
    assert {name: entry["approval"] for name, entry in entries.items()} == {
        "missing.md": "missing", "approved.md": "approved", "mismatch.md": "mismatch", "external.md": "external"}
    for name, entry in entries.items():
        post = queue.read_post(setup.cfg.queue_dir / name)
        expected = "external" if approval.is_external(post, setup.cfg) else approval.check(post, setup.cfg)[0]
        assert entry["approval"] == expected


def test_an_unreadable_queue_is_an_error_and_never_a_partial_list(tmp_path, capsys):
    setup = Setup(tmp_path)
    setup.post("a.md")
    setup.cfg.queue_dir.rename(tmp_path / "gone")
    code = setup.run("queue", "--json")
    out = capsys.readouterr().out
    assert code != 0
    doc = json.loads(out)
    assert doc["status"] == "error" and "queue folder not found" in doc["error"] and "posts" not in doc


def test_one_unreadable_post_fails_the_whole_document(tmp_path, capsys):
    setup = Setup(tmp_path)
    setup.post("a.md")
    (setup.cfg.queue_dir / "b.md").write_bytes(b"---\nstatus: queued\n---\n\n\xff\xfe broken\n")
    code = setup.run("queue", "--json")
    doc = json.loads(capsys.readouterr().out)
    assert code != 0 and doc["status"] == "error" and "b.md" in doc["error"] and "posts" not in doc


def test_it_writes_nothing_and_reaches_nobody(tmp_path, capsys, linkedin_must_stay_silent):
    setup = Setup(tmp_path, extra_toml=EXTERNAL)                    # with a notify hook that records every alert
    first = setup.post("a.md", {"slot": "2020-01-01"}, body="Old.")       # long past: would alert in a run
    setup.post("b.md", {"slot": "2026-09-23"}, body="Due.")
    approval.approve(setup.cfg, first, "Sam")
    first.write_text(first.read_text().replace("Old.", "Old, edited."), encoding="utf-8")   # a mismatch: a note
    queue.write_receipt(setup.cfg, "placed", queue.read_post(setup.post("c.md", body="Placed.")))
    before = state_of(tmp_path)
    code, doc = run_json(setup, capsys)
    assert code == 0 and len(doc["posts"]) == 3
    assert state_of(tmp_path) == before                              # bytes and mtimes, folders included
    assert not setup.cfg.lock_file.exists() and not setup.hook_out.exists()
    assert not any(tmp_path.rglob("*.claim")) and not setup.cfg.log_file.exists()


def test_the_lock_is_not_taken(tmp_path, capsys):
    setup = Setup(tmp_path)
    setup.post("a.md")
    fd = os.open(setup.cfg.lock_file, os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)                   # another run holds it: queue --json does not wait
    try:
        assert is_held(setup.cfg.lock_file)
        code, doc = run_json(setup, capsys)
    finally:
        os.close(fd)
    assert code == 0 and len(doc["posts"]) == 1


def test_without_json_the_queue_is_listed_for_a_person(tmp_path, capsys):
    setup = Setup(tmp_path)
    setup.post("a.md", {"slot": "2026-09-24", "slot_time": "16:30"})
    assert setup.run("queue") == 0
    out = capsys.readouterr().out
    assert "a.md" in out and "2026-09-24 16:30" in out and not out.lstrip().startswith("{")


def test_other_commands_keep_their_output(tmp_path, capsys):
    setup = Setup(tmp_path)
    setup.post("a.md", {"slot": "2099-01-01"})
    assert setup.run("due") == 0
    assert "scheduled for 2099-01-01 10:00" in capsys.readouterr().out


def test_an_empty_queue_is_an_empty_list(tmp_path, capsys):
    code, doc = run_json(Setup(tmp_path), capsys)
    assert code == 0 and doc["posts"] == []


def test_the_snapshot_helper_sees_a_change(tmp_path):
    (tmp_path / "x").write_text("1")
    assert snapshot(tmp_path) != {**snapshot(tmp_path), "x": b"2"}


# ------------------------------------------------------------------ the slot is the moment publish acts on

def first_minute_publish_takes(setup: Setup, start: dt.datetime) -> dt.datetime:
    """Walk real minutes. At each one the wall clock of the zone is what ``publish`` is given as now."""
    zone = queue.slot_zone(setup.cfg)
    for step in range(0, 240):
        moment = start + dt.timedelta(minutes=step)
        ready, _ = queue.collect(setup.cfg, moment.astimezone(zone).replace(tzinfo=None))
        if ready:
            return moment
    raise AssertionError("publish never takes the post")


@pytest.mark.parametrize("day, clock, start", [
    ("2026-03-29", "02:40", dt.datetime(2026, 3, 29, 0, 0, tzinfo=dt.UTC)),     # the hour that does not exist
    ("2026-03-29", "03:00", dt.datetime(2026, 3, 29, 0, 0, tzinfo=dt.UTC)),
    ("2026-03-29", "01:59", dt.datetime(2026, 3, 28, 23, 0, tzinfo=dt.UTC)),
    ("2026-10-25", "02:45", dt.datetime(2026, 10, 25, 0, 0, tzinfo=dt.UTC)),    # the hour that happens twice
    ("2026-10-25", "03:15", dt.datetime(2026, 10, 25, 0, 0, tzinfo=dt.UTC)),
])
def test_the_json_slot_is_the_moment_publish_takes_the_post(tmp_path, capsys, day, clock, start):
    setup = in_amsterdam(Setup(tmp_path))
    setup.post("a.md", {"slot": day, "slot_time": clock})
    code, doc = run_json(setup, capsys)
    shown = dt.datetime.fromisoformat(doc["posts"][0]["slot"])
    assert code == 0 and shown.tzinfo is not None
    assert shown.astimezone(dt.UTC) == first_minute_publish_takes(setup, start)


# ------------------------------------------------------------------ one JSON exit for every failure

def test_a_receipt_file_that_is_not_utf8_is_a_json_error_without_its_content(tmp_path, capsys):
    setup = Setup(tmp_path)
    setup.post("a.md")
    setup.cfg.receipts_dir.mkdir(exist_ok=True)
    (setup.cfg.receipts_dir / "bad.ndjson").write_bytes(b"\xff\xfe TOPSECRET-token-text")
    code = setup.run("queue", "--json")
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert code == 1 and doc["status"] == "error" and "posts" not in doc
    assert "TOPSECRET" not in captured.out + captured.err
