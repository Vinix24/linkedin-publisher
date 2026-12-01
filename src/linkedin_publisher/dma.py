"""Download your own LinkedIn data through the Member Data Portability API (DMA).

Two readers: a snapshot of chosen domains (``memberSnapshotData``) and the change log of the last 28 days
(``memberChangeLogs``). Both only read from LinkedIn and write local files. Nothing is sent on, and nothing
of what was downloaded is shown: the output of these functions, the logs and the manifest carry counts,
keys, times and stop reasons, never the content of a row.

A run writes into ``<run-id>.partial``. Only a run that read every page of every domain is renamed to
``<run-id>``. A reader never opens a ``.partial`` folder."""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
from typing import Any, Callable

import requests

from . import api
from .config import Config

API_BASE = "https://api.linkedin.com/rest"
API_VERSION = "202312"
MAX_PAGES = 5000
TIMEOUT = 60
DEFAULT_OUT = "dma-data"

END = "end_of_pages"
NO_DATA = "no_data_yet"          # HTTP 404 "No data found": LinkedIn has not processed it yet
DATE_FORMATS = ("%Y/%m/%d %H:%M:%S UTC", "%Y-%m-%d %H:%M:%S UTC", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S",
                "%Y/%m/%d", "%Y-%m-%d", "%m/%d/%y, %I:%M %p")

Log = Callable[[str], None]


def headers(tokens: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['access_token']}", "Linkedin-Version": API_VERSION,
            "X-Restli-Protocol-Version": "2.0.0"}


def check_domains(cfg: Config, domains: list[str]) -> None:
    """A domain that [portability].domains does not name is refused before anything is sent."""
    if not cfg.portability_domains:
        raise api.PublisherError("No domains are allowed. Add domains = [...] to [portability] in the config "
                                 "file. See README, 'Download your own LinkedIn data'.")
    if not domains:
        raise api.PublisherError("Name at least one domain with --domain.")
    for domain in domains:
        if domain not in cfg.portability_domains:
            raise api.PublisherError(f"Domain {domain} is not in [portability].domains. Nothing was fetched.")


def parse_date(value: Any) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    for fmt in DATE_FORMATS:
        try:
            return dt.datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return dt.datetime.fromisoformat(text).replace(tzinfo=None)
    except ValueError:
        return None


class DateRange:
    """The oldest and newest value of a date field, kept as LinkedIn wrote it."""

    def __init__(self) -> None:
        self.lo: tuple[dt.datetime, str] | None = None
        self.hi: tuple[dt.datetime, str] | None = None

    def add(self, row: Any) -> None:
        if not isinstance(row, dict):
            return
        for key, value in row.items():
            if key.casefold() != "date":
                continue
            when = parse_date(value)
            if when is None:
                continue
            if self.lo is None or when < self.lo[0]:
                self.lo = (when, value)
            if self.hi is None or when > self.hi[0]:
                self.hi = (when, value)

    def as_dict(self) -> dict[str, str]:
        return {"oldest": self.lo[1], "newest": self.hi[1]} if self.lo and self.hi else {}


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def new_run(out: Path) -> tuple[str, Path]:
    """A run id that is free as a final folder and as a .partial folder."""
    out.mkdir(parents=True, exist_ok=True)
    base = now_utc().strftime("%Y%m%dT%H%M%SZ")
    run_id, n = base, 1
    while (out / run_id).exists() or (out / f"{run_id}.partial").exists():
        n += 1
        run_id = f"{base}-{n}"
    partial = out / f"{run_id}.partial"
    partial.mkdir()
    return run_id, partial


