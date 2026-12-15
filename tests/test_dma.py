"""Download your own data (Member Data Portability API) against a stand-in on this machine. All data is made up."""
import http.server
import json
import subprocess
import threading
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from linkedin_publisher import api, cli, dma
from linkedin_publisher.config import PORTABILITY_SCOPE, ConfigError, load_config

from conftest import Setup

# Made-up content. Nothing of this may ever show up in output, logs or manifests.
SECRETS = ["Zorana Fakename", "Lunch on Thursday, bring the quarterly spreadsheet", "Quibble Testerson",
           "The invoice for the purple elephant is due"]
ROWS = [{"FROM": "Zorana Fakename", "CONTENT": SECRETS[1], "DATE": "2026/05/03 09:00:00 UTC"},
        {"FROM": "Quibble Testerson", "CONTENT": SECRETS[3], "DATE": "2025/01/15 18:30:00 UTC"},
        {"FROM": "Zorana Fakename", "CONTENT": "second note", "Date": "2026/06/09 12:00:00 UTC"},
        {"FROM": "Quibble Testerson", "CONTENT": "third note"},
        {"FROM": "Zorana Fakename", "CONTENT": "fourth note", "DATE": "2024/11/02 08:00:00 UTC"}]
CONFIG = '\n[portability]\ndomains = ["INBOX", "CONNECTIONS"]\n'
ENV = "LINKEDIN_PORTABILITY_CLIENT_ID=p-id\nLINKEDIN_PORTABILITY_CLIENT_SECRET=p-secret\n"
TOKENS = {"access_token": "tok", "access_expires_at": "2999-01-01T00:00:00", "app": "portability"}


class Standin:
    """LinkedIn on 127.0.0.1. `script` maps (path, domain) to a function of the query that returns (status, body)."""

    def __init__(self):
        self.script = {}
        self.requests = []
        standin = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                url = urllib.parse.urlparse(self.path)
                query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
                standin.requests.append({"path": url.path, "query": query, "headers": dict(self.headers)})
                reply = standin.script.get((url.path, query.get("domain")))
                status, body = reply(query) if reply else (404, {"message": "No data found"})
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.server.server_port}/rest"


NO_DATA = {"message": "No data found for this memberId"}
# The answer LinkedIn gave after the last INBOX page (measured 2026-12-01): the same end, a longer message.
NO_DATA_DOMAIN = {"status": 404, "code": "", "message": "No data found for this domain and memberId."}


def pages(rows, size=2, links="more"):
    """A snapshot answer that hands out `rows` in pages of `size`. As in LinkedIn's documentation, `start` is
    a page number: the next link of page 0 says start=1. After the last page LinkedIn answers 404 "No data
    found". `links` is "more" (a next link while pages remain), "never" (offline processing left it out)."""
    def reply(query):
        page = int(query["start"])
        chunk = rows[page * size:(page + 1) * size]
        if not chunk:
            return 404, NO_DATA
        paging = {"start": page, "count": size, "total": len(rows), "links": []}
        if links == "more" and (page + 1) * size < len(rows):
            paging["links"].append({"rel": "next", "href": f"/rest/memberSnapshotData?q=criteria&start={page + 1}"})
        return 200, {"elements": [{"snapshotDomain": "X", "snapshotData": chunk}], "paging": paging}
    return reply


@pytest.fixture
def standin(monkeypatch):
    server = Standin()
    monkeypatch.setattr(dma, "API_BASE", server.base)
    return server


@pytest.fixture
def portable(tmp_path, monkeypatch, standin, allow_linkedin_send_under_test):
    s = Setup(tmp_path, extra_toml=CONFIG, hook=False)
    s.cfg.env_file.write_text(ENV)
    s.cfg.portability_tokens_file.write_text(json.dumps(TOKENS))
    s.out = tmp_path / "out"
    return s


SNAP = "/rest/memberSnapshotData"
LOG = "/rest/memberChangeLogs"


def snapshot_run(s, *domains):
    args = []
    for d in domains:
        args += ["--domain", d]
    return s.run("dma", "snapshot", *args, "--out", str(s.out))


def run_folders(out):
    return sorted(p.name for p in out.iterdir())


# ------------------------------------------------------------------ snapshot

def test_a_complete_run_pages_through_and_is_renamed(portable, standin, capsys):
    standin.script[(SNAP, "INBOX")] = pages(ROWS)
    assert snapshot_run(portable, "INBOX") == 0
    (folder,) = run_folders(portable.out)
    assert not folder.endswith(".partial")
    lines = (portable.out / folder / "INBOX.jsonl").read_text().splitlines()
    assert [json.loads(line) for line in lines] == ROWS
    manifest = json.loads((portable.out / folder / "manifest.json").read_text())
    inbox = manifest["domains"]["INBOX"]
    assert manifest["complete"] is True and manifest["run_id"] == folder
    assert (inbox["rows"], inbox["pages"], inbox["stop"]) == (5, 3, "end_of_pages")
    assert inbox["oldest"] == "2024/11/02 08:00:00 UTC" and inbox["newest"] == "2026/06/09 12:00:00 UTC"
    assert [r["query"]["start"] for r in standin.requests] == ["0", "1", "2", "3"]
    first = standin.requests[0]
    assert first["query"]["q"] == "criteria" and first["query"]["domain"] == "INBOX"
    assert first["headers"]["Linkedin-Version"] == "202312" and first["headers"]["X-Restli-Protocol-Version"] == "2.0.0"
    assert first["headers"]["Authorization"] == "Bearer tok"


