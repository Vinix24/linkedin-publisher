"""The day counter for the community token. No request leaves this machine."""
import ast
import datetime as dt
import json
import multiprocessing
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from conftest import CREDS, TOKENS, Setup

from linkedin_publisher import api, quota, writelock
from linkedin_publisher.config import ConfigError, load_config

SRC = Path(api.__file__).parent
UTC = dt.timezone.utc
POST = "urn:li:share:1"
VERBS = ("get", "post", "put", "delete", "patch", "head", "options", "request", "Session")
# Requests that are NOT made with the community token: userinfo and token endpoints of the main app (check_same_account,
# verify_online, authorize, ensure_access_token, _identify's main branch), PUTs to upload URLs on another host, the
# session of publish (CountedSession for a page post), the helpers themselves, web pages without a token, and the
# portability token of dma, which is another app.
NOT_COMMUNITY = {("api.py", name) for name in (
    "check_same_account", "verify_online", "authorize", "ensure_access_token", "_identify", "upload_image",
    "upload_video", "upload_document", "wait_until_available", "publish", "community_call", "CountedSession")} | {
    ("checks.py", "run"), ("links.py", "follow_redirect"), ("dma.py", "get_json")}


@pytest.fixture
def qs(tmp_path):
    return Setup(tmp_path, '[community]\ntokens_file = "community.json"\n')


def answer(status=201, headers=None, body=None):
    return SimpleNamespace(status_code=status, headers=headers or {"x-restli-id": "c1"}, text=json.dumps(body or {}),
                           json=lambda: body or {})


def day(cfg, date=None):
    return json.loads(cfg.quota_file.read_text())["days"][date or dt.datetime.now(UTC).date().isoformat()]


def request_calls(tree):
    """(scope, line, text) of every requests.<verb>(...) call and every session.<verb>(...) call."""
    found = []

    def visit(node, scope):
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.ClassDef)) else scope
            func = child.func if isinstance(child, ast.Call) else None
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.attr in VERBS and (
                    func.value.id == "requests" or (func.value.id == "session" and func.attr != "Session")):
                found.append((scope, child.lineno, f"{func.value.id}.{func.attr}"))
            visit(child, inner)

    visit(tree, "<module>")
    return found


def test_no_call_with_the_community_token_goes_around_the_helper():
    for path in sorted(SRC.glob("*.py")):
        for scope, line, what in request_calls(ast.parse(path.read_text(encoding="utf-8"))):
            assert (path.name, scope) in NOT_COMMUNITY, (
                f"{path.name}:{line} {what} in {scope}() bypasses api.community_call. Go through the helper, "
                "or name it in NOT_COMMUNITY with the reason it is not the community token.")


