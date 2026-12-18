# linkedin-publisher

Write your LinkedIn posts as Markdown files. Put them in a folder with a date and a time.
When a post is due, you get a signal. You run one command and it goes out through LinkedIn's
official API, and the file moves to a `published` folder with its URL.

Nothing goes out unless a person decided it should. Either you press the button when a post
is due, or you decide in advance by marking a post `queued`, or by approving one exact version
of it (see *Approval*).

```
queue/2026-10-01-my-post.md   ->   linkedin-publisher publish --post   ->   published/2026-10-01-my-post.md
                                                                             linkedin_url: https://www.linkedin.com/feed/update/...
```

## Why this exists

**LinkedIn silently cuts posts short.** The post text is not plain text. It is a format in
which `( ) [ ] { } < > @ | * _ ~` and `\` are reserved. One unescaped parenthesis and
everything after it can vanish. The API still answers `201 Created`. One of my own posts
lost 63% of its text to a single parenthesis, and nothing reported an error.

This tool turns your Markdown into plain text, escapes what needs escaping, and runs a
preflight check that refuses to send anything that is still unsafe. `linkedin-publisher check`
shows exactly what will go out, without touching the network.

**The API cannot schedule.** It can only post right now. So scheduling happens here: a queue
of files with a `slot`, a `due` command that tells you what is ready, and an optional
reminder every 15 minutes. The posting itself stays a deliberate step.

**Posting twice is worse than not posting.** Every attempt leaves a local receipt: one just
before the post is sent, one with the outcome, both before the file is moved. A post that
went live is never offered again, not even after a failed move or a renamed file. And when
LinkedIn's answer is unclear (a timeout, a server error, a success without a usable post id,
or any answer that is neither a success nor a refusal), the tool does not try again by itself.
It tells you to check LinkedIn first. Receipts are read first and written later, so two runs
that start in the same second could both pass them. Before anything is sent, a run therefore
takes a *claim* on the post, a file that only one run can create. See *One post, one claim*.

## What it does and does not do

| Supported | Not supported |
|---|---|
| Text posts | Several images in one post |
| One image per post, with required alt text | Captions and a custom thumbnail for a video |
| One MP4 video per post, up to 500 MB | Polls |
| One PDF per post (a document or carousel), up to 100 MB and 300 pages | A first comment under a post as a company page |
| Posting as yourself (your personal profile) | Scheduling inside LinkedIn itself |
| Posting as a company page you have a role on (needs the optional community app) | Tagging people: an `@` is escaped and goes out as plain text |
| Markdown in your files (converted to plain text) | Pinning a comment (the API has no call for it) |
| Hashtags | Editing or deleting a post after it went out |
| Private notes below the post that are never sent | |
| A first comment under your own post, right after it or after a delay (needs the optional community app) | |
| A comment under any post, or an answer under a comment, from a link you copy (see *Comment from a link*, needs the optional community app) | |
| Downloading your own LinkedIn data, such as your messages (see *Download your own LinkedIn data*, needs its own app) | |
| The queue as JSON for another program, and moving a slot from there (`queue --json`, `reschedule`) | |

## Read this before you start: scheduling needs something that runs

LinkedIn's API cannot schedule a post. It can only post right now. So at the moment a post is
due, something has to run. There are two ways, and both have limits you should know about.

| | On your computer | In GitHub Actions |
|---|---|---|
| Set up with | `linkedin-publisher schedule install` | `linkedin-publisher init --github` |
| Works when your computer is off | **No** | Yes |
| Who decides that a post goes out | You, when it is due (default), or in advance with `--auto` | You, in advance, by marking it `queued` and pushing |
| Cost | Nothing | Actions minutes, see below |
| Timing | Within 15 minutes of the slot | At the first run after the slot, usually within 30 minutes, sometimes later when GitHub is busy |

A server that is always on (Hetzner, Google Cloud, a Raspberry Pi) is a third option. See *Other places to run it*.

**On your computer** it only runs while the computer is on and awake. A Mac that was asleep
runs once when it wakes up. A post more than 90 minutes late is then not posted, on purpose:
a post about this morning's news should not appear in the evening. You get told once.

**In GitHub Actions** there is no approval button at posting time. On GitHub Free, Pro and
Team, required reviewers for workflow runs are only available in public repositories, and
your queue of unpublished posts belongs in a private one. So in this mode the decision is the
moment you set `status: queued` and push. That is how most scheduling tools work.

**The token expires after about 60 days** in both modes. You then run
`linkedin-publisher auth` again on your own computer. In GitHub Actions mode you also update
one secret, and a daily check turns red a week before, so posting does not stop by surprise.

## Install

Python 3.11 or newer.

```bash
pipx install git+https://github.com/Vinix24/linkedin-publisher
# or: pip install git+https://github.com/Vinix24/linkedin-publisher

mkdir ~/linkedin && cd ~/linkedin
linkedin-publisher init
```

`init` creates `publisher.toml`, a `.env` with empty keys, a `.gitignore`, a `queue/` folder with an
example post and an empty `published/` folder. It works in the current folder, or in the folder you name:
`linkedin-publisher init ~/linkedin`. It never overwrites a file that exists: each file is created
in one step that fails when the file is there, so two `init` runs at once leave it byte for byte as it is.

The `.gitignore` keeps every secret and every local file of the tool out of git: `.env`, the token files
of the three apps (`.linkedin-tokens.json`, `.linkedin-community-tokens.json`,
`.linkedin-portability-tokens.json`), `.receipts/`, the lock, the logs, the call counter
(`.community-quota.*`) and `dma-data/`, the default folder for downloaded data. It knows the default
names only. A path you set yourself in `publisher.toml` needs its own line. Because `init` never
overwrites, a `.gitignore` from an older version stays as it was: compare it with this list and add what
is missing.

## Set up LinkedIn

You need your own LinkedIn app. That takes about fifteen minutes, once.

1. **A LinkedIn Page.** LinkedIn only lets you create an app that belongs to a Page, and you
   need to be an admin of it. A Page for your own business is fine. Posts still go out under
   your personal name.
2. **Create the app** at <https://www.linkedin.com/developers/apps/new>. Link it to your Page
   and upload a logo, which is required.
3. **Products tab.** Add *Share on LinkedIn* and *Sign In with LinkedIn using OpenID Connect*.
   Both are self-serve.
4. **Settings tab.** Verify the app. LinkedIn gives you a link that a Page admin has to
   approve. If you are the admin, open it and approve it yourself.
5. **Auth tab.** Under *Authorized redirect URLs* add exactly:
   `http://localhost:8765/callback`
6. **Copy the credentials** from the Auth tab into `.env`:
   ```
   LINKEDIN_CLIENT_ID=...
   LINKEDIN_CLIENT_SECRET=...
   ```
7. **Sign in:**
   ```bash
   linkedin-publisher auth
   linkedin-publisher status --online    # asks LinkedIn if the token works, posts nothing
   ```

### The token expires

Most self-serve apps do not get a refresh token. The access token lasts about 60 days. After
that, run `linkedin-publisher auth` again. `due` and `status` warn you from seven days before
it expires, so it does not surprise you on the morning you want to post.

An app that does get a refresh token renews by itself: every run that sends renews the access token
when it expires within a day. `linkedin-publisher refresh` does the same on its own. Without a refresh
token it tells you to run `auth` again.

`linkedin-publisher status --fail-days N` exits with code 2 when the main token is missing or expires
within N days. It is meant for a check in CI: the token check of the GitHub Actions mode uses it.

## Community Management API (optional)

The first comment (see *First comment*) goes out with a second token, from a second app that
has the Community Management API. That API is not self-serve: LinkedIn reviews every request.
Posting as yourself keeps running on the main token. Posting as a company page runs on this one.

### Who can get it, and why a second app

