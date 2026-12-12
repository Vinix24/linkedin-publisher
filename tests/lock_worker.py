"""One process that takes the write lock, run by test_write_lock.py.

usage: lock_worker.py <lock file> <log file> <tag> <hold seconds> <wait seconds> [<post file> <old> <new> [<go file>]] [--release <file>]

It appends "<tag> in" to the log once it holds the lock and "<tag> out" before it lets go. A run that
does not get the lock in time appends "<tag> busy" and exits with 7. With hold -1 it holds the lock until
it is killed. With a post file it replaces the text <old> by <new> in it, as a reschedule would, before "<tag> in",
or, with a go file as well, once that file exists (then it appends "<tag> changed"), and then holds for the hold
time, or, with --release, until that file exists."""
import sys
import time
from pathlib import Path

from linkedin_publisher import writelock


def note(log: Path, line: str) -> None:
    with log.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def change(post: Path) -> None:
    post.write_bytes(post.read_bytes().replace(sys.argv[7].encode(), sys.argv[8].encode()))


def main() -> int:
    release = None
    if "--release" in sys.argv:
        at = sys.argv.index("--release")
        release = Path(sys.argv[at + 1])
        del sys.argv[at:at + 2]
    lock, log, tag = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
    hold, wait = float(sys.argv[4]), float(sys.argv[5])
    try:
        with writelock.write_lock(lock, wait):
            go = Path(sys.argv[9]) if len(sys.argv) > 9 else None
            if len(sys.argv) > 8 and not go:
                change(Path(sys.argv[6]))
            note(log, f"{tag} in")
            if go:
                while not go.exists() and not (release and release.exists()):     # a release also ends the wait for go
                    time.sleep(0.01)
                if go.exists():
                    change(Path(sys.argv[6]))
                    note(log, f"{tag} changed")
            while release and not release.exists():
                time.sleep(0.01)
            if hold < 0:
                time.sleep(3600)
            time.sleep(hold)
            note(log, f"{tag} out")
    except writelock.LockBusy:
        note(log, f"{tag} busy")
        return 7
    return 0


if __name__ == "__main__":
    sys.exit(main())