def test_an_incomplete_run_stays_partial_and_exits_non_zero(portable, standin):
    standin.script[(SNAP, "INBOX")] = pages(ROWS)           # CONNECTIONS has no script: 404
    assert snapshot_run(portable, "INBOX", "CONNECTIONS") == 3
    (folder,) = run_folders(portable.out)
    assert folder.endswith(".partial")
    manifest = json.loads((portable.out / folder / "manifest.json").read_text())
    assert manifest["domains"]["CONNECTIONS"]["stop"] == "no_data_yet" and manifest["complete"] is False
    assert manifest["domains"]["INBOX"]["stop"] == "end_of_pages"


def test_a_429_stops_the_run_and_asks_for_nothing_more(portable, standin):
    standin.script[(SNAP, "INBOX")] = lambda q: (429, {"message": "slow down"})
    standin.script[(SNAP, "CONNECTIONS")] = pages(ROWS)
    assert snapshot_run(portable, "INBOX", "CONNECTIONS") == 3
    assert [r["query"]["domain"] for r in standin.requests] == ["INBOX"]
    (folder,) = run_folders(portable.out)
    domains = json.loads((portable.out / folder / "manifest.json").read_text())["domains"]
    assert domains["INBOX"]["stop"] == "http_429" and domains["CONNECTIONS"]["stop"] == "not_started"


def test_a_domain_outside_the_allowlist_is_refused_before_any_call(portable, standin):
    assert snapshot_run(portable, "INBOX", "INVOICES") == 1
    assert standin.requests == [] and not portable.out.exists()


def test_without_domains_in_the_config_nothing_is_fetched(tmp_path, standin, allow_linkedin_send_under_test):
    s = Setup(tmp_path, extra_toml="\n[portability]\n", hook=False)
    assert s.run("dma", "snapshot", "--domain", "INBOX", "--out", str(tmp_path / "o")) == 1
    assert standin.requests == []


def test_output_logs_and_manifest_carry_no_content(portable, standin, capsys):
    standin.script[(SNAP, "INBOX")] = pages(ROWS)
    assert snapshot_run(portable, "INBOX") == 0
    shown = capsys.readouterr()
    manifest = (portable.out / run_folders(portable.out)[0] / "manifest.json").read_text()
    log = portable.cfg.log_file.read_text() if portable.cfg.log_file.exists() else ""
    for secret in SECRETS:
        for text in (shown.out, shown.err, manifest, log):
            assert secret not in text
    assert "INBOX: 5 rows, 3 pages, end_of_pages" in shown.out


def test_a_next_link_that_does_not_advance_stops_with_a_reason(portable, standin):
    standin.script[(SNAP, "INBOX")] = lambda q: (200, {"elements": [], "paging": {
        "start": 0, "count": 2, "links": [{"rel": "next", "href": "/rest/memberSnapshotData?start=0"}]}})
    assert snapshot_run(portable, "INBOX") == 3
    (folder,) = run_folders(portable.out)
    assert json.loads((portable.out / folder / "manifest.json").read_text())["domains"]["INBOX"]["stop"] == "paging_stuck"


# ------------------------------------------------------------------ changelog

def events(*ids):
    return [{"id": i, "resourceName": "messages" if i % 2 else "ugcPosts", "method": "CREATE",
             "activity": {"message": SECRETS[1]}} for i in ids]


def test_changelog_drops_duplicates_and_passes_since(portable, standin, capsys):
    batches = {"0": (events(1, 2, 3), 50, 3), "3": (events(3, 4, 4), 50, 3)}

    def reply(query):
        chunk, count, step = batches[query["start"]]
        links = [{"rel": "next", "href": "x"}] if query["start"] == "0" else []
        return 200, {"elements": chunk, "paging": {"start": int(query["start"]), "count": step, "links": links}}

    standin.script[(LOG, None)] = reply
    assert portable.run("dma", "changelog", "--since", "1700000000000", "--out", str(portable.out)) == 0
    (folder,) = run_folders(portable.out)
    written = [json.loads(line) for line in (portable.out / folder / "changelog.jsonl").read_text().splitlines()]
    assert [e["id"] for e in written] == [1, 2, 3, 4]
    manifest = json.loads((portable.out / folder / "manifest.json").read_text())
    assert manifest["changelog"]["events"] == 4 and manifest["changelog"]["duplicates_dropped"] == 2
    assert manifest["by_resource_and_method"] == {"messages/CREATE": 2, "ugcPosts/CREATE": 2}
    assert all(r["query"]["startTime"] == "1700000000000" and r["query"]["count"] == "50"
               and r["query"]["q"] == "memberAndApplication" for r in standin.requests)
    assert SECRETS[1] not in capsys.readouterr().out and SECRETS[1] not in json.dumps(manifest)


