import datetime as dt
import http.server
import inspect
import json
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import pytest
import requests
from requests.adapters import HTTPAdapter

from linkedin_publisher import api, cli, transport
from linkedin_publisher.config import CONFIG_ENV, load_config

CONFIG = """\
[paths]
queue = "queue"
published = "published"

[frontmatter]
notes_headings = ["Notes", "Image Brief"]

[slots]
default = "10:00"
sun = "11:00"
grace_minutes = 90
"""


@pytest.fixture
def cfg(tmp_path: Path):
    (tmp_path / "queue").mkdir()
    (tmp_path / "publisher.toml").write_text(CONFIG, encoding="utf-8")
    return load_config(str(tmp_path / "publisher.toml"))


def write_post(cfg, name: str, meta: dict, body: str = "Hello world.") -> Path:
    lines = ["---", *[f"{k}: {v}" for k, v in meta.items()], "---", "", body]
    path = cfg.queue_dir / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# 2026-09-23 is a Wednesday
WEDNESDAY_10 = dt.datetime(2026, 9, 23, 10, 0)


CLEANUPS: list = []


@pytest.fixture(autouse=True)
def stop_the_second_processes():
    """What a test registers in ``CLEANUPS`` runs after it, also when an assertion failed halfway."""
    yield
    while CLEANUPS:
        CLEANUPS.pop()()


@pytest.fixture
def process_zone(monkeypatch):
    """``process_zone("Asia/Kolkata")`` sets ``TZ`` and ``time.tzset()``: the local time every part of the package
    counts in. The old zone is put back after the test."""
    def use(name: str) -> None:
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield use
    monkeypatch.undo()
    time.tzset()


@pytest.fixture
def amsterdam(process_zone) -> None:
    process_zone("Europe/Amsterdam")


# ------------------------------------------------------------------ shared helpers

@pytest.fixture(autouse=True)
def no_desktop_notifications(monkeypatch):
    """A test run must not pop up real notifications. A test that wants to see
    them either replaces cli.notify itself or configures a [notify] command."""
    monkeypatch.setattr(cli, "notify", lambda title, message: None)


LOOPBACK = ("127.0.0.1", "localhost", "::1")


@pytest.fixture(autouse=True)
def no_request_leaves_this_machine(monkeypatch):
    """Every request through requests to a host other than this machine fails before a connection
    is made. The stand-ins for LinkedIn and for websites in these tests all run on 127.0.0.1."""
    real_send = HTTPAdapter.send

    def loopback_only(adapter, request, *args, **kwargs):
        host = urlparse(request.url).hostname
        if host not in LOOPBACK:
            raise AssertionError(f"a test tried to reach {host}: only this machine is allowed")
        return real_send(adapter, request, *args, **kwargs)

    monkeypatch.setattr(HTTPAdapter, "send", loopback_only)


