"""Files that `linkedin-publisher init` writes into a new folder."""
from pathlib import PurePath

from .config import (ENV_FILE, HEARTBEAT_FILE, LOCK_FILE, LOG_FILE, QUOTA_FILE, RECEIPTS_DIR, SCHEDULE_LOG,
                     TOKEN_WARNED_FILE, TOKENS_FILES)
from .dma import DEFAULT_OUT as DMA_OUT

CONFIG = """\
# linkedin-publisher configuration. Paths are relative to this file.

[paths]
queue = "queue"            # posts waiting for their slot
published = "published"    # posts move here after posting, with their URL
env_file = ".env"          # LINKEDIN_CLIENT_ID and LINKEDIN_CLIENT_SECRET

[frontmatter]
ready_status = "queued"          # only posts with this status can go out
published_status = "published"   # set on the file after posting
expires_key = "expires"          # optional date after which a post is stale
notes_headings = ["Notes"]       # a heading with this name starts private notes
# Where `approve` records who approved a post, when, and which version:
# approved_by_field = "approved_by"
# approved_at_field = "approved_at"
# approved_key_field = "approved_key"
# Where a post names the number it measures, the sentence it sits in, and its checks:
# measure_field = "measure"
# measure_line_field = "measure_line"
# checks_field = "checks"

[slots]
# Default posting time when a post has a `slot` date but no `slot_time`.
default = "10:00"
# sat = "11:00"
# sun = "11:00"
grace_minutes = 90   # a post that missed its slot by more than this is not posted late

[api]
version = "202606"   # LinkedIn API version (YYYYMM). Override with LINKEDIN_API_VERSION.

# [approval]
# required = true    # a scheduled `publish --post` only posts a post that `approve` signed off
#                    # without it (the default) a scheduled run posts everything due. A job nobody watches
#                    # can run `publish --post --require-approval`: it sends nothing and notifies you
#                    # when this is not true
# external_route_field = "note"            # posts whose field holds this text, and that carry no approval,
# external_route_text = "runs via a cron"  # run on another route: not checked, not posted by this tool

# [notify]
# command = ["/path/to/script"]   # for a job nobody watches; gets the title and message as last arguments

# [claims]
# unresolved_minutes = 15   # a claim with no outcome after this long is reported once

# [checks]
# timeout_seconds = 15      # how long an address named in a post's `checks` may take

# [measures.open-items]     # a number a post can name with `measure: open-items`
# command = ["/path/to/count-open-items"]
# pattern = '^OPEN: ([0-9]+)$'   # one group: the number in what the command prints
# timeout_seconds = 60
"""

ENV = """\
# Credentials from your app on https://www.linkedin.com/developers/apps
# This file is in .gitignore. Never commit it.
LINKEDIN_CLIENT_ID=
LINKEDIN_CLIENT_SECRET=
# Only needed when posting fails with a 426: set the newest version (YYYYMM).
LINKEDIN_API_VERSION=
"""

EXAMPLE_POST = """\
---
status: draft
slot: 2026-01-05
format: text
---

This is an example post. Change `status` to `queued` and set a `slot` date to schedule it.

Everything above the line with three dashes is the post.

---

## Notes

Everything from the line with three dashes down is private and is never posted.
"""

def gitignore(commit_receipts: bool = False) -> str:
    """The .gitignore of ``init``: every secret, log and state file the tool writes under its default name, and the
    default folder of the ``dma`` downloads. The names come from the defaults in config, so a new default cannot stay
    out of it. With ``commit_receipts`` (GitHub Actions mode) the receipts are left in: they are what stops a post
    from going out twice."""
    names = [ENV_FILE, *TOKENS_FILES.values(), *([] if commit_receipts else [f"{RECEIPTS_DIR}/"]),
             LOCK_FILE, LOG_FILE, SCHEDULE_LOG, HEARTBEAT_FILE, TOKEN_WARNED_FILE,
             f"{PurePath(QUOTA_FILE).stem}.*",       # the counter, its lock and its temporary files
             f"{DMA_OUT}/"]
    header = ("# GitHub Actions mode: the queue, published posts and receipts ARE committed.\n"
              "# Receipts must stay in git, they are what stops a post from going out twice.\n"
              if commit_receipts else "# Secrets, local state and downloaded data. Never commit these.\n")
    return header + "\n".join(names) + "\n"


GITIGNORE = gitignore()