def test_changelog_without_since_sends_no_start_time_and_an_error_stays_partial(portable, standin):
    standin.script[(LOG, None)] = lambda q: (500, {})
    assert portable.run("dma", "changelog", "--out", str(portable.out)) == 3
    assert "startTime" not in standin.requests[0]["query"]
    (folder,) = run_folders(portable.out)
    assert folder.endswith(".partial")


# ------------------------------------------------------------------ the app: auth, refresh, config

class Reply:
    def __init__(self, status, body):
        self.status_code, self.text, self._body = status, json.dumps(body), body

    def json(self):
        return self._body


def test_portability_config_defaults_and_checks(tmp_path):
    s = Setup(tmp_path, extra_toml=CONFIG, hook=False)
    assert s.cfg.portability_tokens_file == (tmp_path / ".linkedin-portability-tokens.json").resolve()
    assert s.cfg.portability_domains == ("INBOX", "CONNECTIONS") and s.cfg.portability_scopes == PORTABILITY_SCOPE
    assert PORTABILITY_SCOPE == "r_dma_portability_self_serve"
    for bad in ('domains = "INBOX"', 'domains = ["inbox"]', 'scopes = ""'):
        (tmp_path / "bad.toml").write_text(f"[portability]\n{bad}\n")
        with pytest.raises(ConfigError):
            load_config(str(tmp_path / "bad.toml"))


def test_without_a_portability_section_the_app_is_not_configured(setup):
    with pytest.raises(api.PublisherError, match=r"\[portability\]"):
        api.read_tokens(setup.cfg, "portability")


def test_portability_credentials_never_use_the_other_keys(tmp_path, monkeypatch):
    s = Setup(tmp_path, extra_toml=CONFIG, hook=False)
    s.cfg.env_file.write_text("LINKEDIN_CLIENT_ID=m\nLINKEDIN_CLIENT_SECRET=m\n"
                              "LINKEDIN_COMMUNITY_CLIENT_ID=c\nLINKEDIN_COMMUNITY_CLIENT_SECRET=c\n")
    with pytest.raises(api.PublisherError, match="LINKEDIN_PORTABILITY_CLIENT_ID"):
        api.load_credentials(s.cfg, "portability")
    s.cfg.env_file.write_text(ENV)
    assert api.client_pair(api.load_credentials(s.cfg, "portability"), "portability") == ("p-id", "p-secret")
    with pytest.raises(api.PublisherError, match="LINKEDIN_CLIENT_ID"):
        api.load_credentials(s.cfg)


def test_authorize_portability_asks_for_its_scope_and_calls_no_profile(tmp_path, monkeypatch):
    s = Setup(tmp_path, extra_toml=CONFIG, hook=False)
    s.cfg.env_file.write_text(ENV)
    seen = {"urls": [], "posts": []}

    def open_url(url):
        seen["urls"].append(url)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        threading.Thread(target=lambda: urllib.request.urlopen(
            f"{query['redirect_uri'][0]}?code=abc&state={query['state'][0]}"), daemon=True).start()

    def post(url, data=None, **_):
        seen["posts"].append(data)
        return Reply(200, {"access_token": "tok", "expires_in": 5184000, "refresh_token": "r"})

    monkeypatch.setattr(api.webbrowser, "open", open_url)
    monkeypatch.setattr(api.requests, "post", post)
    monkeypatch.setattr(api.requests, "get", lambda *a, **k: pytest.fail("no profile call for this app"))
    api.authorize(s.cfg, lambda _m: None, "portability")
    query = urllib.parse.parse_qs(urllib.parse.urlparse(seen["urls"][0]).query)
    assert query["scope"] == [PORTABILITY_SCOPE] and query["client_id"] == ["p-id"]
    assert seen["posts"][0]["client_secret"] == "p-secret"
    assert api.read_tokens(s.cfg, "portability")["access_token"] == "tok" and not s.cfg.tokens_file.exists()


def test_refresh_portability_uses_only_its_credentials(tmp_path, monkeypatch):
    s = Setup(tmp_path, extra_toml=CONFIG, hook=False)
    s.cfg.env_file.write_text(ENV + "LINKEDIN_CLIENT_ID=m\nLINKEDIN_CLIENT_SECRET=m\n")
    s.cfg.portability_tokens_file.write_text(json.dumps(
        {"access_token": "old", "access_expires_at": "2000-01-01T00:00:00", "refresh_token": "r1",
         "app": "portability"}))
    posts = []
    monkeypatch.setattr(api.requests, "post", lambda url, data=None, **_: posts.append(data) or
                        Reply(200, {"access_token": "new", "expires_in": 100}))
    assert s.run("refresh", "--app", "portability") == 0
    assert posts[0]["client_id"] == "p-id" and posts[0]["client_secret"] == "p-secret"
    assert api.read_tokens(s.cfg, "portability")["access_token"] == "new"


