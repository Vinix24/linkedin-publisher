"""The day counter for the community token. No request leaves this machine."""
import ast
import datetime as dt
import functools
import json
import multiprocessing
import os
from pathlib import Path

import pytest
import requests
from requests.adapters import HTTPAdapter
from conftest import CREDS, TOKENS, Setup

from linkedin_publisher import api, quota, transport, writelock
from linkedin_publisher.config import ConfigError, load_config

SRC = Path(api.__file__).parent
UTC = dt.timezone.utc
POST = "urn:li:share:1"


@pytest.fixture
def qs(tmp_path):
    return Setup(tmp_path, '[community]\ntokens_file = "community.json"\n')


def day(cfg, date=None):
    return json.loads(cfg.quota_file.read_text())["days"][date or dt.datetime.now(UTC).date().isoformat()]


def touches_requests(source):
    """Every way to reach requests: any import, the name, or an attribute called requests (a handed-on module)."""
    for node in ast.walk(ast.parse(source)):
        names = [a.name for a in node.names] if isinstance(node, ast.Import) else [
            getattr(node, "module", None) or ""] if isinstance(node, ast.ImportFrom) else []
        if any(n.split(".")[0] == "requests" for n in names) or (isinstance(node, ast.Name) and node.id == "requests") or (
                isinstance(node, ast.Attribute) and node.attr == "requests"):
            return True
    return False


def test_only_the_transport_module_reaches_requests():
    paths = sorted(SRC.rglob("*.py"))       # rglob: a subpackage counts too
    assert SRC / "transport.py" in paths
    for path in paths:
        source = path.read_text(encoding="utf-8")
        assert touches_requests(source) is (path == SRC / "transport.py"), f"{path}: requests belongs in transport.py"


def test_the_search_covers_a_module_in_a_subfolder(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "deep.py").write_text("import requests\n", encoding="utf-8")
    assert [p.name for p in tmp_path.rglob("*.py") if touches_requests(p.read_text())] == ["deep.py"]
    assert list(tmp_path.glob("*.py")) == []        # the old search saw nothing


def test_the_structural_check_fails_on_an_alias_a_from_import_and_a_handed_on_module():
    for fragment in ("import requests\n", "import requests as r\n", "from requests import get\n",
                     "from . import transport\nx = transport.requests\n",
                     "def go(mod):\n    return mod.get('u')\ngo(requests)\n"):
        assert touches_requests(fragment) is True, fragment


class Wire(list):
    """HTTPAdapter.send replaced (the counting subclass still runs on top); lists (method, url, Authorization)."""

    def __init__(self, monkeypatch, handler=lambda _request: (200, {}, {})):
        super().__init__()

        def send(_adapter, request, **_kw):
            self.append((request.method, request.url, request.headers.get("Authorization")))
            status, headers, body = handler(request)
            response = requests.Response()
            response.status_code, response.url, response.request = status, request.url, request
            response.headers.update(headers)
            response._content, response._content_consumed = json.dumps(body).encode(), True
            return response

        monkeypatch.setattr(HTTPAdapter, "send", send)


@pytest.mark.parametrize("kind, urn, extra, methods", [
    ("image", "urn:li:image:1", {}, ["POST", "PUT", "POST"]),
    ("document", "urn:li:document:1", {"title": "T"}, ["POST", "PUT", "GET", "POST"]),
])
def test_a_media_post_as_a_page_counts_every_sending_that_carries_the_token(qs, monkeypatch, tmp_path, kind, urn,
                                                                            extra, methods, allow_linkedin_send_under_test):
    media = tmp_path / "m.bin"
    media.write_bytes(b"x")

    def handler(request):
        if "action=initializeUpload" in request.url:
            return 200, {}, {"value": {"uploadUrl": "https://upload.test/1", kind: urn}}
        return (200, {}, {"status": "AVAILABLE"}) if request.method == "GET" else (201, {"x-restli-id": "urn:li:share:9"}, {})

    wire = Wire(monkeypatch, handler)
    api.publish(qs.cfg, CREDS, TOKENS, "hi", **{kind: media}, **extra, author="urn:li:organization:1")
    assert [m for m, _u, _a in wire] == methods
    assert {a for _m, _u, a in wire} == {f"Bearer {TOKENS['access_token']}"} and day(qs.cfg)["total"] == len(wire)