def finish(out: Path, run_id: str, partial: Path, manifest: dict[str, Any], complete: bool) -> Path:
    manifest["complete"] = complete
    manifest["finished"] = now_utc().isoformat(timespec="seconds")
    (partial / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    if not complete:
        return partial
    final = out / run_id
    os.rename(partial, final)
    return final


def get_json(url: str, tokens: dict[str, Any], params: dict[str, Any]) -> tuple[Any, str | None]:
    """One GET. Returns (body, None) on 200, or (None, stop reason) otherwise. No body text is kept."""
    try:
        resp = requests.get(url, headers=headers(tokens), params=params, timeout=TIMEOUT)
    except requests.RequestException:
        return None, "network_error"
    if resp.status_code == 404:
        return None, NO_DATA
    if resp.status_code != 200:
        return None, f"http_{resp.status_code}"
    try:
        body = resp.json()
    except ValueError:
        return None, "unreadable_answer"
    return (body, None) if isinstance(body, dict) else (None, "unreadable_answer")


def next_start(body: dict[str, Any], last_start: int) -> int | None:
    """The start of the next page, or None at the last page. Taken from paging.start + paging.count when
    paging.links has a rel=next. The link itself is never followed: the host stays the one this tool knows."""
    paging = body.get("paging")
    if not isinstance(paging, dict):
        return None
    links = paging.get("links")
    if not isinstance(links, list) or not any(isinstance(link, dict) and link.get("rel") == "next"
                                              for link in links):
        return None
    start, count = paging.get("start", last_start), paging.get("count")
    if not isinstance(start, int) or not isinstance(count, int) or count < 1:
        return -1
    return start + count


def snapshot(cfg: Config, tokens: dict[str, Any], domains: list[str], out: Path,
             log: Log = print) -> tuple[Path, bool]:
    """Download the chosen domains. Returns the folder and whether the run is complete."""
    api.refuse_in_a_test_run()
    check_domains(cfg, domains)
    run_id, partial = new_run(out)
    manifest: dict[str, Any] = {"run_id": run_id, "kind": "snapshot",
                                "started": now_utc().isoformat(timespec="seconds"), "domains": {}}
    complete, stopped = True, False
    for domain in dict.fromkeys(domains):
        if stopped:
            manifest["domains"][domain] = {"rows": 0, "pages": 0, "stop": "not_started"}
            complete = False
            continue
        entry = {"rows": 0, "pages": 0, "stop": END}
        dates = DateRange()
        start, seen_starts = 0, set()
        with (partial / f"{domain}.jsonl").open("w", encoding="utf-8") as fh:
            for _page in range(MAX_PAGES):
                body, stop = get_json(f"{API_BASE}/memberSnapshotData", tokens,
                                      {"q": "criteria", "domain": domain, "start": start})
                if stop:
                    entry["stop"] = stop
                    break
                entry["pages"] += 1
                for element in body.get("elements") or []:
                    for row in (element.get("snapshotData") or []) if isinstance(element, dict) else []:
                        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                        entry["rows"] += 1
                        dates.add(row)
                seen_starts.add(start)
                following = next_start(body, start)
                if following is None:
                    break
                if following in seen_starts or following < 0:
                    entry["stop"] = "paging_stuck"
                    break
                start = following
            else:
                entry["stop"] = "page_limit"
        entry.update(dates.as_dict())
        manifest["domains"][domain] = entry
        if entry["stop"] != END:
            complete = False
            stopped = stopped or entry["stop"] not in (NO_DATA,)
        log(f"{domain}: {entry['rows']} rows, {entry['pages']} pages, {entry['stop']}")
    folder = finish(out, run_id, partial, manifest, complete)
    return folder, complete


def changelog(cfg: Config, tokens: dict[str, Any], out: Path, since: int | None = None,
              log: Log = print) -> tuple[Path, bool]:
    """Download the change log. LinkedIn keeps 28 days, so fetch with overlap and de-duplicate on the event id."""
    api.refuse_in_a_test_run()
    run_id, partial = new_run(out)
    manifest: dict[str, Any] = {"run_id": run_id, "kind": "changelog",
                                "started": now_utc().isoformat(timespec="seconds"), "since": since}
    seen_ids: set[Any] = set()
    entry: dict[str, Any] = {"events": 0, "duplicates_dropped": 0, "pages": 0, "stop": END}
    by_kind: dict[str, int] = {}
    start, seen_starts = 0, set()
    with (partial / "changelog.jsonl").open("w", encoding="utf-8") as fh:
        for _page in range(MAX_PAGES):
            params: dict[str, Any] = {"q": "memberAndApplication", "count": 50, "start": start}
            if since is not None:
                params["startTime"] = since
            body, stop = get_json(f"{API_BASE}/memberChangeLogs", tokens, params)
            if stop:
                entry["stop"] = stop
                break
            entry["pages"] += 1
            for event in body.get("elements") or []:
                if not isinstance(event, dict):
                    continue
                event_id = event.get("id")
                if event_id is not None:
                    if event_id in seen_ids:
                        entry["duplicates_dropped"] += 1
                        continue
                    seen_ids.add(event_id)
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")
                entry["events"] += 1
                kind = f"{event.get('resourceName', 'unknown')}/{event.get('method', 'unknown')}"
                by_kind[kind] = by_kind.get(kind, 0) + 1
            seen_starts.add(start)
            following = next_start(body, start)
            if following is None:
                break
            if following in seen_starts or following < 0:
                entry["stop"] = "paging_stuck"
                break
            start = following
        else:
            entry["stop"] = "page_limit"
    manifest["changelog"] = entry
    manifest["by_resource_and_method"] = dict(sorted(by_kind.items()))
    log(f"changelog: {entry['events']} events, {entry['pages']} pages, {entry['stop']}")
    complete = entry["stop"] == END
    return finish(out, run_id, partial, manifest, complete), complete