def test_refresh_without_a_refresh_token_says_what_to_do(tmp_path, capsys):
    s = Setup(tmp_path, extra_toml=CONFIG, hook=False)
    s.cfg.env_file.write_text(ENV)
    s.cfg.portability_tokens_file.write_text(json.dumps(
        {"access_token": "old", "access_expires_at": "2000-01-01T00:00:00", "refresh_token": ""}))
    assert s.run("refresh", "--app", "portability") == 1
    assert "linkedin-publisher auth --app portability" in capsys.readouterr().err


def test_status_shows_the_portability_token_only_when_configured(tmp_path, capsys):
    s = Setup(tmp_path, extra_toml=CONFIG, hook=False)
    s.cfg.portability_tokens_file.write_text('{"access_expires_at": "2999-01-01T00:00:00"}')
    cli.cmd_status(s.cfg)
    assert "Portability access token valid" in capsys.readouterr().out


# ------------------------------------------------------------------ a test run cannot reach LinkedIn

def test_the_dma_functions_refuse_in_a_test_run_before_they_read_a_token(tmp_path, standin):
    s = Setup(tmp_path, extra_toml=CONFIG, hook=False)
    with pytest.raises(api.PublisherError, match="from a test run"):
        dma.snapshot(s.cfg, {}, ["INBOX"], tmp_path / "o")
    with pytest.raises(api.PublisherError, match="from a test run"):
        dma.changelog(s.cfg, {}, tmp_path / "o")
    assert standin.requests == [] and not (tmp_path / "o").exists()


def test_the_dma_commands_refuse_in_a_test_run(tmp_path, standin, capsys):
    s = Setup(tmp_path, extra_toml=CONFIG, hook=False)
    s.cfg.env_file.write_text(ENV)
    s.cfg.portability_tokens_file.write_text(json.dumps(TOKENS))
    assert s.run("dma", "snapshot", "--domain", "INBOX", "--out", str(tmp_path / "o")) == 1
    assert s.run("dma", "changelog", "--out", str(tmp_path / "o")) == 1
    assert "from a test run" in capsys.readouterr().err
    assert standin.requests == [] and not (tmp_path / "o").exists()


def test_even_with_the_refusal_lifted_the_real_address_stays_blocked(tmp_path, allow_linkedin_send_under_test):
    s = Setup(tmp_path, extra_toml=CONFIG, hook=False)
    with pytest.raises(AssertionError, match="only this machine"):
        dma.snapshot(s.cfg, TOKENS, ["INBOX"], tmp_path / "o")
    with pytest.raises(AssertionError, match="only this machine"):
        dma.changelog(s.cfg, TOKENS, tmp_path / "o")


# ------------------------------------------------------------------ the default output folder

def test_the_default_output_folder_is_ignored_by_git():
    root = Path(__file__).parents[1]
    assert f"{dma.DEFAULT_OUT}/" in (root / ".gitignore").read_text().splitlines()
    ignored = subprocess.run(["git", "check-ignore", "-q", f"{dma.DEFAULT_OUT}/20260101T000000Z/INBOX.jsonl"],
                             cwd=root).returncode
    assert ignored == 0


# ------------------------------------------------------------------ review findings of 0.11.0

def manifest_of(out, folder):
    return json.loads((out / folder / "manifest.json").read_text())


def read_rows(out, folder, domain="INBOX"):
    return [json.loads(line) for line in (out / folder / f"{domain}.jsonl").read_text().splitlines()]


# B1: start in a snapshot next link is a page number

def test_b1_eleven_pages_of_ten_are_all_read(portable, standin):
    rows = [{"row": n} for n in range(110)]
    standin.script[(SNAP, "INBOX")] = pages(rows, size=10)
    assert snapshot_run(portable, "INBOX") == 0
    (folder,) = run_folders(portable.out)
    assert read_rows(portable.out, folder) == rows
    assert [r["query"]["start"] for r in standin.requests] == [str(n) for n in range(12)]
    assert manifest_of(portable.out, folder)["domains"]["INBOX"]["pages"] == 11


def test_b1_the_start_comes_from_the_next_link_not_from_a_sum(portable, standin):
    def reply(query):
        page = int(query["start"])
        if page == 7:
            return 404, NO_DATA
        link = {"rel": "next", "href": "/rest/memberSnapshotData?q=criteria&domain=INBOX&start=" + str(page + 7)}
        return 200, {"elements": [{"snapshotData": [{"p": page}]}],
                     "paging": {"start": page, "count": 3, "links": [link]}}
    standin.script[(SNAP, "INBOX")] = reply
    assert snapshot_run(portable, "INBOX") == 0
    assert [r["query"]["start"] for r in standin.requests] == ["0", "7"]


@pytest.mark.parametrize("href", ["https://evil.example/rest/memberSnapshotData?start=1",
                                  "//evil.example/rest/memberSnapshotData?start=1",
                                  "/rest/memberSnapshotData?start=abc", "/rest/memberSnapshotData?start=-1",
                                  "/rest/memberSnapshotData", "x"])