def test_a_307_to_the_same_origin_is_two_sendings_and_two_counts(qs, monkeypatch):
    wire = Wire(monkeypatch, lambda request: (307, {"Location": "https://api.linkedin.com/rest/elsewhere"}, {})
                if request.url.endswith("/first") else (200, {}, {}))
    resp = transport.community_call(qs.cfg, "comment", "post", "https://api.linkedin.com/rest/first",
                                    headers={"Authorization": "Bearer c"}, json={"a": 1})
    assert resp.status_code == 200 and [(m, a) for m, _u, a in wire] == [("POST", "Bearer c")] * 2 and day(qs.cfg)["total"] == 2


def test_a_sending_without_the_community_token_is_not_counted(qs, monkeypatch):
    wire = Wire(monkeypatch)
    transport.send("get", "https://api.linkedin.com/v2/userinfo", headers={"Authorization": "Bearer main-app"})
    session = transport.community_session(qs.cfg, "comment", "Bearer c")
    for headers in ({"Authorization": None}, {"Authorization": "Bearer other"}):      # dropped / another token
        session.get("https://api.linkedin.com/rest/x", headers=headers)
    assert len(wire) == 3 and not qs.cfg.quota_file.exists()
    session.get("https://api.linkedin.com/rest/x")
    assert day(qs.cfg)["total"] == 1


def test_a_failed_call_counts_and_a_main_app_call_does_not(qs, monkeypatch, allow_linkedin_send_under_test):
    def lost(_request):
        raise requests.ConnectionError("reset")

    Wire(monkeypatch, lost)
    with pytest.raises(api.PublishUncertain):
        api.place_comment(qs.cfg, CREDS, TOKENS, POST, "hi")
    assert day(qs.cfg)["kinds"]["comment"] == day(qs.cfg)["total"] == 1
    main = {**TOKENS, "access_token": "main-t"}        # another string than the community token the guard knows
    monkeypatch.setattr(api, "read_tokens", lambda _cfg: main)
    Wire(monkeypatch, lambda _request: (200, {}, {"sub": "x", "name": "N"}))
    assert api.verify_online(qs.cfg) == "N"
    Wire(monkeypatch, lambda _request: (201, {"x-restli-id": "urn:li:share:9"}, {}))
    assert api.publish(qs.cfg, CREDS, main, "hi") == "urn:li:share:9"        # a member post is the main app too
    assert day(qs.cfg)["total"] == 1


def test_each_kind_is_counted_under_its_own_name(qs, monkeypatch, allow_linkedin_send_under_test):
    Wire(monkeypatch, lambda request: (200, {"x-restli-id": "c1"}, {"elements": []}))
    api.place_comment(qs.cfg, CREDS, TOKENS, POST, "a")
    api.place_comment(qs.cfg, CREDS, TOKENS, POST, "b", kind="firstcomment")
    api.place_reply(qs.cfg, CREDS, TOKENS, "urn:li:activity:1", "urn:li:comment:(urn:li:activity:1,2)", "c")
    api.read_comments(qs.cfg, CREDS, TOKENS, POST)
    assert day(qs.cfg) == {"total": 4, "kinds": {"comment": 2, "firstcomment": 1, "page_post": 0, "verify": 0,
                                                 "read_comments": 1, "stats": 0}}


@pytest.mark.parametrize("zone", ["Asia/Kolkata", "America/Los_Angeles", "Pacific/Auckland"])
def test_midnight_utc_splits_two_dates_whatever_the_local_zone(qs, process_zone, zone):
    process_zone(zone)
    quota.count(qs.cfg, "comment", dt.datetime(2026, 12, 15, 23, 59, 59, tzinfo=UTC))
    quota.count(qs.cfg, "comment", dt.datetime(2026, 12, 16, 0, 0, 0, tzinfo=UTC))
    quota.count(qs.cfg, "stats", dt.datetime(2026, 12, 16, 5, 29, 59, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30))))
    days = json.loads(qs.cfg.quota_file.read_text())["days"]
    assert {d: v["total"] for d, v in days.items()} == {"2026-12-15": 2, "2026-12-16": 1}
    with pytest.raises(ValueError):
        quota.count(qs.cfg, "comment", dt.datetime(2026, 12, 15, 12, 0))     # no zone, no date