LinkedIn only gives the Community Management API to registered legal organizations, for
commercial use cases (see LinkedIn's
[Community Management App Review](https://learn.microsoft.com/en-us/linkedin/marketing/community-management-app-review)
page). LinkedIn also says: "Only request Community Management API Development Tier access with
new developer applications that don't have access to other API products."
([FAQ](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/community-management-overview))
LinkedIn does not name *Share on LinkedIn* there, but it is an API product too, and so is *Sign In
with LinkedIn using OpenID Connect*. The app you post with has both. That is why this tool puts the
Community Management API on a second app, separate from it.

LinkedIn's [restricted uses](https://learn.microsoft.com/en-us/linkedin/marketing/restricted-use-cases)
apply: member data from this API may not be used for advertising, sales or recruiting, and LinkedIn
names CRM and lead generation explicitly. Sending mass messages is on that list too, and none of
these products can send a direct message or a connection request. LinkedIn also limits how long you
may store member data that you retrieve through its APIs
([data storage requirements](https://learn.microsoft.com/en-us/linkedin/marketing/data-storage-requirements)).

### Get access

1. **Create the second app** at <https://www.linkedin.com/developers/apps/new>. It must belong
   to your LinkedIn Page, like the main app.
2. **Settings tab.** A super admin of that Page has to verify the app, as with the main app.
3. **Products tab.** Request access to the Community Management API, while the app has no other
   product. LinkedIn reviews the request. You get the Development Tier first.
4. **Auth tab.** After access is granted, add exactly `http://localhost:8765/callback` under
   *Authorized redirect URLs*, the same as the main app.

The Development Tier allows 500 calls per app and 100 per member per 24 hours, with no webhooks
([Increasing Access](https://learn.microsoft.com/en-us/linkedin/marketing/increasing-access)).
That is enough for one person's posts and comments, with one exception: a page post with a video or a
PDF. While LinkedIn processes the upload, the tool asks for its status every 5 seconds with the
community token, and every one of those calls counts. A long video can use up the 100 calls of the day
(see *The day counter for the community token*). LinkedIn wants the integration and its
testing finished within twelve months of getting access. The Standard Tier needs an App Review:
a request form under *My Apps > Products*, with a screencast of the app in use
([Community Management App Review](https://learn.microsoft.com/en-us/linkedin/marketing/community-management-app-review)).
Only ask for it once something runs.

### Connect it

1. Put its credentials in `.env` under their own keys. The main keys are never used for this
   app, even when they are set in your environment:
   ```
   LINKEDIN_COMMUNITY_CLIENT_ID=...
   LINKEDIN_COMMUNITY_CLIENT_SECRET=...
   ```
2. Add `[community]` to `publisher.toml`. Optional: `tokens_file` and `scopes`. Without `scopes`
   the tool asks for `r_basicprofile w_member_social w_member_social_feed r_member_postAnalytics
   r_member_profileAnalytics` (`COMMUNITY_SCOPES` in `src/linkedin_publisher/config.py`).
   The two analytics scopes are there so the same app can read your own post statistics later, with
   another job. This tool does not fetch them. To leave them out, set `scopes` without them, for example
   `scopes = "r_basicprofile w_member_social w_member_social_feed"`, and sign in again (step 3).
3. Run `linkedin-publisher auth --app community` in a browser signed in as the same member as
   the main app. Do this after access is granted: access to a product does not add scopes to a
   token you already have, so you sign in once more. The author comes from `/v2/me`, and a
   different member is refused. The same member has a different `urn:li:person` id on each app,
   so the tool compares the two logins by name and you do not need to compare the urns by hand.
   `refresh --app community` works like `refresh`.

### Post as a company page

A post can go out as a LinkedIn Page instead of as you, with the community token. This has not been
tested on the Development Tier yet, so LinkedIn may refuse it there.

1. The community app needs the `w_organization_social` scope, and your member account needs a role on
   the Page that may post for it: administrator, content administrator or direct sponsored content
   poster ([Posts API, Permissions](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/posts-api),
   [Organization Access Control](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/organizations/organization-access-control-by-role)).
   The tool does not check the role. Without one LinkedIn refuses the post and nothing goes out.
2. Name the page in `publisher.toml`. The number is the id of the Page, the one in the address of its
   admin view. A page without `[community]` is a config error.
   ```toml
   [community]

   [pages.acme]
   organization = "urn:li:organization:123456"
   ```
3. Run `linkedin-publisher auth --app community` again. With `[pages]` set it also asks for
   `w_organization_social`. Until then `status` and `precheck` say that the token lacks it. If
   LinkedIn refuses that scope, the whole community login fails, the first comment included: remove
   `[pages]` again in that case.
4. Put `author: acme` in the frontmatter of the post. Without `author` the post goes out as you,
   exactly as before. A name that is not configured refuses the post: `precheck` reports it and
   `publish` never sends it.

- The approval key covers the page, by its organization URN. Moving a post from you to a page, or to
  another page, voids the approval. A post without `author` keeps the key it had.
- Receipts and claims know a page post by its text and its organization URN. The same text can go out
  once as you and once on each page. Giving the page another name in the config does not post it twice.
- The image, video or PDF of a page post is uploaded with the page as its owner.
- A page post cannot have a first comment (the token would place it as you): it is refused.
- `due`, `precheck` and a dry run show `as page acme`, and `precheck --json` adds `"author": "acme"`.
  `status` lists the pages.
- A scheduled run leaves out a due page post that the community token cannot send and says so once
  through `[notify]`. A post as you that is due in the same window still goes out.
- Another program that shares the claims sees only posts as you (see *One post, one claim*).
- In GitHub Actions a page post does not go out: the workflow has no community token (see *Run it in
  GitHub Actions*).

## First comment

A post can carry a first comment, placed right after the post with the community token. Put the
text in a file with the post's name and the ending `.comment.md`, next to it: `example.md` +
`example.comment.md`. It is plain text and goes out as it is, with no escaping.

- The approval key covers the comment. Approving a post approves its comment, and changing the
  comment voids the approval. A post without a comment keeps the key it had.
- The comment never changes the status of the post. Its outcome goes into the receipts
  (`comment-attempt`, `comment-placed`, `comment-failed`, `comment-uncertain`), into the published
  file as `comment_status` (with `comment_urn` or `comment_error`), and through `[notify]` when it did
  not work.
- An unclear comment is never sent again by itself. Look at the post, then place it by hand with
  `linkedin-publisher publish --comment-retry --file <published post>`. It refuses when a receipt
  shows the comment was placed.
- Without a valid community token the post still goes out. `precheck` reports it in advance.

### Delay the first comment

A comment placed in the same second as the post looks staged. Set a delay and the publisher waits:

```markdown
---
status: queued
slot: 2026-10-01
comment_delay: 30m
---
```

- Values are `0`, or a whole number of minutes or hours: `30m`, `90m`, `1h`, `2h`. Anything else is
  refused as a content problem. `0` places the comment right after the post, as without a delay.
- A default for every post goes in the configuration: `[community]` `comment_delay = "1h"`. The
  field in a post wins over it, so `comment_delay: 0` turns the default off for that post.
- The delay is part of the approval, but only when the post has a comment and the delay is not
  zero. Changing the delay, or the config default a post relies on, voids the approval. Posts
  approved without a delay keep their key.
- When the post is placed, the published file gets `comment_status: scheduled` and `comment_due`
  (an absolute local time), and a `comment-scheduled` receipt is written. No comment is sent yet.
- Every scheduled `publish --post` run places the comments that are due, before it looks at the
  queue, so a due comment does not wait for a post. There is no long-running process: with a
  launchd `StartInterval` of 900 the comment goes out at the first run after its time, up to 15
  minutes late.
- So a delay needs a job that runs `publish --post`: `schedule install --auto`, or a cron job of your
  own. `schedule install` without `--auto` runs `publish --notify`, which never places a comment. The
  comment then waits until you run `publish --post` yourself, without `--file`. In GitHub Actions it is
  not placed at all (see *Run it in GitHub Actions*).
- Two runs cannot place the same comment: the comment takes an atomic claim of its own
  (`comment-<content key>`) before the first call to LinkedIn. It stays after a placed or unclear
  comment and is removed after a failure where nothing was sent. An unclear comment is never sent
  again by itself.
- A comment that is due while the community token is missing or expired is recorded as
  `comment_status: failed` with the reason and a notification. Fix the token, then
  `publish --comment-retry --file <published post>`.
- `due` and `status` list the scheduled comments and when they are due. `precheck` reports a
  scheduled comment whose community token will not be valid at its due time.

## Comment from a link

`comment` places a comment under a post, or an answer under a comment, from a link copied from
LinkedIn. It is meant for a job that holds a text a person approved: the command takes the digest of
that text and refuses any other. It uses the community token, as the first comment does. Without
`--dry-run` it places the comment.

```bash
linkedin-publisher comment \
  --on 'https://www.linkedin.com/feed/update/urn:li:activity:7400000000000000001/?commentUrn=urn%3Ali%3Acomment%3A%28activity%3A7400000000000000001%2C7400000000000000002%29' \
  --text-file reply.txt \
  --text-digest 465868f4e9e84a4055a39a31d5b81c0a55906ba84f62f1059d259f99e6f4eaa1 --dry-run
```

```
{"status": "dry-run", "comment_urn": null, "target": "urn:li:comment:(urn:li:activity:7400000000000000001,7400000000000000002)", "digest": "465868f4...", "url": "https://api.linkedin.com/rest/socialActions/...", "payload": {"actor": "urn:li:person:...", "object": "urn:li:activity:7400000000000000001", "parentComment": "urn:li:comment:(urn:li:activity:7400000000000000001,7400000000000000002)", "message": {"text": "Dank voor je reactie."}}}
```

- **The digest.** The text is normalized first: Unicode NFC, `\r\n` and `\r` become `\n`, and white
  space, U+FEFF and U+200B at the start and the end go. Nothing inside the text changes. The digest is sha256 as hex
  over the UTF-8 bytes, and the normalized text is what goes out. A missing digest, or one that does
  not match, is refused before the link is read or anything goes over the network. In Python:
  `from linkedin_publisher.textdigest import text_digest`. Another project can copy the test vectors
  in `tests/data/text_digest_vectors.json`.
- **The target.** `--on` takes a link or a bare URN: `/feed/update/urn:li:activity:<id>/` (also
  `ugcPost` and `share`), `/posts/<slug>-share-<id>-<x>/` (also `-activity-` and `-ugcPost-`), and a
  link with `commentUrn` or `dashCommentUrn`. A link to a comment places an answer under it.
  `--reply-to <comment>` does the same with the post in `--on`, which must then be its activity.
- A `lnkd.in` link is resolved over https, with one GET that does not follow the redirect, and the
  address it leads to is read as above. A dry run refuses it, since that is a network call.
- Any other form is refused. Nothing is guessed. An answer goes on the activity of the post, so only
  a comment whose URN is built on an activity can be answered. A link to an answer is refused too:
  LinkedIn has one level of answers, so use the link of the comment it answers. A bare URN of an
  answer looks the same as the URN of a comment and cannot be told apart: LinkedIn decides. A blank or
  unknown comment parameter, and any fragment (`#...`), is refused.
- `--dry-run` prints the target, the URL, the payload and the digest. It reads the community token
  file for the actor, and makes no network call and no receipt.
- `--verify` reads every page of comments under the target and looks for one from your own actor
  whose text has the same digest. It sends nothing. When it finds the comment it writes a
  `comment-placed` receipt with `"verified": true`, so no later run sends it again. When LinkedIn
  refuses to list the comments (a 4xx: the app gets 403 under other people's posts) it is
  `unverifiable`.
- **Once.** The whole history of the digest and target decides, not its last receipt. A plain run
  sends only when the history is empty, or holds nothing but attempts that each got their own
  `comment-failed` right after them: a clear refusal, so nothing went out. A `comment-failed` with no
  attempt before it was a refusal before the request, and changes nothing.
- **Sticky.** Any `comment-retry`, `comment-uncertain` or `comment-placed`, or an attempt without its
  own outcome right after it, makes the key sticky. From then on a plain run is refused for good, also
  after a retry that failed. That covers an unclear answer, a 201 without an id, a run that died
  mid-request and a placed receipt that could not be written.
- **`--retry-unclear`** is for a person who checked the comment is not there. It sends once more and
  writes a `comment-retry` receipt first. It is allowed when the key is sticky and nothing was placed,
  and refused when nothing is unclear or the comment was placed. A `--verify` that finds the comment
  writes `comment-placed`, which closes the key for every run.
- **One run at a time.** A run takes a claim (`.receipts/claims/`) before it reads the receipts and
  removes it after the outcome receipt. A second run that overlaps is refused. If the claim cannot be
  removed, a warning goes to stderr and the status stays what it was.
- **A claim left by a run that died.** A plain run takes it over when the history is clear as above,
  so everything written after the claim is too, and nothing went out. It writes a `comment-claim-recovered` note. Otherwise only
  `--retry-unclear` takes it over, once its process is gone. A refused run never touches a claim it did
  not take. A scheduled run reports a claim that outlives `claim_unresolved_minutes` without an outcome
  as a comment, with this advice.
- The digest and the target as given make the key of the receipts and the claim. The same post given
  as a share link and as an activity URN are two targets, so use one link form per comment.
- Stdout gets one JSON line on every path, with `status` (`placed`, `found`, `not-found`, `dry-run`,
  `refused`, `uncertain`, `unverifiable`, `busy` or `error`), `comment_urn`, `target` and `digest`. Anything
  but a success adds `error`.
  Messages go to stderr. `comment_urn` is built on the activity of the post. For a post given as a
  ugcPost or a share it is the id LinkedIn returned.
- Receipts: `comment-attempt` before the request, then `comment-placed`, `comment-failed` or
  `comment-uncertain`, with the digest, the target and the comment URN, never a text.
- In a test run `comment` refuses first, before it touches the token or writes a receipt. Only
  `--dry-run` works there.

| Code | Meaning |
|---|---|
| 0 | placed, a `dry-run`, or with `--verify` found |
| 1 | error: something nobody foresaw, or a configuration that cannot be read. The JSON line says what |
| 2 | refused, nothing was sent: the link, the digest, the community token, or LinkedIn answered 4xx |
| 3 | unclear: the comment may be there. Look with `--verify` |
| 4 | with `--verify`: not found |
| 5 | unverifiable: with `--verify`, LinkedIn refused to list the comments |
| 6 | busy: another run held the write lock for 300 s (see *One writer at a time*). Nothing was sent, no claim was taken, no token was refreshed. Run it again |

A usage error exits 2 as well, without a JSON line, and sends nothing. Exit 6 is new in 0.12.0: a caller
that lists the codes needs to know it. After exit 1, treat a
`comment-attempt` receipt as unclear.

## Download your own LinkedIn data (optional)

LinkedIn's Member Data Portability API lets you fetch your own data with your own app: your
messages, connections, posts and more. This tool can do that and writes plain files on your
computer. It sends nothing on and shows no content: the terminal, the log and the manifest hold
counts, domain names, times and stop reasons only.

**Who can use it.** LinkedIn offers this API only to members in the European Economic Area and
Switzerland, under the Digital Markets Act. Use is bound by LinkedIn's Member Data Portability API
Terms, which you accept when you request the product. Read them before you start.

### Get access

1. **Create an app** at <https://www.linkedin.com/developers/apps/new>. LinkedIn wants a Page for
   an app. For this product it asks you to use its default company page for Member Data
   Portability (Member), and not to create a new Page.
2. **Products tab.** Request access to *Member Data Portability API (Member)* and accept its terms.
3. **Auth tab.** Add exactly `http://localhost:8765/callback` under *Authorized redirect URLs*.
4. Put its credentials in `.env` under their own keys. No other app's keys are ever used for it:
   ```
   LINKEDIN_PORTABILITY_CLIENT_ID=...
   LINKEDIN_PORTABILITY_CLIENT_SECRET=...
   ```
5. Add `[portability]` to `publisher.toml`:
   ```toml
   [portability]
   tokens_file = ".linkedin-portability-tokens.json"   # default
   domains = ["INBOX", "CONNECTIONS"]                  # the only domains this tool will fetch
   ```
6. Run `linkedin-publisher auth --app portability` in a browser signed in as yourself.
   `refresh --app portability` works like `refresh`. When there is no refresh token, it says so and
   tells you to run `auth --app portability` again.

The scope is `r_dma_portability_self_serve`, the one LinkedIn names for this product. If LinkedIn
ever renames it, set `scopes = "..."` in `[portability]`.

### Commands

```
linkedin-publisher dma snapshot --domain INBOX --domain CONNECTIONS --out ~/linkedin-data
linkedin-publisher dma changelog --out ~/linkedin-data [--since EPOCH_MS]
```

- **The allowlist.** It is for `dma snapshot` only. A domain that `[portability].domains` does not
  name is refused before any call. `dma changelog` does not read the list: the change log is one
  stream of events of every resource, whatever `domains` says, so it is fetched even when `domains`
  is empty. A snapshot can hold sensitive domains such as invoices, phone numbers, applications and
  sign-in addresses. Name a domain only when you mean to download it, and run `dma changelog` only
  when you want every resource of the last 28 days.
- **Output.** Every run gets a folder named by its start time. A snapshot writes one
  `<DOMAIN>.jsonl` per domain (one row per line) and a `manifest.json`: per domain the rows, the
  pages, why it stopped and, where the rows carry a date field, the oldest and newest date.
  `changelog` writes `changelog.jsonl` and a manifest with counts per resource and method.
- **The `.partial` rule.** A run writes into `<run-id>.partial`. Only when every domain you asked for
  was read to its end (`end_of_pages`) is the folder renamed to `<run-id>`. Otherwise it stays
  `.partial` and the command exits with code 3. Read only folders without `.partial`.
- **How a snapshot ends.** LinkedIn says that the paging information can be incomplete after offline
  processing, and tells you to read until it answers 404 "No data found". The tool does that: it
  follows the next link when there is one (its `start` is a page number, not an offset, and the link
  must stay on the LinkedIn API host), asks for the next page number when there is none, and counts
  the "No data found" answer after at least one page as the end. The message may be "No data found",
  "No data found for this memberId" or "No data found for this domain and memberId" (the last is what
  INBOX answers after its final page); the `message` field must match one of them exactly. The same answer on the first page
  means the domain is not prepared yet (`no_data_yet`).
- **Other stop reasons.** `http_<code>` (a 404 without "No data found" is `http_404`, an error),
  `network_error`, `unreadable_answer` (HTTP 200 without `elements`, or without `snapshotData` in an
  element, or with an element of the wrong type: not the same as a valid empty page), `bad_next_link`,
  `paging_stuck`, `page_limit` and `not_started`. Any stop other than `end_of_pages` or `no_data_yet`
  ends the whole run: the domains after it are `not_started`. A 429 is one of those, and it is not retried.
- **Sign-in errors.** `auth` and `refresh` show a fixed message with the HTTP status and the command to
  run again, never what LinkedIn sent back. Each token file names its app, and a token of another app is
  refused. A portability token that does not name its app (one saved before 0.11.1) is not used: run
  `auth --app portability` again. Two apps cannot share a token file: the configuration is refused.
- **The change log goes back 28 days only.** Fetch it more often than that, with overlap, and
  de-duplicate on the event `id` when you merge runs. Within one run the tool already drops repeats.
- **Default folder.** Without `--out` the folder is `dma-data/` in the folder you run the command from.
  The `.gitignore` that `init` writes covers it, and so does the one of this repository. A
  `.gitignore` made by 0.14.0 or earlier does not: add `dma-data/` to it yourself. Keep your real output
  outside any repository.

### Recipe: incoming messages

1. `dma snapshot --domain INBOX` for the history.
2. `dma changelog` for recent messages: the events with `resourceName` `messages`. Run it at least
   every two weeks, with `--since` a few days before your last run.

The INBOX snapshot can lag far behind. Open `manifest.json` and look at the newest date: that is
how recent the snapshot is, and the change log has to cover everything after it.

### Your responsibility

INBOX holds personal data of other people: their names and what they wrote to you. You are the one
responsible for it under the GDPR. Store the output where only you can read it, outside a
repository, and delete what you no longer need.

The numbers the API wants: header `Linkedin-Version: 202312` and `X-Restli-Protocol-Version: 2.0.0`
(`API_VERSION` in `src/linkedin_publisher/dma.py`).

## Write a post

```markdown
---
status: queued
slot: 2026-10-01
slot_time: "10:00"
expires: 2026-10-15
---

The text of your post.

Markdown is fine: **bold** and *italic* are turned into plain text, because LinkedIn does
not render Markdown.

---

## Notes

Anything below a line with only three dashes is private. It is never posted.
```

| Field | Required | Meaning |
|---|---|---|
| `status` | yes | Only `queued` goes out. Use `draft` for anything that is not finished. |
| `slot` | yes | The date, `YYYY-MM-DD`. |
| `slot_time` | no | `HH:MM`. Without it, the default time for that weekday from `publisher.toml` is used. |
| `expires` | no | After this date the post is skipped, because it is no longer true. |
| `format` | no | `text` (default), `image`, `video` or `document`. |
| `alt_text` | for images | Describes the image for people who cannot see it. |
| `video_title` | no | Title of the video. |
| `document_title` | for documents | Title LinkedIn shows above the document. |
| `measure` | no | Name of a measure in `publisher.toml` whose number goes into the post, see *A number that is measured*. |
| `measure_line` | with `measure` | The sentence the number sits in, with `{n}` where the digits go. |
| `checks` | no | Addresses that must answer before the post is sent, one per line, see *Checks before sending*. |
| `author` | no | The name of a page in `publisher.toml`: the post goes out as that page, see *Post as a company page*. Without it the post goes out as you. |
| `comment_delay` | no | How long after the post its first comment goes out: `0`, `30m`, `1h`, see *Delay the first comment*. |

**Images:** put the image next to the post with the same name, and set `format: image` and
`alt_text`. `2026-10-01-my-post.md` goes with `2026-10-01-my-post.png` (or `.jpg`, `.jpeg`,
`.gif`). Without `format: image` the image is not sent: the post goes out as text, and nothing
warns you. `due` and the dry run show the format of each post.

**Videos:** the same pairing with an `.mp4`: `2026-10-01-my-post.mp4`, and `format: video`.
LinkedIn accepts 75 KB to 500 MB and 3 seconds to 30 minutes. The size is checked before
anything is sent. The tool uploads the video, waits until LinkedIn has processed it (up to
15 minutes) and only then creates the post. If processing fails, nothing is posted and the
reason is in the log. In GitHub Actions, keep videos under 100 MB: GitHub refuses larger
files in a repository.

**Documents:** the same pairing with a `.pdf`: `2026-10-01-my-post.pdf`, `format: document`
and a `document_title`. PDF only: export a Word or PowerPoint file to PDF first. LinkedIn
accepts up to 100 MB and 300 pages. The size is checked before anything is sent. The page
count only LinkedIn can judge. The tool uploads the PDF, waits until LinkedIn has processed it
(up to 10 minutes) and only then creates the post. If processing fails, nothing is posted and
the reason is in the log.

The frontmatter is a small part of YAML: flat `key: value` lines, quoted values and block scalars
(`|` keeps the line breaks, `>` joins the lines). Lists and nested values are not read. A
`# comment` after a value is ignored. Quote a value that has to contain ` #`.

## Daily use

```bash
linkedin-publisher due                  # what is due, and why the rest is skipped
linkedin-publisher check                # dry run over the whole queue: characters, escaping, preflight
linkedin-publisher publish              # show exactly what would be sent
linkedin-publisher publish --post       # post the next due post
linkedin-publisher publish --post --file queue/2026-10-01-my-post.md   # post this one now
linkedin-publisher publish --post --file queue/2026-10-01-my-post.md --retry
                                        # only after an unclear outcome, once you checked LinkedIn
linkedin-publisher approve --file queue/2026-10-01-my-post.md --by "Your Name"
                                        # sign off on this exact version, see Approval
linkedin-publisher measure              # update the measured number of today's and tomorrow's posts, never posts
linkedin-publisher precheck             # what would stop the posts of today and tomorrow, never posts
linkedin-publisher publish --post --require-approval
                                        # for a job nobody watches: refuses unless approval is required
```

One post per run. If two are due, it takes the first and tells you about the other.
`linkedin-publisher` without a command runs `due`.

`publish` exits with 0 when the run did its work and 1 when it could not: an error, a refused or
unclear post, or a claim or lock it did not get. A scheduled run (`--post` without `--file`, or
`--notify`) exits with 3 when it found something new to report: a missed slot, a claim without an
outcome, a post that waits for approval, a failed check, or a page post the community token cannot
send. Each of those is reported once, so a job turns red once and not on every run.

A post that missed its slot by more than 90 minutes is not posted late. A scheduled run tells
you once (a notification on your computer, a red run in GitHub Actions), and you decide:
give it a new slot or take it out of the queue. `due` always shows it. Change
`grace_minutes` in `publisher.toml` if you want a different window.

## Run it on your computer

```bash
linkedin-publisher schedule install          # every 15 minutes: notify when a post is due
linkedin-publisher schedule install --auto   # every 15 minutes: post when a post is due
linkedin-publisher schedule show             # is it installed, and when did it last run
linkedin-publisher schedule remove
```

macOS uses launchd, Linux uses cron. On Windows, use Task Scheduler to run
`linkedin-publisher publish --notify` every 15 minutes, or use GitHub Actions.

On macOS, a scheduled job may not read `~/Desktop` or `~/Documents` unless the Python that
runs this tool has Full Disk Access (*System Settings, Privacy & Security*). Without it the
run stops with "no permission to read the queue folder". Simpler: keep the queue elsewhere.

Desktop notifications work on macOS and Linux. On Windows the message only goes to the log.
During the last week before the token expires, a scheduled run warns you once a day.

`schedule show` tells you when the last check ran. If that is more than 30 minutes ago, the
computer was asleep or the job is gone. An empty log alone cannot tell you that.

A job that wakes late catches up once. Within `grace_minutes` of the slot it posts, with the
same rules as on time (an approval is still required when you turned that on). After that it
only reports the post as missed, once, and what happens next is your decision. The tool never
wakes the computer and never changes its power settings.

To run it without a person at the keyboard, use `schedule install --auto` with approval
required, and a notification command for the messages you would otherwise miss:

```bash
linkedin-publisher schedule install --auto
```

`[approval] required` is off by default. Under a configuration where it is missing or `false`, a
scheduled `publish --post` posts everything that is due, approved or not. A job that nobody watches
can say that it relies on approval:

```bash
linkedin-publisher publish --post --require-approval
```

With the flag, a run whose configuration does not have `required = true` under `[approval]` sends
nothing. It stops before it reads the queue, the receipts or anything else, exits with 1 and an error
that names the option, and sends one notification, so the job is not stopped in silence. It writes no
note in the receipts. This holds for every form of `publish`, `--notify`, the dry run and `--file`
included. With `required = true` the flag changes nothing, and without the flag nothing changes
either. `schedule install --auto` and the GitHub Actions workflow do not add the flag. It is for a
command you write yourself, in cron or a systemd unit for instance.

## Approval: a person signs off on one version

By default `queued` is the approval. When a scheduled job posts for you, that can be too
little: a post is edited after you read it, or its image is replaced, and the job posts what
it finds. Turn on approval and a scheduled run only posts a post that a person signed off on,
in exactly the version that is about to go out.

```toml
[approval]
required = true
```

```bash
linkedin-publisher approve --file queue/2026-10-01-my-post.md --by "Your Name"
```

`approve` adds three fields to the frontmatter and changes nothing else in the file, not
even a line ending:

```yaml
approved_by: "Your Name"
approved_at: 2026-10-01T09:12:44+02:00
approved_key: "6f1c..."   # sha256 over what goes out
```

The key is a hash over everything that is sent: the text (without the private notes), the
format, the alt text, the title, and the bytes of the image, video or PDF. Change any of
those and the approval stops counting. Change the slot, the status or any other field and it
keeps counting. Writing the three fields does not change the key. Running `approve` again
overwrites all three. `approve` refuses a post that has a content problem, or that a receipt
shows as already posted, and `--by` has no default. It reads, checks and replaces the file under the write lock
(see *One writer at a time*), so a `reschedule` cannot be undone by it, and it waits as long as `publish` does.
When another run holds the lock for the whole wait, nothing is written and the exit code is 6.

With `required = true`, a scheduled `publish --post` looks at every due post before it sends
anything:

| The post | What the run does |
|---|---|
| has no approval | does not post, notifies once that it is due and needs one |
| has an approval that belongs to another version | does not post, notifies once that the approval belongs to a different version |
| has an approval for exactly this version | posts it, one post per run as always |

A post that is waiting for approval does not hold up an approved post behind it. The notices
are written to the receipts (`approval-missing`, `approval-mismatch`), so each goes out once
per version of the post and not on every run. `due` shows `[approved]`, `[not approved]` or
`[approval belongs to a different version]` next to each due post.

`publish --post --file` is a person pressing the button and needs no approval. `--notify`
only signals that a post is due and is not affected.

A post that carries a number that is measured shortly before it goes out can be approved too: see
*A number that is measured*.

The check happens when the run has decided to send. A file that someone replaces in the
seconds between that check and the upload is not caught.

The field names are configurable, like `ready_status`:

```toml
[frontmatter]
approved_by_field = "signed_off_by"
approved_at_field = "signed_off_at"
approved_key_field = "signed_off_key"
```

## The day counter for the community token

LinkedIn allows 100 calls per member per app per day (reset 00:00 UTC) and sends no rate-limit headers.
So the package counts the calls itself, at the lowest point a request passes (`transport.py`). New in 0.14.0.

- **What counts.** Every request that carries the community token, counted before it is made, a failed
  one too. That includes a redirect, the upload of an image or PDF for a page post, and every status check
  while LinkedIn processes a video or PDF of a page post. Calls with the main token belong to another app
  and are not counted.
- **Where.** Per UTC date, in total and per kind, in `.community-quota.json` next to the lock file. 14
  days are kept. The kinds are `comment`, `firstcomment`, `page_post`, `verify` (the login check of
  `auth --app community`), `read_comments` (`comment --verify`) and `stats`, which is there for a
  statistics job and which this tool never counts.
- **It only counts.** It never holds back a call, a post or a comment, also not when the limit is
  reached. If the counter cannot be written, a warning goes to stderr and the call goes on.
- **`[quota]`** in `publisher.toml` sets `daily_limit` (default 100) and `posting_reserve` (default 50).
  The tool does not keep the reserve free. The two numbers are for a program that reads `quota` before it
  spends calls on anything but placing: they decide `beschikbaar_voor_overig`.
- **`linkedin-publisher quota`** sends nothing and prints today (UTC) as JSON, with or without `--json`:
  `datum`, `totaal`, `per_soort`, `daily_limit`, `posting_reserve` and `beschikbaar_voor_overig`. That
  last one is the limit minus the reserve minus what `verify`, `read_comments` and `stats` used today,
  never below 0. An unreadable or inconsistent counter file gives `{"status": "error", ...}` with
  `beschikbaar_voor_overig` 0, and exit 1.

## One writer at a time

Two jobs can share one token: the one that posts and the one that comments. Only one of them may write to
LinkedIn at any moment. Since 0.12.0 that is a real lock: an exclusive `flock` on the lock file in the status
folder (`.publisher.lock`, or `lock_file` under `[paths]`).

- It is taken by every run that writes: `publish --post` (a scheduled run, `--file`, `--retry`), the first
  comment after a post, `publish --comment-retry`, `comment` (also `--retry-unclear`) and, since 0.13.0,
  `reschedule`. A dry run, `--notify`, `--verify` and the commands that only read do not take it.
- It is taken before the claim and before the token refresh. A run that has to wait has done nothing.
  `approve` takes it as well, 6 being its exit code when the wait runs out. So does `measure`, for the moment
  it reads the file, judges it again and writes the number: the measure command itself runs without the lock.
  When the wait runs out, `measure` writes nothing and exits with 6.
- `publish` reads the post it sends again once it has the lock, and reads the clock again as well, with the
  same function as at the start of the run (`datetime.now()`). A different text (a new slot from `reschedule`,
  a new approval) means it was chosen on another version: nothing is sent, no claim is taken, no token is
  refreshed, the log says so and the exit code is 1. A queued post is also judged again against that clock:
  its `expires` day may have passed. The grace period is not, a wait does not strand a post.
- `--lock-wait SECONDS` on `publish`, `comment`, `approve`, `measure` and `reschedule` changes the wait: a finite number
  from 0 to 3600. Anything else (`abc`, `nan`, `inf`, `-1`, `3601`) is a usage error with exit 2, for
  `reschedule` a JSON line with `geweigerd` and nothing written.
- A run that does not get it tries again, within one budget of 300 seconds for the whole run (a scheduled
  `publish --post` that takes the lock for a due comment and then for the post does not wait twice). After
  that `publish` logs one line and exits with 1, and `comment` prints `{"status": "busy", ...}` and exits
  with 6. Neither has called LinkedIn. When the wait runs out while a due first comment is being placed, the
  whole run stops: no post and no further comments follow, and the comment stays scheduled for the next run.
- The system drops the lock when its holder ends, also when it is killed, so there is no stale lock to wait
  out and no age limit. The file is never removed, and holds the pid of the current holder, for a person who
  wonders who it is. It decides nothing.
- Windows has no `flock`: there the runs are not serialized. The claim per post and per comment still holds.

## One post, one claim

Two runs can start in the same second: a scheduled job and a command you typed, or two
tools that share one queue. Both read the receipts, both see nothing, both send. To make that
impossible, a run creates a file before it sends, and only one run can create it:

```
.receipts/claims/<content key>.claim     {"pid", "file", "route", "claimed_at"}
```

It is created with `O_CREAT | O_EXCL`, so the filesystem decides who gets it. The run that
does not get it stops, writes a line in the log and returns a non-zero exit code. It calls
LinkedIn zero times and writes no `failed` receipt. This applies to every way of sending,
`publish --post --file` included. The claim is taken after the receipt checks and before the
`attempt` receipt and the first call to LinkedIn.

| How the run ends | The claim |
|---|---|
| `placed` | stays for good |
| `failed` or `preflight-rejected` (nothing was sent) | the receipt is written first, then the claim is removed |
| `uncertain`, or the run dies | stays |

A claim that stays without an outcome is unresolved. A scheduled run reports a claim that is
older than 15 minutes and whose post has no `placed` receipt, once, and tells you to look at
LinkedIn. Nobody posts that post again by themselves. A video can take up to 15 minutes to
process, so if you post video, raise the limit:

```toml
[claims]
unresolved_minutes = 30
```

If the post is not on LinkedIn, `publish --post --file <post> --retry` takes the claim over.
It refuses while the process that made the claim is still running, it refuses a claim that
names no process until that claim is a minute old (its owner may be about to write it), it
refuses a post that has a `placed` receipt, and when two retries start together only one gets
the claim. The old
claim is kept next to the new one as `<key>.claim.retired-<id>`. Where the tool cannot check
whether the process still runs (Windows), `--retry` leaves the claim alone and tells you to
remove the file yourself after you checked LinkedIn.

Another program that places posts in the same folder takes part by following the same file
contract: same path, same `O_EXCL` creation, same JSON, and the same rule that a `placed`
claim stays. That holds for posts as you. The key of a page post also covers its organization URN,
so a program that keys by the text alone does not see those claims.

## A number that is measured

Some posts carry one number that is only known shortly before they go out, such as "There are 53
items left." An approval is about one exact version, and a number that changes would void it every
time. Here both fit together: the post names the number and the sentence it sits in, the
configuration says how to measure it, and the approval key ignores exactly those digits.

In the post:

```yaml
measure: open-items
measure_line: "There are {n} items left."
```

In `publisher.toml`:

```toml
[measures.open-items]
command = ["/path/to/count-open-items"]   # an argument list, no shell; runs in the folder of publisher.toml
pattern = '^OPEN: ([0-9]+)$'               # one group: the number; matched against what the command prints
timeout_seconds = 60                       # default 60
```

`{n}` stands for the digits. The rest of `measure_line` is literal, and it has to match the text of
the post exactly once. A post can name a measure but never a command: the commands are the ones in
the configuration, and nothing else is ever run.

**The approval.** The key hashes the text with the digits at that place replaced by a fixed token,
and it covers `measure_line` and the place of the number as well. So only the digits may change
after `approve`. One other word, a changed `measure_line` or a second number somewhere else voids
the approval as before. A `measure_line` that matches zero times or more than once cannot be
approved, and a scheduled run reports such a post as a mismatch. A post without `measure_line` has
the key it always had.

**Measuring.** Run `measure` from your own scheduler, once a day:

```bash
linkedin-publisher measure                  # queued posts with a slot today or tomorrow
linkedin-publisher measure --days-ahead 3   # today up to three days from now
```

It runs the command with its timeout, and writes only the digits into the file, the same way
`approve` writes: a temporary file, a check that the file did not change meanwhile, a rename.
Nothing else in the file changes, not even a line ending. It writes a `measured` note with the old
and the new number (`53->49`). It never posts, and `publish --post` never measures by itself.

The identity of a post in the receipts and the claims is a hash of its text, digits included, and
for a page post of its organization URN too (see *Post as a company page*). A number changed after
something was tried with that text would be a post that no receipt and no claim knows, and it could
go out a second time. So `measure` leaves a post alone, per post, when:

| | |
|---|---|
| its slot time has been reached | also checked again after the command ran, which can take a while |
| a claim exists for its text | |
| a receipt shows it as placed | |
| a receipt shows it as uncertain, or an attempt without an outcome | |

`measure` refuses to write the number in these cases. It cannot stop a person from editing the digits
by hand, and a digits-only edit keeps the approval. So the other commands hold such a post: when any
claim names the file of a post that has a `measure_line`, a scheduled run skips it and
`publish --file` stops, both with a message that points at LinkedIn and at `--retry`. That covers an
earlier attempt that left a claim behind: an unclear outcome, a crash, or a post that went live and
could not be moved. Look at your profile first. If the post is not there,
`publish --post --file <the post> --retry` sends it. Posts without a `measure_line` are judged by
their text alone, as before.

If the measurement fails (the command exits non-zero, runs too long, prints nothing the pattern
finds, or prints two things it finds) the post keeps its last number and still goes out. You get
one notification per post and reason (`measure-failed`). The pattern has to find exactly one number
in the output: a pattern that fits two lines would otherwise quietly pick the wrong one. A number
of more than 12 digits is treated as a failure too.

`measure` exits with 0, with 3 when it reported a measurement that failed, and with 6 when another
run held the write lock for the whole wait.

## Checks before sending

A post can name addresses that must answer before it goes out. Use it for things that were true
when you wrote the post: the article you link to is live, or a page still says what the last
sentence of the post claims.

```yaml
checks: |
  https://example.org/blog/my-article
  https://example.org/waitlist | Join the waiting list
```

One check per line. An address on its own must answer `200` once redirects are followed. With
` | text` the page must also contain that text, exactly as written, in the raw page. Use `|`, not
`>`: a folded block joins the lines into one that cannot be read. Only `http` and `https` are
accepted. A line that cannot be read counts as a check that failed, because a check nobody can run
must not let the post through.

A scheduled `publish --post` asks the checks of the posts that are due, after the approval and
before the claim. If one fails, for whatever reason, a network error included, that post is not
sent. You get one notification per check and kind of failure, with the post, the slot and the check
(`check-failed`). The next run asks again, so a site that was down for a minute does not cost the
post, as long as it answers within the 90 minutes. A post with a failing check does not hold up the
next due post. All checks of a post are asked, so one run names everything that is wrong.

`publish --post --file` is a person deciding and runs no checks. `due` and the dry run list the
checks without asking them. Checks are not part of the approval key. How long a check waits:

```toml
[checks]
timeout_seconds = 15   # default 15
```

## The queue as data, and moving a slot

Two commands for a program that mirrors the planning. The Markdown files stay the source: the program reads
them through `queue --json` and changes a slot through `reschedule`. Both are new in 0.13.0.

### `queue`

```bash
linkedin-publisher queue --json
```

`queue --json` prints one JSON document and only reads: no network call, no alert, no receipt, no claim, no
write lock. Without `--json` the queue is listed for a person.

```
{"schema": 1, "generated_at": "2026-12-10T09:00:00+01:00", "posts": [
  {"file": "/home/me/queue/2026-12-22-example.md", "post_key": "9f2c...", "slot": "2026-12-22T14:30:00+01:00",
   "status": null, "frontmatter_status": "queued", "language": null, "approval": "approved",
   "claim": false, "placed": false}]}
```

- `slot`: the moment `publish` treats the slot as reached, with the offset of that day, or `null` without a
  usable slot. The slot is a wall time in the local time of the process, which is also what `publish` and
  `reschedule` take for "now": exactly what `datetime.now()` gives, as in 0.12.0. `TZ` decides, and the zone of
  the computer when `TZ` is not set, a POSIX value such as `UTC0` included. There is no zone setting of its own.
  A time the clock jumps over (spring) shows the end of the jump. A time that happens twice (autumn) shows
  the first one.
- `status`: the latest outcome in the receipts, `null` when there is none. `frontmatter_status` is the `status`
  field of the file. `language` is always `null`. `approval`: `approved`, `missing`, `mismatch` or `external`.
  `claim`: a claim exists. `placed`: a `placed` receipt exists.

Any failure is `{"status": "error", "error": "..."}` and exit 1, never a shorter list. It names the kind of
problem, never the content of a post or a token.

### `reschedule`

```bash
linkedin-publisher reschedule queue/2026-12-20-example.md --slot 2026-12-22 --time 14:30 \
  --expect-slot 2026-12-20 --expect-time 10:00
```

The file is a path, or a name relative to the current folder or the folder of the configuration. It must be a
post in the queue folder: any other file is refused. It writes the lines `slot` and `slot_time` and no other
byte: not other fields, not other comments, not the line endings, not the body. A comment behind the old
`slot` or `slot_time` goes with the value. A moved post keeps its approval key and its post key.

- It takes the write lock first (see *One writer at a time*) and waits as long as `publish` does.
  `--lock-wait SECONDS` changes the wait (0 to 3600). "Now" is read after the lock is taken, so a long wait
  cannot make the margin shorter than it says.
- It refuses, and writes nothing, when any claim names the file (under any text), when a `placed` receipt
  exists, when the new slot is not later than now plus the margin, and when the current slot is not later than
  now plus the margin, however long ago it was. `--margin MINUTES` is a whole number from 0 to 1440, default 30.
- All times are compared as UTC moments, converted with the local rules of the process described under `queue`.
  A new slot that does not exist (the clock jumps over it) or happens twice is refused. A `slot` or `slot_time` that is not one plain line (a block scalar, a continued value)
  is refused.
- `--expect-slot` and `--expect-time` are a compare-and-swap: another day or time now is a `conflict`. When the
  post already has the new slot nothing is written and the answer is `toegepast`. That confirms the wanted
  state and nothing else: `placed` and `claim` in the same line say whether the post is still movable.

One JSON line on stdout, always: `{"status": ..., "file": ..., "slot": ..., "time": ..., "current_slot": ...,
"placed": ..., "claim": ..., "reason": ...}`. `status` is `toegepast`, `geweigerd`, `conflict`, `bezet` or `error`.

| Code | Meaning |
|---|---|
| 0 | `toegepast`: the slot was written, or was already the new one |
| 1 | `error`: a configuration, queue, receipt or file problem |
| 2 | `geweigerd`: refused, nothing written. The reason says why |
| 3 | `conflict`: the slot is not the expected one, nothing written |
| 6 | `bezet`: another run held the write lock for the whole wait, nothing written. Run it again |

Every argument error is one JSON line with `geweigerd` and exit 2 as well, once `argparse` has chosen `reschedule`:
a missing argument and a value that looks like an option (`--lock-wait -inf`, `--margin -5`) included.
`queue --json` answers an argument error with `{"status": "error", "error": "..."}` and exit 2 once `argparse`
has recognised `--json` after `queue`. This holds for `--json=true`, an abbreviation such as `--js`, and an
unknown option after the command. What `argparse` decided counts, not a word in the arguments:
`--config reschedule publish --bogus` is a `publish` error. An error that falls before `argparse` has chosen the
command (`--version=bad reschedule ...`, `--json` before `queue`) is the plain `argparse` error, as are the commands
for a person. An unknown option is kept and reported once the command is chosen, wherever it stands: `--bogus queue --json` is JSON.

## Precheck: look at the coming days

`precheck` answers one question ahead of time: what would stop these posts? It never sends, never
edits a file and never takes a claim.

```bash
linkedin-publisher precheck                    # posts with a slot today or tomorrow
linkedin-publisher precheck --days-ahead 0     # today only
linkedin-publisher precheck --json             # for another tool to read
```

For every queued post that has not reached its slot yet it looks at:

| | |
|---|---|
| approval | valid, when `[approval] required` is on; a `measure_line` that does not match is named |
| checks | every address answers (this is the one place `precheck` uses the network) |
| media | the image, video or PDF the format needs is there, and the text passes the preflight |
| expiry | the `expires` date is not before the day of the slot |
| blocked | no claim and no unclear attempt that would keep a scheduled run from sending it |

```
Precheck 2026-09-22 17:00: posts with a slot up to and including 2026-09-23

2026-09-23 10:00  launch.md  1 problem(s)
    approval-missing: nobody approved it. Run: linkedin-publisher approve --file /home/you/linkedin/queue/launch.md --by NAME
2026-09-23 11:00  tips.md  ok
```

The exit code is 0 when nothing is wrong and 3 when something is. Each problem is also sent through
the notification hook, with the post, the slot and exactly what is missing. A problem is notified
once per post, problem and calendar day, so a run in the evening and a run the next morning both
speak up while there is still time to act, and a run every hour does not repeat itself. Every run
lists all problems, notified or not. The notes are `precheck` in the receipts.

The JSON has a fixed shape. A page post adds `"author"`, as described under *Post as a company page*:

```json
{
  "schema": 1,
  "days_ahead": 1,
  "posts": [
    {"post": "launch.md", "slot_date": "2026-09-23", "slot_time": "10:00",
     "route": "publisher", "checked": true,
     "problems": [{"kind": "approval-missing", "message": "nobody approved it. Run: ..."}]}
  ]
}
```

`kind` is one of `approval-missing`, `approval-mismatch`, `measure-line`, `media`, `content`,
`expired`, `blocked`, `comment`, `page`, `check-failed`. `page` means a page post that the community
token cannot send: no token, an expired one, one that cannot be read, or one without
`w_organization_social`.

One key is added only when it has something to say: `scheduled_comments`, a list of
`{"post", "due", "problem"}` for each delayed first comment whose community token will not do at its
due time (see *Delay the first comment*). Such a comment also makes the exit code 3. Without one the
JSON keeps the shape above.

**Posts that run somewhere else.** While you move posts over from another way of posting, some
posts do not run through this tool's schedule and have no approval in the file. Name the field and
the text that marks them:

```toml
[approval]
required = true
external_route_field = "note"             # a frontmatter field, any free text
external_route_text = "runs via a cron"   # a post whose field contains this text is on another route
```

Such a post is shown as `route: external, not checked` (`"route": "external", "checked": false` in
the JSON), with no problem and no notification. It stays visible on purpose: it still hangs on
something else. The text is matched exactly, capitals included.

A post counts as external only while the file has no `approved_key`. An approval in the file means
this tool is the route: `precheck` checks the post in full, an approval for a different version is
reported as `approval-mismatch`, and a scheduled run sends it when the approval is valid.

With approval required, a scheduled `publish --post` leaves an external post alone as well. It does
not send it, writes no note in the receipts and sends no notification. It writes one line to the log
(`runs through another route`), and `due` and the dry run show `[external route]` next to it.

Run `measure` and `precheck` from the scheduler you already use. They are plain commands:

```
7 17 * * *   linkedin-publisher --config /path/to/publisher.toml measure
30 17 * * *  linkedin-publisher --config /path/to/publisher.toml precheck
30 8 * * *   linkedin-publisher --config /path/to/publisher.toml precheck --days-ahead 0
```

## Notifications for a job nobody watches

A desktop notification reaches nobody when a launchd or cron job runs on a machine without
a screen. Point the tool at a command:

```toml
[notify]
command = ["/path/to/script"]
```

The command is called with the title and the message added as the last two arguments, for
example `/path/to/script "LinkedIn post needs approval" "2026-10-01-my-post is due ..."`. It
runs without a shell, so nothing in a title can be interpreted as a command, and it is
stopped after 30 seconds. The desktop notification still goes out as well. If the command
fails, is missing or hangs, that is written to the log and the run goes on: a post is never
held up by a broken notification channel. Without the option nothing changes.

## Run it in GitHub Actions (computer may be off)

```bash
mkdir my-linkedin-queue && cd my-linkedin-queue
linkedin-publisher init --github            # uses your computer's timezone, or pass --timezone

# fill in .env, then:
linkedin-publisher auth

git init && git add -A && git commit -m "LinkedIn queue"
gh repo create my-linkedin-queue --private --source . --push

gh secret set LINKEDIN_CLIENT_ID
gh secret set LINKEDIN_CLIENT_SECRET
gh secret set LINKEDIN_TOKENS < .linkedin-tokens.json
```

**Keep this repository private.** It holds posts you have not published yet.

To schedule a post: write it in `queue/`, set `status: queued` and a `slot`, and push. The
workflow posts it, moves it to `published/` with its URL, and commits that back, together
with the receipt that stops it from going out twice.

What `init --github` adds:

- `.github/workflows/linkedin-publisher.yml` runs every 30 minutes between 06:00 and 22:59
  in your timezone. Posts are published in that timezone, not in UTC. Both workflows install the
  version of the tool you ran `init --github` with (`@v` and its number in the `pip install` line).
  To upgrade, change that line.
- `.github/workflows/linkedin-token-check.yml` runs once a day and fails during the last
  week before your token expires. Renew with:
  `linkedin-publisher auth && gh secret set LINKEDIN_TOKENS < .linkedin-tokens.json`
- a `.gitignore` that keeps `.env`, the token files of all three apps, the lock, the logs, the call
  counter and `dma-data/` out of git, but commits the queue, published posts and receipts. A
  `.gitignore` from an older version does not know the community and portability token files: see
  *Install* for the list, and check it before you run `git add -A`.

**What does not run here.** The workflow only has the main token. Everything that needs the
community token stays on your own computer or a server:

- A first comment is not placed. The post goes out, and the published file says
  `comment_status: failed`. A delayed comment fails the same way at its time.
- A page post does not go out. The run reports it once and turns red. The post stays in the queue
  until its slot is missed.
- `comment` and the `dma` downloads do not run in the workflow.

**Actions minutes.** The publish workflow runs about 1,100 times a month. Even if every run
counted as a full minute, that stays well under the 2,000 free minutes a month for private
repositories on GitHub Free. Check your usage under *Settings, Billing* if you run other
workflows in private repositories too.

## Other places to run it

Any Linux machine that is always on works, with no extra code: a small server at Hetzner or
DigitalOcean, a virtual machine at Google Cloud, AWS or Azure, or a Raspberry Pi at home.
`schedule` uses cron there.

```bash
pipx install git+https://github.com/Vinix24/linkedin-publisher
mkdir ~/linkedin && cd ~/linkedin && linkedin-publisher init
# copy .env and .linkedin-tokens.json from the computer where you ran `auth`
linkedin-publisher status --online
linkedin-publisher schedule install --auto
```

Three things to know:

- **`auth` needs a browser**, which a server does not have. Run it on your own computer and
  copy `.linkedin-tokens.json` to the server. Do the same when the token expires.
- **Use `--auto` on a server.** A desktop notification reaches no one there. The approval
  moment is then the same as in GitHub Actions: marking a post `queued`.
- **Getting posts onto the server.** Write them there, or keep the queue in a private git
  repository and run `git pull` before and `git push` after, the way the GitHub Actions
  workflow does.

Serverless runtimes such as Cloud Run jobs or AWS Lambda do not work out of the box. The tool
keeps its queue, published posts and receipts on disk between runs, and those runtimes start
empty every time.

Scheduling on Linux is covered by the tests but has not yet been run on a real server.

## Configuration

`publisher.toml`, created by `init`. Every path is relative to this file. The tool finds it
through `--config`, then `$LINKEDIN_PUBLISHER_CONFIG`, then `./publisher.toml`.

You can point it at folders and field names you already use. For example, a queue in Dutch:

```toml
[paths]
queue = "~/Content/linkedin/buffer"
published = "~/Content/linkedin/gepubliceerd"

[frontmatter]
ready_status = "buffer"
published_status = "gepubliceerd"
expires_key = "houdbaar_tot"
notes_headings = ["Image Brief", "Notes"]

[slots]
default = "10:00"
sat = "11:00"
sun = "11:00"
```

A `publisher.toml` for a job that posts without a person at the keyboard, with a first comment
an hour after each post:

```toml
[paths]
queue = "queue"
published = "published"

[frontmatter]
approved_by_field = "approved_by"      # these three are the defaults
approved_at_field = "approved_at"
approved_key_field = "approved_key"
measure_field = "measure"              # and these three
measure_line_field = "measure_line"
checks_field = "checks"

[slots]
default = "10:00"
grace_minutes = 90

[approval]
required = true                        # default false: nothing changes for existing setups
external_route_field = "note"          # default none; posts marked this way and without approved_key are left to their own route
external_route_text = "runs via a cron"

[claims]
unresolved_minutes = 15                # default 15

[checks]
timeout_seconds = 15                   # default 15

[measures.open-items]                  # one section per measure a post can name
command = ["/path/to/count-open-items"]
pattern = '^OPEN: ([0-9]+)$'
timeout_seconds = 60                   # default 60

[notify]
command = ["/Users/YOU/bin/tell-me"]   # default: none, the desktop notification only

[community]                            # the optional second app, see Community Management API
comment_delay = "1h"                   # default 0

[quota]
daily_limit = 100                      # default 100
posting_reserve = 50                   # default 50
```

Pages (`[pages.NAME]`) and the data download (`[portability]`) have their own sections above. The
other keys, with their defaults:

| Key | Default | Meaning |
|---|---|---|
| `[paths]` `env_file` | `.env` | The file with the client ids and secrets. |
| `[paths]` `tokens_file` | `.linkedin-tokens.json` | The token of the main app. The other apps set theirs in their own section. |
| `[paths]` `receipts` | `.receipts` | The receipts, and the claims in `claims/` below it. |
| `[paths]` `lock_file` | `.publisher.lock` | The write lock. The call counter sits next to it. |
| `[paths]` `log_file` | `publisher.log` | The log of every run. |
| `[paths]` `heartbeat_file` | `.last-check` | When the schedule last ran, for `schedule show`. |
| `[api]` `version` | `202606` | The LinkedIn API version, `YYYYMM`. `LINKEDIN_API_VERSION` in `.env` wins over it. The data download keeps its own version. |
| `[auth]` `redirect_port` | `8765` | The port of the sign-in callback. The redirect URL in every app must then be `http://localhost:<port>/callback`. |

A path you change here is not in the `.gitignore` that `init` wrote. Add it yourself.

## When something goes wrong

| You see | What to do |
|---|---|
| `LINKEDIN_CLIENT_ID is missing` | Fill in `.env`, see *Set up LinkedIn*. |
| `401` or "rejects the token" | The token expired. Run `linkedin-publisher auth`. |
| `403` when posting | *Share on LinkedIn* is not added to your app, or the app is not verified. |
| `redirect_uri` error during `auth` | The redirect URL in the Auth tab must be exactly `http://localhost:8765/callback`. |
| `426` when posting | LinkedIn retired the API version. Set `LINKEDIN_API_VERSION=YYYYMM` in `.env`, or `version` under `[api]`, to a current month. |
| "no permission to read the queue folder" | A scheduled job on macOS may not look in `~/Desktop` or `~/Documents`. Give the Python behind `linkedin-publisher` Full Disk Access, or move the queue. |
| `preflight: REFUSED` | Something in the text is still unsafe. Run `check` to see what. |
| "a receipt shows this was already posted" | The post is live. The file stayed behind. Move it by hand. |
| "an earlier attempt may have gone through" | LinkedIn's answer was unclear. Look at your profile. If the post is not there, run the `--retry` command the message shows. If it is there, move the file to `published/`. |
| "a claim for this post exists" | Another run is sending it, or an earlier run ended without an outcome. Look at your profile. If the post is not there, run the `--retry` command the message shows. |
| "claimed but no outcome" | A run took the post and never said how it ended. Same as above: look at LinkedIn first. |
| "Another run holds the write lock" | `publish` waited 300 seconds for a run that was writing to LinkedIn and sent nothing (exit 1). `comment` answers `busy` with exit 6. Look at who is running (`cat .publisher.lock` shows the pid), then run it again. |
| "needs approval" | Read the post, then run `linkedin-publisher approve --file <post> --by "Your Name"`. |
| "approval belongs to a different version" | The text, alt text, title or media changed after the approval. Read it again and approve again. |
| "check failed" | An address a post names did not answer 200, or lacks its required text. The post is not sent. The next run asks again within the 90 minutes. Fix the site or the `checks` lines. |
| "number not updated" | `measure` could not get a number. The post goes out with the number it has. The message says why: exit code, timeout, no match, or a pattern that matches twice. |
| "measure line does not match" | `measure_line` has to match the post text exactly once. Correct the sentence or the template, then approve again. |
| `precheck` exits 3 | Something would stop a post. The output and the notification say which post and what is missing. |
| "The notification hook failed" | Your `[notify] command` failed or hung. The log has the exit code or the error. The run itself went on. |
| GitHub Actions: "The job was not started because recent account payments have failed or your spending limit needs to be increased" | Actions in private repositories are blocked on your GitHub account. Nothing is posted until you fix it under *Settings, Billing and plans*. The run is red, so you will see it. |

The files in `.receipts/` are a plain log of every attempt, one JSON line each. Besides the outcomes
(`attempt`, `placed`, `uncertain`, `failed`, `preflight-rejected`, `move-failed`) they hold notes that
tell a person something once: `stranded`, `approval-missing`, `approval-mismatch`,
`claim-unresolved`, `measure-failed`, `check-failed`, `page-problem` and `precheck`. `measured` is a
note too: it records a changed number. A note never counts as an outcome. The first comment and
`comment` write stages of their own, starting with `comment-` (see *First comment* and *Comment from a
link*). `.receipts/claims/` holds the claims.

## Development

```bash
git clone https://github.com/Vinix24/linkedin-publisher && cd linkedin-publisher
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
```

The tests cover the parts that can go wrong without anyone noticing: frontmatter parsing,
escaping, slots, receipts, claims and the write lock (including separate processes that start at the same moment, and a holder that is killed),
approvals, the measured number, the checks against a local web server, the precheck, moving files,
the schedule files, the generated workflows and the `.gitignore` that `init` writes. The calls to LinkedIn
itself are not unit tested. `status --online` is the safe way to check them.

A test run cannot post. `publish`, `place_comment`, `place_reply`, `read_comments` and the `dma` downloads refuse while
pytest runs, and every request to a host other than this machine fails the test.

## License

MIT
