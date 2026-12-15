import json
import threading
from types import SimpleNamespace
import urllib.parse
import urllib.request

import pytest

from linkedin_publisher import api, cli
from linkedin_publisher.config import COMMUNITY_SCOPES, load_config

COMMUNITY_ENV = "LINKEDIN_COMMUNITY_CLIENT_ID=c-id\nLINKEDIN_COMMUNITY_CLIENT_SECRET=c-secret\n"
COMMUNITY_TOML = '[community]\ntokens_file = "community.json"\n'


@pytest.fixture
def community_cfg(tmp_path, cfg):
    (tmp_path / "publisher.toml").write_text(
        (tmp_path / "publisher.toml").read_text() + COMMUNITY_TOML, encoding="utf-8")
    return load_config(str(tmp_path / "publisher.toml"))


def Reply(status, body):
    return SimpleNamespace(status_code=status, text=json.dumps(body), json=lambda: body)


@pytest.fixture
def login(monkeypatch):
    seen = {"urls": [], "posts": []}

    def open_url(url):
        seen["urls"].append(url)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        threading.Thread(target=lambda: urllib.request.urlopen(
            f"{query['redirect_uri'][0]}?code=abc&state={query['state'][0]}"), daemon=True).start()

    def post(url, data=None, **_):
        seen["posts"].append(data)
        return Reply(200, {"access_token": "tok", "expires_in": 5184000})

    monkeypatch.setattr(api.webbrowser, "open", open_url)
    monkeypatch.setattr(api.requests, "post", post)
    return seen


def test_config_without_community_section(cfg):
    assert cfg.community_tokens_file is None and cfg.community_scopes == COMMUNITY_SCOPES
    with pytest.raises(api.PublisherError, match=r"\[community\]"):
        api.read_tokens(cfg, "community")


def test_community_defaults_and_custom_scopes(tmp_path, cfg):
    path = tmp_path / "publisher.toml"
    path.write_text(path.read_text() + '[community]\nscopes = "r_basicprofile  w_member_social"\n')
    loaded = load_config(str(path))
    assert loaded.community_tokens_file == (tmp_path / ".linkedin-community-tokens.json").resolve()
    assert loaded.community_scopes == "r_basicprofile w_member_social"


def test_community_credentials_never_use_the_main_keys(community_cfg, monkeypatch):
    community_cfg.env_file.write_text("LINKEDIN_CLIENT_ID=main-id\nLINKEDIN_CLIENT_SECRET=main-secret\n")
    monkeypatch.setenv("LINKEDIN_CLIENT_ID", "env-main-id")
    with pytest.raises(api.PublisherError, match="LINKEDIN_COMMUNITY_CLIENT_ID"):
        api.load_credentials(community_cfg, "community")
    community_cfg.env_file.write_text(COMMUNITY_ENV)
    monkeypatch.setenv("LINKEDIN_COMMUNITY_CLIENT_SECRET", "env-c-secret")
    creds = api.load_credentials(community_cfg, "community")
    assert api.client_pair(creds, "community") == ("c-id", "env-c-secret")
    with pytest.raises(api.PublisherError, match="LINKEDIN_CLIENT_SECRET"):
        api.load_credentials(community_cfg)


def test_parse_me():
    assert api.parse_me({"id": "abc123"}) == "urn:li:person:abc123"
    for bad in ({}, {"id": ""}, {"id": 5}):
        with pytest.raises(api.PublisherError, match="/v2/me"):
            api.parse_me(bad)


def only_me(reply):
    def request(_s, method, url, **_):
        assert (method.upper(), url) == ("GET", api.ME_URL), f"unexpected counted request {method} {url}"
        return reply
    return request


def only_userinfo(reply):
    def get(url, **_):
        assert url == api.USERINFO_URL, f"unexpected request {url}"
        return reply
    return get


def test_authorize_community_uses_its_scopes_keys_and_me(community_cfg, login, monkeypatch):
    community_cfg.env_file.write_text(COMMUNITY_ENV)
    monkeypatch.setattr(api.requests.Session, "request", only_me(Reply(200, {"id": "me1"})))
    assert api.authorize(community_cfg, lambda _m: None, "community") == "urn:li:person:me1"
    query = urllib.parse.parse_qs(urllib.parse.urlparse(login["urls"][0]).query)
    assert query["scope"] == [COMMUNITY_SCOPES] and query["client_id"] == ["c-id"]
    assert login["posts"][0]["client_secret"] == "c-secret"
    assert "me1" in community_cfg.community_tokens_file.read_text() and not community_cfg.tokens_file.exists()


@pytest.mark.parametrize("userinfo, saved, logged", [
    (Reply(200, {"name": "Ann  Other"}), False, None),           # another member: refused
    (Reply(200, {"given_name": "jan", "family_name": "Jansen"}), True, "Signed in as: Jan Jansen"),
    (Reply(401, {}), True, "could not be cross-checked"),        # main token expired: not blocking
])
def test_authorize_community_compares_accounts_by_name(community_cfg, login, monkeypatch,
                                                       userinfo, saved, logged):
    """Person ids differ per app, so a different id for the same member must not refuse."""
    community_cfg.env_file.write_text(COMMUNITY_ENV)
    community_cfg.tokens_file.write_text(json.dumps({"author_urn": "urn:li:person:main1",
                                                     "access_token": "main-tok"}))
    me = Reply(200, {"id": "app2id", "localizedFirstName": "Jan", "localizedLastName": "Jansen"})
    monkeypatch.setattr(api.requests.Session, "request", only_me(me))  # /v2/me: counted session
    monkeypatch.setattr(api.requests, "get", only_userinfo(userinfo))  # userinfo: the main token, uncounted
    lines = []
    if not saved:
        with pytest.raises(api.PublisherError, match="different LinkedIn account"):
            api.authorize(community_cfg, lines.append, "community")
    else:
        assert api.authorize(community_cfg, lines.append, "community") == "urn:li:person:app2id"
        assert any(logged in line for line in lines)
    assert community_cfg.community_tokens_file.exists() is saved


def test_status_shows_community_token_only_when_configured(community_cfg, capsys):
    community_cfg.community_tokens_file.write_text('{"access_expires_at": "2999-01-01T00:00:00"}')
    cli.cmd_status(community_cfg)
    assert "Community access token valid" in capsys.readouterr().out


def test_authorize_with_a_page_asks_for_the_page_scope_and_saves_it(community_cfg, login, monkeypatch):
    community_cfg.config_path.write_text(community_cfg.config_path.read_text()
                                         + '[pages.acme]\norganization = "urn:li:organization:1"\n')
    cfg = load_config(str(community_cfg.config_path))
    cfg.env_file.write_text(COMMUNITY_ENV)
    monkeypatch.setattr(api.requests.Session, "request", only_me(Reply(200, {"id": "me1"})))
    api.authorize(cfg, lambda _m: None, "community")
    query = urllib.parse.parse_qs(urllib.parse.urlparse(login["urls"][0]).query)
    assert query["scope"] == [COMMUNITY_SCOPES + " w_organization_social"]
    assert api.has_page_scope(api.read_tokens(cfg, "community"))