def test_old_dates_stay_at_most_14_days(qs):
    now = dt.datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    for days_ago in (20, 14, 13, 1, 0):
        quota.count(qs.cfg, "comment", now - dt.timedelta(days=days_ago))
    assert sorted(json.loads(qs.cfg.quota_file.read_text())["days"]) == ["2026-12-02", "2026-12-14", "2026-12-15"]
    with pytest.raises(ValueError):
        quota.count(qs.cfg, "bogus")


def _count_fifty(config_path):
    cfg = load_config(config_path)
    for _ in range(50):
        quota.count(cfg, "read_comments")


def test_two_processes_counting_together_give_exactly_100(qs):
    ctx = multiprocessing.get_context("fork")
    workers = [ctx.Process(target=_count_fifty, args=(str(qs.config_path),)) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(120)
    assert [worker.exitcode for worker in workers] == [0, 0]
    assert (day(qs.cfg)["total"], day(qs.cfg)["kinds"]["read_comments"]) == (100, 100)


def test_an_aborted_write_leaves_the_old_file_whole_and_says_so(qs, monkeypatch, capsys):
    quota.count(qs.cfg, "comment")
    before = qs.cfg.quota_file.read_bytes()
    monkeypatch.setattr(os, "replace", lambda *_a: (_ for _ in ()).throw(OSError("gone between write and rename")))
    assert quota.count(qs.cfg, "comment") is False
    assert "call counter was not updated" in capsys.readouterr().err
    assert qs.cfg.quota_file.read_bytes() == before and not list(qs.cfg.quota_file.parent.glob("*.tmp"))


def _day(total, kinds, date="2026-12-15"):
    return json.dumps({"days": {date: {"total": total, "kinds": kinds}}})


def test_a_counter_that_is_not_a_counter_is_left_alone_and_reported(qs, capsys):
    for bad in ("not json", "[]", '{"days": {"2026-12-15": {"total": -1, "kinds": {}}}}',
                '{"days": {"yesterday": {"total": 1, "kinds": {}}}}', '{"days": {"2026-12-15": {"total": 1}}}',
                _day(100, {}), _day(5, {"comment": 2, "stats": 2}), _day(1, {"comment": 2, "stats": -1}),
                _day(1, {"mystery": 1}), _day(1, {"comment": 1}, "20261215")):
        qs.cfg.quota_file.write_text(bad)
        assert quota.count(qs.cfg, "comment") is False
        assert "WARNING" in capsys.readouterr().err and qs.cfg.quota_file.read_text() == bad
        with pytest.raises(quota.QuotaUnreadable):
            quota.status(qs.cfg)
        assert qs.run("quota", "--json") == 1
        out = json.loads(capsys.readouterr().out)
        assert out["status"] == "error" and out["beschikbaar_voor_overig"] == 0


def test_a_busy_counter_lock_never_holds_up_a_call(qs, monkeypatch, capsys):
    monkeypatch.setattr(quota, "LOCK_WAIT_SECONDS", 0.2)
    with writelock.write_lock(qs.cfg.quota_file.with_suffix(".lock")):
        assert quota.count(qs.cfg, "comment") is False
    assert "WARNING" in capsys.readouterr().err


def test_quota_json_has_the_agreed_shape_exit_0_and_never_goes_negative(qs, capsys, linkedin_must_stay_silent):
    for kind in ("comment", "page_post", "verify", "read_comments"):
        quota.count(qs.cfg, kind)
    assert qs.run("quota", "--json") == 0
    doc = json.loads(capsys.readouterr().out)
    assert list(doc) == ["datum", "totaal", "per_soort", "daily_limit", "posting_reserve", "beschikbaar_voor_overig"]
    assert doc["datum"] == dt.datetime.now(UTC).date().isoformat() and doc["totaal"] == 4
    assert doc["per_soort"] == {"comment": 1, "firstcomment": 0, "page_post": 1, "verify": 1, "read_comments": 1, "stats": 0}
    assert (doc["daily_limit"], doc["posting_reserve"], doc["beschikbaar_voor_overig"]) == (100, 50, 48)
    for _ in range(60):
        quota.count(qs.cfg, "stats")
    assert qs.run("quota", "--json") == 0 and json.loads(capsys.readouterr().out)["beschikbaar_voor_overig"] == 0


def test_the_limits_come_from_the_config_and_are_checked(tmp_path):
    def load(text):
        (tmp_path / "p.toml").write_text(text)
        return load_config(str(tmp_path / "p.toml"))

    assert (load("").quota_daily_limit, load("").quota_posting_reserve) == (100, 50)
    cfg = load("[quota]\ndaily_limit = 80\nposting_reserve = 20\n")
    assert (cfg.quota_daily_limit, cfg.quota_posting_reserve) == (80, 20)
    for bad in ("[quota]\ndaily_limit = -1\n", "[quota]\nposting_reserve = true\n",
                "[quota]\ndaily_limit = 10\nposting_reserve = 11\n", "quota = 3\n"):
        with pytest.raises(ConfigError):
            load(bad)


def test_the_date_is_taken_after_the_lock_so_a_wait_across_midnight_counts_on_the_new_day(qs, monkeypatch):
    clock, real_budget = [dt.datetime(2026, 12, 15, 23, 59, 58, tzinfo=UTC)], quota.Budget

    def budget_made_while_the_clock_crosses_midnight(seconds):      # built just before the lock is asked for
        clock[0] = dt.datetime(2026, 12, 16, 0, 0, 2, tzinfo=UTC)
        return real_budget(seconds)

    monkeypatch.setattr(quota, "utc_date", lambda _now=None: clock[0].date().isoformat())
    monkeypatch.setattr(quota, "Budget", budget_made_while_the_clock_crosses_midnight)
    assert quota.count(qs.cfg, "comment") is True
    assert list(json.loads(qs.cfg.quota_file.read_text())["days"]) == ["2026-12-16"]


def test_the_guard_fails_a_community_token_that_bypasses_the_counter(qs, monkeypatch):
    cfg = qs.cfg
    cfg.community_tokens_file.write_text(json.dumps({"access_token": "comm-tok", "app": "community"}))
    token = api.read_tokens(cfg, "community")["access_token"]
    url = "http://127.0.0.1:9/x"
    for attempt in (lambda: transport.send("get", url, headers={"Authorization": f"Bearer {token}"}),
                    lambda: transport.plain_session().get(url, headers={"Authorization": f"Bearer {token}"})):
        with pytest.raises(AssertionError, match="CountingAdapter"):
            attempt()
    Wire(monkeypatch)       # the transport of the day counter itself passes, and so does the main token
    transport.send("get", url, headers={"Authorization": "Bearer main-tok"})
    transport.send("get", url)
    transport.community_call(cfg, "verify", "get", url, headers={"Authorization": f"Bearer {token}"})
    assert day(cfg)["kinds"]["verify"] == 1


def test_the_guard_knows_a_token_from_a_refresh(qs, monkeypatch):
    cfg = qs.cfg
    monkeypatch.setattr(api, "TOKEN_URL", "http://127.0.0.1:9/token")
    Wire(monkeypatch, lambda _request: (200, {}, {"access_token": "fresh-tok", "expires_in": 3600}))
    old = {"access_token": "old-tok", "refresh_token": "r", "app": "community", "access_expires_at": "2000-01-01T00:00:00"}
    creds = {"LINKEDIN_COMMUNITY_CLIENT_ID": "i", "LINKEDIN_COMMUNITY_CLIENT_SECRET": "s"}
    assert api.ensure_access_token(cfg, creds, old, print, "community")["access_token"] == "fresh-tok"
    with pytest.raises(AssertionError, match="CountingAdapter"):
        transport.send("get", "http://127.0.0.1:9/x", headers={"Authorization": "Bearer fresh-tok"})


def test_the_guard_knows_a_token_from_a_replaced_read_tokens(qs, monkeypatch):
    monkeypatch.setattr(api, "read_tokens", lambda _cfg, app="main": {"access_token": "swapped-tok"})
    assert api.read_tokens(qs.cfg, "community")["access_token"] == "swapped-tok"
    with pytest.raises(AssertionError, match="CountingAdapter"):
        transport.send("get", "http://127.0.0.1:9/x", headers={"Authorization": "Bearer swapped-tok"})


def _a_replaced_read_tokens_is_known(cfg, replace):
    replace(lambda _cfg, app="main": {"access_token": "swapped-tok"})
    assert api.read_tokens(cfg, "community")["access_token"] == "swapped-tok"
    with pytest.raises(AssertionError, match="CountingAdapter"):
        transport.send("get", "http://127.0.0.1:9/x", headers={"Authorization": "Bearer swapped-tok"})


def test_the_guard_knows_read_tokens_replaced_by_a_string_target(qs, monkeypatch):
    _a_replaced_read_tokens_is_known(qs.cfg, lambda f: monkeypatch.setattr("linkedin_publisher.api.read_tokens", f))


def test_the_guard_knows_read_tokens_replaced_with_the_value_keyword(qs, monkeypatch):
    _a_replaced_read_tokens_is_known(qs.cfg, lambda f: monkeypatch.setattr(api, "read_tokens", value=f))


def test_the_guard_knows_read_tokens_replaced_by_a_separate_monkeypatch(qs):
    with pytest.MonkeyPatch.context() as mp:
        _a_replaced_read_tokens_is_known(qs.cfg, lambda f: mp.setattr(api, "read_tokens", f))


def test_pathlib_and_requests_targets_still_work_with_the_guard(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr("requests.sessions.Session.request", lambda *a, **k: "stubbed")
    assert Path.home() == tmp_path and requests.Session().request("get", "x") == "stubbed"


def test_the_guard_knows_read_tokens_replaced_by_a_dotted_string_target(qs, monkeypatch):
    _a_replaced_read_tokens_is_known(qs.cfg, lambda f: monkeypatch.setattr("linkedin_publisher.linkcomment.api.read_tokens", f))


def _is_setattr_callee(f):
    """A setattr that is not the builtin: monkeypatch.setattr, mp.setattr, or a kept setter such as real_setattr."""
    if isinstance(f, ast.Attribute):
        return f.attr == "setattr" and not (isinstance(f.value, ast.Name) and f.value.id in ("builtins", "__builtins__"))
    return isinstance(f, ast.Name) and f.id.endswith("_setattr")


def _allowed_name_constants(tree):
    """The ids of the "read_tokens" constants that may stand: a comparison operand, or the name given to a setter."""
    ok = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Compare):
            ok.update(id(o) for o in (n.left, *n.comparators))
        elif isinstance(n, ast.Call) and _is_setattr_callee(n.func):
            ok.update(id(a) for a in n.args[1:2])
            ok.update(id(k.value) for k in n.keywords if k.arg == "name")
    return ok


def _replaces_read_tokens(source):
    """Line numbers where source may replace read_tokens other than through MonkeyPatch.setattr: forbidden unless allowed.
    Hit: a store or delete of the attribute; the literal name anywhere but the allowed places; a keyword called read_tokens."""
    tree = ast.parse(source)
    ok = _allowed_name_constants(tree)
    hits = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute) and n.attr == "read_tokens" and isinstance(n.ctx, (ast.Store, ast.Del)):
            hits.append(n.lineno)
        elif isinstance(n, ast.Constant) and n.value == "read_tokens" and id(n) not in ok:
            hits.append(n.lineno)
        elif isinstance(n, ast.keyword) and n.arg == "read_tokens":
            hits.append(n.value.lineno)
    return hits