def test_b1_a_next_link_off_the_api_host_or_without_a_page_number_is_not_followed(portable, standin, href):
    standin.script[(SNAP, "INBOX")] = lambda q: (200, {"elements": [{"snapshotData": [{"a": 1}]}], "paging": {
        "start": 0, "count": 1, "links": [{"rel": "next", "href": href}]}})
    assert snapshot_run(portable, "INBOX") == 3
    (folder,) = run_folders(portable.out)
    assert folder.endswith(".partial")
    assert manifest_of(portable.out, folder)["domains"]["INBOX"]["stop"] == "bad_next_link"
    assert len(standin.requests) == 1


# B2: the stop condition of a snapshot

def test_b2_a_404_no_data_after_read_pages_is_the_end_and_complete(portable, standin):
    rows = [{"row": n} for n in range(3)]
    standin.script[(SNAP, "INBOX")] = pages(rows, size=3, links="never")
    assert snapshot_run(portable, "INBOX") == 0
    (folder,) = run_folders(portable.out)
    assert not folder.endswith(".partial")
    inbox = manifest_of(portable.out, folder)["domains"]["INBOX"]
    assert (inbox["rows"], inbox["pages"], inbox["stop"]) == (3, 1, "end_of_pages")
    assert [r["query"]["start"] for r in standin.requests] == ["0", "1"]


def test_b2_a_missing_next_link_does_not_end_the_read_before_the_no_data_answer(portable, standin):
    rows = [{"row": n} for n in range(5)]
    standin.script[(SNAP, "INBOX")] = pages(rows, size=2, links="never")
    assert snapshot_run(portable, "INBOX") == 0
    (folder,) = run_folders(portable.out)
    assert read_rows(portable.out, folder) == rows
    assert [r["query"]["start"] for r in standin.requests] == ["0", "1", "2", "3"]


def test_b2_a_404_on_the_first_page_is_a_domain_not_prepared_yet(portable, standin):
    standin.script[(SNAP, "INBOX")] = lambda q: (404, NO_DATA)
    assert snapshot_run(portable, "INBOX") == 3
    (folder,) = run_folders(portable.out)
    assert folder.endswith(".partial")
    assert manifest_of(portable.out, folder)["domains"]["INBOX"]["stop"] == "no_data_yet"


def test_b2_the_domain_specific_no_data_answer_after_read_pages_is_the_end_and_complete(portable, standin):
    good = pages([{"row": n} for n in range(4)], size=2)
    standin.script[(SNAP, "INBOX")] = lambda q: good(q) if int(q["start"]) < 2 else (404, NO_DATA_DOMAIN)
    assert snapshot_run(portable, "INBOX") == 0
    (folder,) = run_folders(portable.out)
    assert not folder.endswith(".partial")
    inbox = manifest_of(portable.out, folder)["domains"]["INBOX"]
    assert (inbox["rows"], inbox["pages"], inbox["stop"]) == (4, 2, "end_of_pages")
    assert manifest_of(portable.out, folder)["complete"] is True


def test_b2_the_domain_specific_no_data_answer_on_the_first_page_is_not_prepared_yet(portable, standin):
    standin.script[(SNAP, "INBOX")] = lambda q: (404, NO_DATA_DOMAIN)
    assert snapshot_run(portable, "INBOX") == 3
    (folder,) = run_folders(portable.out)
    assert folder.endswith(".partial")
    assert manifest_of(portable.out, folder)["domains"]["INBOX"]["stop"] == "no_data_yet"


def test_b2_any_other_404_after_read_pages_is_an_error(portable, standin):
    good = pages([{"row": n} for n in range(4)], size=2)

    def reply(query):
        return good(query) if query["start"] == "0" else (404, {"message": "Resource not found"})
    standin.script[(SNAP, "INBOX")] = reply
    assert snapshot_run(portable, "INBOX") == 3
    (folder,) = run_folders(portable.out)
    assert folder.endswith(".partial")
    assert manifest_of(portable.out, folder)["domains"]["INBOX"]["stop"] == "http_404"


# B5: a readable page has its containers, and every element has its type

BROKEN = [{}, {"elements": None}, {"elements": {}}, {"elements": ["text"]}, {"elements": [{}]},
          {"elements": [{"snapshotData": None}]}, {"elements": [{"snapshotData": {"a": 1}}]},
          {"elements": [{"snapshotData": ["text"]}]}, []]


@pytest.mark.parametrize("body", BROKEN, ids=range(len(BROKEN)))
def test_b5_an_unreadable_snapshot_page_stays_partial(portable, standin, body):
    standin.script[(SNAP, "INBOX")] = lambda q: (200, body)
    assert snapshot_run(portable, "INBOX") == 3
    (folder,) = run_folders(portable.out)
    assert folder.endswith(".partial")
    manifest = manifest_of(portable.out, folder)
    assert manifest["complete"] is False and manifest["domains"]["INBOX"]["stop"] == "unreadable_answer"


@pytest.mark.parametrize("body", [{}, {"elements": None}, {"elements": ["text"]}, {"elements": [1]}, []],
                         ids=range(5))