def test_the_helpers_count_before_they_send_and_the_callers_name_their_kind():
    source = (SRC / "api.py").read_text(encoding="utf-8")
    nodes = {n.name: n for n in ast.walk(ast.parse(source)) if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    for name, send in (("community_call", "getattr(requests"), ("CountedSession", "super().request")):
        text = ast.get_source_segment(source, nodes[name])
        assert 0 <= text.index("quota.count(") < text.index(send)
    for needle in ('CountedSession(cfg, "page_post") if author', 'community_call(cfg, "verify"',
                   'community_call(cfg, "read_comments"', "community_call(cfg, kind,"):
        assert needle in source


def test_a_failed_call_counts_and_a_main_app_call_does_not(qs, monkeypatch, allow_linkedin_send_under_test):
    def lost(*_a, **_kw):
        raise requests.ConnectionError("reset")

    monkeypatch.setattr(requests, "post", lost)
    with pytest.raises(api.PublishUncertain):
        api.place_comment(qs.cfg, CREDS, TOKENS, POST, "hi")
    assert (day(qs.cfg)["total"], day(qs.cfg)["kinds"]["comment"]) == (1, 1)
    monkeypatch.setattr(api, "read_tokens", lambda _cfg: TOKENS)
    monkeypatch.setattr(requests, "get", lambda *_a, **_kw: SimpleNamespace(
        status_code=200, text="", json=lambda: {"sub": "x", "name": "N"}))
    assert api.verify_online(qs.cfg) == "N"
    assert day(qs.cfg)["total"] == 1


def test_each_kind_is_counted_under_its_own_name(qs, monkeypatch, allow_linkedin_send_under_test):
    monkeypatch.setattr(requests, "post", lambda *_a, **_kw: answer())
    api.place_comment(qs.cfg, CREDS, TOKENS, POST, "a")
    api.place_comment(qs.cfg, CREDS, TOKENS, POST, "b", kind="firstcomment")
    api.place_reply(qs.cfg, CREDS, TOKENS, "urn:li:activity:1", "urn:li:comment:(urn:li:activity:1,2)", "c")
    monkeypatch.setattr(requests, "get", lambda *_a, **_kw: answer(200, body={"elements": []}))
    api.read_comments(qs.cfg, CREDS, TOKENS, POST)
    assert day(qs.cfg) == {"total": 4, "kinds": {"comment": 2, "firstcomment": 1, "page_post": 0, "verify": 0,
                                                 "read_comments": 1, "stats": 0}}


def test_a_page_post_counts_every_request_of_its_session_and_a_member_post_none(qs, monkeypatch,
                                                                                 allow_linkedin_send_under_test):
    monkeypatch.setattr(requests.Session, "request", lambda *_a, **_kw: answer(headers={"x-restli-id": "urn:li:share:9"}))
    assert api.publish(qs.cfg, CREDS, TOKENS, "hi", author="urn:li:organization:1") == "urn:li:share:9"
    assert day(qs.cfg)["kinds"]["page_post"] == 1
    api.publish(qs.cfg, CREDS, TOKENS, "hi")        # a member post, the main app: the same session stub, no count
    assert day(qs.cfg)["total"] == 1


@pytest.mark.parametrize("zone", ["Asia/Kolkata", "America/Los_Angeles", "Pacific/Auckland"])
def test_midnight_utc_splits_two_dates_whatever_the_local_zone(qs, process_zone, zone):
    process_zone(zone)
    quota.count(qs.cfg, "comment", dt.datetime(2026, 12, 15, 23, 59, 59, tzinfo=UTC))
    quota.count(qs.cfg, "comment", dt.datetime(2026, 12, 16, 0, 0, 0, tzinfo=UTC))
    # the same instant as the first, written in another offset, lands on the first date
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
        assert worker.exitcode == 0
    assert (day(qs.cfg)["total"], day(qs.cfg)["kinds"]["read_comments"]) == (100, 100)


def test_an_aborted_write_leaves_the_old_file_whole_and_says_so(qs, monkeypatch, capsys):
    quota.count(qs.cfg, "comment")
    before = qs.cfg.quota_file.read_bytes()
    monkeypatch.setattr(os, "replace", lambda *_a: (_ for _ in ()).throw(OSError("gone between write and rename")))
    assert quota.count(qs.cfg, "comment") is False
    assert "call counter was not updated" in capsys.readouterr().err
    assert qs.cfg.quota_file.read_bytes() == before and not list(qs.cfg.quota_file.parent.glob("*.tmp"))


def test_a_counter_that_is_not_a_counter_is_left_alone_and_reported(qs, capsys):
    for bad in ("not json", "[]", '{"days": {"2026-12-15": {"total": -1, "kinds": {}}}}',
                '{"days": {"yesterday": {"total": 1, "kinds": {}}}}', '{"days": {"2026-12-15": {"total": 1}}}'):
        qs.cfg.quota_file.write_text(bad)
        assert quota.count(qs.cfg, "comment") is False
        assert "WARNING" in capsys.readouterr().err and qs.cfg.quota_file.read_text() == bad
        with pytest.raises(quota.QuotaUnreadable):
            quota.status(qs.cfg)
        assert qs.run("quota", "--json") == 1 and json.loads(capsys.readouterr().out)["status"] == "error"


def test_a_busy_counter_lock_never_holds_up_a_call(qs, monkeypatch, capsys):
    monkeypatch.setattr(quota, "LOCK_WAIT_SECONDS", 0.2)
    with writelock.write_lock(qs.cfg.quota_file.with_suffix(".lock")):
        assert quota.count(qs.cfg, "comment") is False
    assert "WARNING" in capsys.readouterr().err


def test_quota_json_has_the_agreed_shape_exit_0_and_never_goes_negative(qs, capsys, linkedin_must_stay_silent):
    assert qs.run("quota", "--json") == 0 and json.loads(capsys.readouterr().out)["beschikbaar_voor_overig"] == 50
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
    assert qs.run("quota", "--json") == 0
    assert json.loads(capsys.readouterr().out)["beschikbaar_voor_overig"] == 0
    assert qs.run("quota") == 0 and json.loads(capsys.readouterr().out)["totaal"] == 64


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
