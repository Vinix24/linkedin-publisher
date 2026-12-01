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
TOKENS = {"access_token": "tok", "access_expires_at": "2999-01-01T00:00:00"}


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


def pages(rows, size=2):
    """A snapshot answer that hands out `rows` in pages of `size`, with paging.links like LinkedIn's."""
    def reply(query):
        start = int(query["start"])
        chunk = rows[start:start + size]
        paging = {"start": start, "count": size, "total": len(rows), "links": []}
        if start + size < len(rows):
            paging["links"].append({"rel": "next", "href": "/rest/memberSnapshotData?start=999"})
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
    assert [r["query"]["start"] for r in standin.requests] == ["0", "2", "4"]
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
        "start": 0, "count": 2, "links": [{"rel": "next", "href": "x"}]}})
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
        {"access_token": "old", "access_expires_at": "2000-01-01T00:00:00", "refresh_token": "r1"}))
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