def _imports_read_tokens(source):
    # A wildcard import hands read_tokens over as a bare name too, so src/ has none at all.
    return any(isinstance(n, ast.ImportFrom) and any(a.name == "read_tokens" or a.name == "*" for a in n.names) for n in ast.walk(ast.parse(source)))


CAUGHT = [
    'setattr(api, *("read_tokens", replacement))',
    'monkeypatch.setitem(vars(api), *("read_tokens", replacement))',
    'monkeypatch.setitem(api.__dict__, *("read_tokens", replacement))',
    'monkeypatch.setitem(vars(api), "read_tokens", replacement)',
    'monkeypatch.setitem(api.__dict__, "read_tokens", replacement)',
    'setattr(\n    api,\n    "read_tokens",\n    replacement,\n)',
    'vars(api)[\n    "read_tokens"\n] = replacement',
    "api.read_tokens: object = replacement",
    "api.read_tokens = f",
    "vars(api).update(read_tokens=f)",
    "api.read_tokens += 1",
    "api.read_tokens, other = replacement, None",
    "[api.read_tokens] = [replacement]",
    '(vars(api)["read_tokens"], other) = (replacement, None)',
    '[api.__dict__["read_tokens"]] = [replacement]',
    "(other, (api.read_tokens,)) = (None, (replacement,))",
    "for api.read_tokens in [f]: pass",
    "del api.read_tokens",
    'builtins.setattr(api, "read_tokens", f)',
    'operator.setitem(vars(api), "read_tokens", f)',
    'vars(api).__setitem__("read_tokens", f)',
    'dict.__setitem__(vars(api), "read_tokens", f)',
    'vars(api).update({"read_tokens": f})',
    'dict.__init__(vars(api), read_tokens=f)',
    'vars(api).__ior__({"read_tokens": f})',
    'tuple_ = ("read_tokens", f)',
    'g(*("read_tokens", f))',
    'setattr(api, name, f) if "read_tokens" else 0',
    'func(read_tokens=f)',
    'ns |= {"read_tokens": f}',
]