def test_b5_an_unreadable_changelog_page_stays_partial(portable, standin, body):
    standin.script[(LOG, None)] = lambda q: (200, body)
    assert portable.run("dma", "changelog", "--out", str(portable.out)) == 3
    (folder,) = run_folders(portable.out)
    assert folder.endswith(".partial")
    assert manifest_of(portable.out, folder)["changelog"]["stop"] == "unreadable_answer"


def test_b5_a_valid_empty_page_is_not_an_error(portable, standin):
    first = lambda q: (200, {"elements": [], "paging": {"start": 0, "count": 10, "links": []}}) \
        if q["start"] == "0" else (404, NO_DATA)
    standin.script[(SNAP, "INBOX")] = first
    assert snapshot_run(portable, "INBOX") == 0
    (folder,) = run_folders(portable.out)
    assert not folder.endswith(".partial") and manifest_of(portable.out, folder)["domains"]["INBOX"]["rows"] == 0
    standin.script[(LOG, None)] = lambda q: (200, {"elements": [], "paging": {"start": 0, "count": 50, "links": []}})
    assert portable.run("dma", "changelog", "--out", str(portable.out)) == 0


def test_b5_an_unreadable_page_writes_nothing_from_that_page(portable, standin):
    standin.script[(SNAP, "INBOX")] = lambda q: (200, {"elements": [{"snapshotData": [{"a": 1}, "text"]}]})
    assert snapshot_run(portable, "INBOX") == 3
    (folder,) = run_folders(portable.out)
    assert (portable.out / folder / "INBOX.jsonl").read_text() == ""


# B3: an OAuth error never shows what the server sent back

CANARY = "canary-token-value-9f3a"
OAUTH_ERROR = {"error": "invalid_grant", "error_description": f"refresh token {CANARY} is expired"}
ALL_ENV = (ENV + "LINKEDIN_CLIENT_ID=m\nLINKEDIN_CLIENT_SECRET=m\n"
           "LINKEDIN_COMMUNITY_CLIENT_ID=c\nLINKEDIN_COMMUNITY_CLIENT_SECRET=c\n")
EXPIRED = {"access_token": "old", "access_expires_at": "2000-01-01T00:00:00", "refresh_token": CANARY}


@pytest.fixture
def three_apps(tmp_path):
    s = Setup(tmp_path, extra_toml=CONFIG + "\n[community]\n", hook=False)
    s.cfg.env_file.write_text(ALL_ENV)
    return s


def tokens_file_of(cfg, app):
    return {"main": cfg.tokens_file, "community": cfg.community_tokens_file,
            "portability": cfg.portability_tokens_file}[app]


@pytest.mark.parametrize("app", ["main", "community", "portability"])
def test_b3_a_refresh_failure_shows_a_fixed_message_only(three_apps, monkeypatch, capsys, app):
    s = three_apps
    tokens_file_of(s.cfg, app).write_text(json.dumps({**EXPIRED, "app": app}))
    monkeypatch.setattr(api.requests, "post", lambda url, data=None, **_: Reply(400, OAUTH_ERROR))
    assert s.run("refresh", "--app", app) == 1
    shown = capsys.readouterr()
    assert CANARY not in shown.out + shown.err and "expired" not in shown.out + shown.err
    assert "HTTP 400" in shown.err and api.auth_command(app) in shown.err
    assert CANARY not in (s.cfg.log_file.read_text() if s.cfg.log_file.exists() else "")


def test_b3_the_automatic_refresh_of_a_download_shows_a_fixed_message_only(portable, standin, monkeypatch, capsys):
    portable.cfg.portability_tokens_file.write_text(json.dumps({**EXPIRED, "app": "portability"}))
    monkeypatch.setattr(api.requests, "post", lambda url, data=None, **_: Reply(401, OAUTH_ERROR))
    assert portable.run("dma", "changelog", "--out", str(portable.out)) == 1
    shown = capsys.readouterr()
    assert CANARY not in shown.out + shown.err
    assert "HTTP 401" in shown.err and "auth --app portability" in shown.err
    assert standin.requests == []


@pytest.mark.parametrize("app", ["main", "community", "portability"])
def test_b3_a_failed_token_exchange_shows_a_fixed_message_only(three_apps, monkeypatch, capsys, app):
    def open_url(url):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        threading.Thread(target=lambda: urllib.request.urlopen(
            f"{query['redirect_uri'][0]}?code=abc&state={query['state'][0]}"), daemon=True).start()

    monkeypatch.setattr(api.webbrowser, "open", open_url)
    monkeypatch.setattr(api.requests, "post", lambda url, data=None, **_: Reply(400, OAUTH_ERROR))
    assert three_apps.run("auth", "--app", app) == 1
    shown = capsys.readouterr()
    assert CANARY not in shown.out + shown.err
    assert "HTTP 400" in shown.err and api.auth_command(app) in shown.err


def test_b3_an_error_in_the_sign_in_callback_shows_a_fixed_message_only(three_apps, monkeypatch, capsys):
    def open_url(url):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        threading.Thread(target=lambda: urllib.request.urlopen(
            f"{query['redirect_uri'][0]}?error=access_denied&state={query['state'][0]}"
            f"&error_description={CANARY}"), daemon=True).start()

    monkeypatch.setattr(api.webbrowser, "open", open_url)
    assert three_apps.run("auth", "--app", "portability") == 1
    shown = capsys.readouterr()
    assert CANARY not in shown.out + shown.err and "auth --app portability" in shown.err


