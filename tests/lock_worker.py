"""One process that takes the write lock, run by test_write_lock.py.

usage: lock_worker.py <lock file> <log file> <tag> <hold seconds> <wait seconds>

It appends "<tag> in" to the log once it holds the lock and "<tag> out" before it lets go. A run that
does not get the lock in time appends "<tag> busy" and exits with 7. With hold -1 it holds the lock until
it is killed."""
import sys
import time
from pathlib import Path

from linkedin_publisher import writelock


def note(log: Path, line: str) -> None:
    with log.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def main() -> int:
    lock, log, tag = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
    hold, wait = float(sys.argv[4]), float(sys.argv[5])
    try:
        with writelock.write_lock(lock, wait):
            note(log, f"{tag} in")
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