@pytest.fixture(autouse=True)
def community_token_only_through_the_counter(monkeypatch):
    """A sending with a community token that skips transport.CountingAdapter fails the test (checked in HTTPAdapter.send
    and Session.send). A community token is known from where the package gets it: read_tokens (also a test's own
    replacement of it), _token_payload and write_tokens for the community app, and community_session.
    A test replaces api.read_tokens only with MonkeyPatch.setattr; other forms fail the source rule in test_quota.py."""
    seen: set[str] = set()
    real_session, real_payload, real_write = transport.community_session, api._token_payload, api.write_tokens

    def know(tokens):
        seen.add(f"Bearer {tokens['access_token']}") if isinstance(tokens, dict) and tokens.get("access_token") else None

    wrappers: list = []   # the wrappers recording() made, known by identity: a copied attribute proves nothing

    def recording(read):
        def read_tokens(cfg, *args, **kwargs):
            tokens = read(cfg, *args, **kwargs)
            if "community" in (*args, kwargs.get("app")):
                know(tokens)
            return tokens
        wrappers.append(read_tokens)
        return read_tokens

    def token_payload(resp, app):
        payload = real_payload(resp, app)
        know(payload) if app == "community" else None
        return payload

    def write_tokens(cfg, data, app="main"):
        know(data) if app == "community" else None
        return real_write(cfg, data, app)

    def community_session(cfg, kind, authorization):
        seen.add(authorization)
        return real_session(cfg, kind, authorization)

    real_setattr, class_setattr = monkeypatch.setattr, pytest.MonkeyPatch.setattr
    notset = inspect.signature(class_setattr).parameters["value"].default

    def setattr_(self, target, name, value=notset, raising=True):   # any MonkeyPatch, any call form
        result = class_setattr(self, target, name, value, raising)   # pytest resolves the target its own way
        if not any(api.read_tokens is w for w in wrappers) and callable(api.read_tokens):
            class_setattr(self, api, name="read_tokens", value=recording(api.read_tokens))   # undo() keeps the order
        return result

    def check(adapter, request):
        if request.headers.get("Authorization") in seen and not isinstance(adapter, transport.CountingAdapter):
            raise AssertionError(f"a community token was sent through {type(adapter).__name__}, not "
                                 f"transport.CountingAdapter: the day counter would not see {request.method} {request.url}")

    real_adapter_send, real_session_send = HTTPAdapter.send, requests.Session.send

    def adapter_send(adapter, request, *args, **kwargs):
        check(adapter, request)
        return real_adapter_send(adapter, request, *args, **kwargs)

    def session_send(session, request, **kwargs):
        check(session.get_adapter(request.url), request)
        return real_session_send(session, request, **kwargs)

    real_setattr(api, "read_tokens", recording(api.read_tokens))
    real_setattr(api, "_token_payload", token_payload)
    real_setattr(api, "write_tokens", write_tokens)
    real_setattr(pytest.MonkeyPatch, "setattr", setattr_)
    real_setattr(transport, "community_session", community_session)
    real_setattr(requests.Session, "send", session_send)
    real_setattr(HTTPAdapter, "send", adapter_send)


@pytest.fixture(autouse=True)
def no_real_setup(monkeypatch, tmp_path_factory):
    """No test reads a real config, .env or token file. Without --config the tool reads
    $LINKEDIN_PUBLISHER_CONFIG and then ./publisher.toml, and credentials in the environment win
    over the .env file, so those are cleared and every test runs in an empty folder."""
    for name in (CONFIG_ENV, "LINKEDIN_API_VERSION", *(k for keys in api.CREDENTIAL_KEYS.values() for k in keys)):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path_factory.mktemp("cwd"))


@pytest.fixture(autouse=True)
def _api_requests(monkeypatch):
    """Tests patch requests as ``api.requests``; the package itself reaches it only in transport.py."""
    monkeypatch.setattr(api, "requests", transport.requests, raising=False)


@pytest.fixture
def allow_linkedin_send_under_test(monkeypatch):
    """For a test that runs the real api.publish or api.place_comment against a local stand-in:
    lifts their refusal to send from a test run. The block on other hosts stays on."""
    monkeypatch.setattr(api, "refuse_in_a_test_run", lambda: None)


HOOK_SCRIPT = """\
import json, sys
with open(sys.argv[1], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[2:]) + "\\n")
"""

CREDS = {"LINKEDIN_CLIENT_ID": "x", "LINKEDIN_CLIENT_SECRET": "y"}
TOKENS = {"access_token": "t", "author_urn": "urn:li:person:x"}