@pytest.mark.parametrize("app", ["main", "community"])
def test_b3_a_failed_identity_lookup_shows_a_fixed_message_only(three_apps, monkeypatch, capsys, app):
    def open_url(url):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        threading.Thread(target=lambda: urllib.request.urlopen(
            f"{query['redirect_uri'][0]}?code=abc&state={query['state'][0]}"), daemon=True).start()

    monkeypatch.setattr(api.webbrowser, "open", open_url)
    monkeypatch.setattr(api.requests, "post", lambda url, data=None, **_: Reply(200, {"access_token": "tok"}))
    monkeypatch.setattr(api.requests, "get", lambda *a, **k: Reply(401, OAUTH_ERROR))  # main: userinfo
    monkeypatch.setattr(api.requests.Session, "request", lambda *a, **k: Reply(401, OAUTH_ERROR))  # community: /v2/me
    assert three_apps.run("auth", "--app", app) == 1
    shown = capsys.readouterr()
    assert CANARY not in shown.out + shown.err and "HTTP 401" in shown.err


# B4: two apps never share a token file, and a token knows its app

@pytest.mark.parametrize("a,b", [("paths", "portability"), ("paths", "community"), ("community", "portability")])
def test_b4_the_same_token_file_for_two_apps_is_refused(tmp_path, a, b):
    tables = "".join(f'[{t}]\ntokens_file = "shared.json"\n' if t in (a, b) else f"[{t}]\n"
                     for t in ("paths", "community", "portability"))
    (tmp_path / "publisher.toml").write_text(tables, encoding="utf-8")
    with pytest.raises(ConfigError, match="same token file"):
        load_config(str(tmp_path / "publisher.toml"))