def test_the_read_tokens_check_lets_comparisons_and_named_setters_through():
    for ok in ('x == "read_tokens"', '"read_tokens" in names', 'mp.setattr(api, name="read_tokens", value=f)',
               'real_setattr(api, "read_tokens", f)', 'class_setattr(self, api, name="read_tokens", value=f)',
               "getattr(api, 'x')", "api.read_tokens(cfg)"):
        assert not _replaces_read_tokens(ok), ok


def test_the_guard_wraps_a_replacement_that_copies_the_wrapper_with_functools_wraps(qs, monkeypatch):
    @functools.wraps(api.read_tokens)
    def copy(_cfg, app="main"):
        return {"access_token": "wrapped-tok"}

    monkeypatch.setattr(api, "read_tokens", copy)
    assert api.read_tokens(qs.cfg, "community")["access_token"] == "wrapped-tok"
    with pytest.raises(AssertionError, match="CountingAdapter"):
        transport.send("get", "http://127.0.0.1:9/x", headers={"Authorization": "Bearer wrapped-tok"})


@pytest.mark.parametrize("source", CAUGHT)
def test_the_read_tokens_check_catches_every_form_of_replacing_it(source):
    assert _replaces_read_tokens(source)


def test_the_read_tokens_check_lets_monkeypatch_setattr_through():
    assert not _replaces_read_tokens('monkeypatch.setattr(api, "read_tokens", f)')