class Setup:
    """A queue in a temporary folder, a fake LinkedIn, and a notification hook that
    writes every notification it gets to a file."""

    def __init__(self, tmp_path: Path, extra_toml: str = "", hook: bool = True, frontmatter: str = ""):
        self.tmp_path = tmp_path
        (tmp_path / "queue").mkdir(exist_ok=True)
        self.hook_out = tmp_path / "notifications.ndjson"
        script = tmp_path / "hook.py"
        script.write_text(HOOK_SCRIPT, encoding="utf-8")
        toml = CONFIG.replace('notes_headings = ["Notes", "Image Brief"]\n',
                              'notes_headings = ["Notes", "Image Brief"]\n' + frontmatter)
        if hook:
            argv = json.dumps([sys.executable, str(script), str(self.hook_out)])
            toml += f"\n[notify]\ncommand = {argv}\n"
        toml += "\n" + extra_toml
        (tmp_path / "publisher.toml").write_text(toml, encoding="utf-8")
        self.config_path = tmp_path / "publisher.toml"
        self.cfg = load_config(str(self.config_path))
        self.sends: list[dict] = []

    def install_fake_linkedin(self, monkeypatch, fail_with: Exception | None = None):
        from linkedin_publisher import api
        sends = self.sends

        def fake_publish(_cfg, _creds, _tokens, commentary, image=None, alt_text=None, **kwargs):
            if fail_with is not None:
                raise fail_with
            sends.append({"commentary": commentary, "image": image, "alt_text": alt_text, **kwargs})
            return f"urn:li:share:{len(sends)}"

        monkeypatch.setattr(api, "load_credentials", lambda _cfg: CREDS)
        monkeypatch.setattr(api, "read_tokens", lambda _cfg: TOKENS)
        monkeypatch.setattr(api, "ensure_access_token", lambda *_a: TOKENS)
        monkeypatch.setattr(api, "publish", fake_publish)

    def notifications(self) -> list[list[str]]:
        if not self.hook_out.exists():
            return []
        return [json.loads(line) for line in self.hook_out.read_text().splitlines()]

    def titles(self) -> list[str]:
        return [n[0] for n in self.notifications()]

    def run(self, *args: str) -> int:
        return cli.main(["--config", str(self.config_path), *args])

    def post(self, name: str = "a.md", meta: dict | None = None, body: str = "Hello world."):
        meta = {"status": "queued", "slot": "2026-09-23", **(meta or {})}
        return write_post(self.cfg, name, meta, body)

    def receipt_stages(self) -> list[str]:
        if not self.cfg.receipts_dir.is_dir():
            return []
        return [json.loads(line)["stage"] for f in sorted(self.cfg.receipts_dir.glob("*.ndjson"))
                for line in f.read_text().splitlines() if line.strip()]


@pytest.fixture
def setup(tmp_path):
    return Setup(tmp_path)


# ------------------------------------------------------------------ a local website

class _QuietServer(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):     # a client that gave up is not news
        pass


class Site:
    """A website on 127.0.0.1 for the checks. `pages` can change between two runs, and every
    request is recorded in `hits`, so a test can also prove that nothing asked."""

    def __init__(self):
        self.pages: dict[str, tuple[int, bytes, dict]] = {}
        self.delays: dict[str, float] = {}
        self.hits: list[str] = []
        site = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                site.hits.append(self.path)
                time.sleep(site.delays.get(self.path, 0))
                status, body, headers = site.pages.get(self.path, (404, b"not found", {}))
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        self.server = _QuietServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def serve(self, path: str, body: str = "", status: int = 200, headers: dict | None = None) -> str:
        self.pages[path] = (status, body.encode("utf-8"), headers or {})
        return self.url(path)

    def redirect(self, path: str, target: str, status: int = 302) -> str:
        return self.serve(path, status=status, headers={"Location": self.url(target)})

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.server.server_port}{path}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def site():
    server = Site()
    yield server
    server.close()


@pytest.fixture
def linkedin_must_stay_silent(monkeypatch):
    """Any call into the LinkedIn API, or a request to any host but this machine, fails the test."""
    import requests

    from linkedin_publisher import api

    def forbidden(*_a, **_kw):
        raise AssertionError("the LinkedIn API must not be called")

    for name in ("publish", "load_credentials", "ensure_access_token", "verify_online", "authorize"):
        monkeypatch.setattr(api, name, forbidden)
    monkeypatch.setattr(api, "read_tokens", forbidden)
    real = requests.Session.request

    def only_local(self, method, url, *args, **kwargs):
        assert urlparse(url).hostname in ("127.0.0.1", "localhost"), f"unexpected request to {url}"
        return real(self, method, url, *args, **kwargs)

    monkeypatch.setattr(requests.Session, "request", only_local)


def snapshot(folder: Path) -> dict[str, bytes]:
    """Every file under a folder, by relative name, with its bytes."""
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}