def test_b4_the_same_file_by_another_path_is_refused_too(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "publisher.toml").write_text(
        '[paths]\ntokens_file = "shared.json"\n[portability]\ndomains = ["INBOX"]\n'
        'tokens_file = "sub/../shared.json"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="same token file"):
        load_config(str(tmp_path / "publisher.toml"))


def test_b4_a_token_is_saved_with_its_app_and_refused_by_another(tmp_path):
    s = Setup(tmp_path, extra_toml=CONFIG + "\n[community]\n", hook=False)
    api.write_tokens(s.cfg, dict(TOKENS), "portability")
    assert json.loads(s.cfg.portability_tokens_file.read_text())["app"] == "portability"
    s.cfg.tokens_file.write_text(json.dumps({"access_token": "m", "app": "portability"}))
    with pytest.raises(api.PublisherError, match="portability app"):
        api.read_tokens(s.cfg)
    with pytest.raises(api.PublisherError, match="main app"):
        api.ensure_access_token(s.cfg, {}, {"access_token": "x", "app": "main",
                                            "access_expires_at": "2999-01-01T00:00:00"}, print, "portability")
    with pytest.raises(api.PublisherError, match="portability app"):
        api.write_tokens(s.cfg, {"access_token": "m"}, "main")
    assert json.loads(s.cfg.tokens_file.read_text())["access_token"] == "m"


def test_b4_a_token_of_another_app_never_reaches_the_download_endpoint(portable, standin, capsys):
    portable.cfg.portability_tokens_file.write_text(
        json.dumps({**TOKENS, "access_token": "publishing-token", "app": "main"}))
    assert snapshot_run(portable, "INBOX") == 1
    assert standin.requests == []
    assert "publishing-token" not in capsys.readouterr().err


# A1: the allowlist is for the snapshot only, and the documents say so

def test_a1_the_changelog_ignores_the_allowlist_and_the_readme_and_help_say_so(portable, standin, capsys):
    standin.script[(LOG, None)] = lambda q: (200, {"elements": events(2), "paging": {"start": 0, "count": 50, "links": []}})
    (portable.cfg.root / "publisher.toml").write_text(
        (portable.cfg.root / "publisher.toml").read_text().replace('domains = ["INBOX", "CONNECTIONS"]', "domains = []"))
    assert portable.run("dma", "changelog", "--out", str(portable.out)) == 0
    readme = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
    assert "It is for `dma snapshot` only" in readme
    with pytest.raises(SystemExit):
        cli.main(["dma", "--help"])
    assert "domains does not apply" in " ".join(capsys.readouterr().out.split())


# ------------------------------------------------------------------ round 2

def with_empty_middle(links):
    def reply(query):
        page = int(query["start"])
        if page > 2:
            return 404, NO_DATA
        rows = [] if page == 1 else [{"row": page}]
        paging = {"start": page, "count": 10, "links": [{"rel": "next", "href": f"?start={page + 1}"}] if links else []}
        return 200, {"elements": [{"snapshotData": rows}], "paging": paging}
    return reply


@pytest.mark.parametrize("links", [False, True])
def test_r2_b2_an_empty_middle_page_does_not_end_the_read(portable, standin, links):
    standin.script[(SNAP, "INBOX")] = with_empty_middle(links)
    assert snapshot_run(portable, "INBOX") == 0
    (folder,) = run_folders(portable.out)
    assert read_rows(portable.out, folder) == [{"row": 0}, {"row": 2}]
    assert [r["query"]["start"] for r in standin.requests] == ["0", "1", "2", "3"]


def test_r2_b2_an_endless_run_of_empty_pages_stops_at_the_page_limit(portable, standin, monkeypatch):
    monkeypatch.setattr(dma, "MAX_PAGES", 4)
    standin.script[(SNAP, "INBOX")] = lambda q: (200, {"elements": [{"snapshotData": []}]})
    assert snapshot_run(portable, "INBOX") == 3
    (folder,) = run_folders(portable.out)
    assert manifest_of(portable.out, folder)["domains"]["INBOX"]["stop"] == "page_limit"
    assert len(standin.requests) == 4


def test_r2_b2_another_404_on_the_first_page_is_http_404(portable, standin):
    standin.script[(SNAP, "INBOX")] = lambda q: (404, {"message": "Resource not found"})
    assert snapshot_run(portable, "INBOX") == 3
    (folder,) = run_folders(portable.out)
    assert manifest_of(portable.out, folder)["domains"]["INBOX"]["stop"] == "http_404"


@pytest.mark.parametrize("body", [
    {"message": "Resource not found", "help": "Completed snapshots return No data found for this memberId"},
    {"message": "No data found for routing configuration; snapshot lookup failed"},
    {"error": "No data found for this memberId"}, ["No data found for this memberId"]])
def test_r2_n1_only_the_real_no_data_answer_ends_a_run(portable, standin, body):
    good = pages([{"row": n} for n in range(4)], size=2)
    standin.script[(SNAP, "INBOX")] = lambda q: good(q) if q["start"] == "0" else (404, body)
    assert snapshot_run(portable, "INBOX") == 3
    (folder,) = run_folders(portable.out)
    assert folder.endswith(".partial")
    assert manifest_of(portable.out, folder)["domains"]["INBOX"]["stop"] == "http_404"


@pytest.mark.parametrize("message", ["No data found for this memberId", "No data found", "no data found for this memberid."])
def test_r2_n1_the_documented_no_data_answers_still_end_a_run(portable, standin, message):
    good = pages([{"row": n} for n in range(4)], size=2)
    standin.script[(SNAP, "INBOX")] = lambda q: good(q) if int(q["start"]) < 2 else (404, {"message": message})
    assert snapshot_run(portable, "INBOX") == 0


@pytest.mark.parametrize("paging", [
    {"links": [{"rel": "next", "href": "http://[" + CANARY + "]/?start=1"}]},
    {"links": [{"rel": "next", "href": 5}]}, {"links": 1}], ids=range(3))
def test_r2_n2_a_malformed_next_link_ends_in_a_manifest_without_an_exception_text(portable, standin, capsys, paging):
    standin.script[(SNAP, "INBOX")] = lambda q: (200, {"elements": [{"snapshotData": [{"a": 1}]}], "paging": paging})
    code = snapshot_run(portable, "INBOX")
    shown = capsys.readouterr()
    assert CANARY not in shown.out + shown.err
    (folder,) = run_folders(portable.out)
    assert folder.endswith(".partial") and manifest_of(portable.out, folder)["complete"] is False
    assert code == 3


LEGACY = {"access_token": "old-token", "access_expires_at": "2999-01-01T00:00:00",
          "scope": "openid profile w_member_social"}


def test_r2_b4_a_portability_token_without_an_app_is_refused_with_a_login_instruction(portable, standin, capsys):
    portable.cfg.portability_tokens_file.write_text(json.dumps(LEGACY))
    assert snapshot_run(portable, "INBOX") == 1
    err = capsys.readouterr().err
    assert standin.requests == [] and "old-token" not in err
    assert "auth --app portability" in err


def test_r2_b4_the_refresh_of_such_a_token_is_refused_too_and_a_new_login_replaces_it(portable, monkeypatch, capsys):
    portable.cfg.portability_tokens_file.write_text(json.dumps({**LEGACY, "refresh_token": "r",
                                                                "access_expires_at": "2000-01-01T00:00:00"}))
    posts = []
    monkeypatch.setattr(api.requests, "post", lambda *a, **k: posts.append(k) or Reply(200, {"access_token": "n"}))
    assert portable.run("refresh", "--app", "portability") == 1
    assert posts == [] and "auth --app portability" in capsys.readouterr().err
    api.write_tokens(portable.cfg, {"access_token": "new", "access_expires_at": "2999-01-01T00:00:00"}, "portability")
    assert api.read_tokens(portable.cfg, "portability")["app"] == "portability"


def test_r2_b4_old_main_and_community_tokens_without_an_app_still_load(three_apps):
    for app in ("main", "community"):
        tokens_file_of(three_apps.cfg, app).write_text(json.dumps(LEGACY))
        assert api.read_tokens(three_apps.cfg, app)["access_token"] == "old-token"