def test_the_import_check_sees_read_tokens_imported_as_a_name():
    assert _imports_read_tokens("from linkedin_publisher.api import (\n    read_tokens,\n)")


@pytest.mark.parametrize("source", ["from .api import *", "from linkedin_publisher.api import *"])
def test_the_import_check_sees_a_wildcard_import(source):
    assert _imports_read_tokens(source)


def _test_files(root):
    """Every test file under root; only the exact path tests/claim_worker.py is skipped (a child process without
    a fixture, it replaces read_tokens on purpose). A file with that name in another folder is checked."""
    skipped = root / "claim_worker.py"
    return [f for f in root.rglob("*.py") if f != skipped]


def test_only_the_exact_claim_worker_path_is_skipped(tmp_path):
    (tmp_path / "helpers").mkdir()
    for rel in ("claim_worker.py", "helpers/claim_worker.py", "test_x.py"):
        (tmp_path / rel).write_text("")
    assert sorted(f.relative_to(tmp_path).as_posix() for f in _test_files(tmp_path)) == ["helpers/claim_worker.py", "test_x.py"]


def test_read_tokens_is_replaced_only_through_monkeypatch_setattr_and_never_imported_as_a_name():
    tests = _test_files(Path(__file__).parent)
    hits = [f"{f.name}:{n}" for f in tests for n in _replaces_read_tokens(f.read_text())]
    names = [f.name for f in (Path(__file__).parent.parent / "src").rglob("*.py") if _imports_read_tokens(f.read_text())]
    assert not hits and not names, f"replaced outside MonkeyPatch.setattr: {hits}; imported as a name: {names}"
