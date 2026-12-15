"""Everything that talks to LinkedIn: OAuth, tokens, image, video and document upload, the post itself."""
from __future__ import annotations

import datetime as dt
import http.server
import json
import os
import secrets
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any, Callable

import requests

from . import quota
from .config import PAGE_SCOPE, Config

AUTH_URL = "https://www.linkedin.com/oauth/v2/authorization"
TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
USERINFO_URL = "https://api.linkedin.com/v2/userinfo"
ME_URL = "https://api.linkedin.com/v2/me"
POSTS_URL = "https://api.linkedin.com/rest/posts"
SOCIAL_ACTIONS_URL = "https://api.linkedin.com/rest/socialActions"
IMAGES_URL = "https://api.linkedin.com/rest/images"
VIDEOS_URL = "https://api.linkedin.com/rest/videos"
VIDEO_READY_SECONDS = 15 * 60
VIDEO_POLL_SECONDS = 5
DOCUMENTS_URL = "https://api.linkedin.com/rest/documents"
DOCUMENT_READY_SECONDS = 10 * 60
DOCUMENT_POLL_SECONDS = 5
SCOPES = "openid profile w_member_social"

APPS = ("main", "community", "portability")
# The main keys are never read for the community app, so a LINKEDIN_CLIENT_ID in the environment
# cannot send its login to the wrong app.
CREDENTIAL_KEYS = {"main": ("LINKEDIN_CLIENT_ID", "LINKEDIN_CLIENT_SECRET"),
                   "community": ("LINKEDIN_COMMUNITY_CLIENT_ID", "LINKEDIN_COMMUNITY_CLIENT_SECRET"),
                   "portability": ("LINKEDIN_PORTABILITY_CLIENT_ID", "LINKEDIN_PORTABILITY_CLIENT_SECRET")}

Log = Callable[[str], None]


class PublisherError(Exception):
    """Something failed that a person has to look at. The message says what."""


class PreflightRejected(PublisherError):
    """The text would still contain an unescaped reserved character. Not sent."""


class PublishUncertain(PublisherError):
    """LinkedIn may have created the post, but there is no clear answer.

    A timeout, a lost connection, a server error, a success without a usable post id, or any other
    answer that is neither a success nor a clear refusal. Retrying automatically could post the same
    text twice, so the tool never does."""


def refuse_in_a_test_run() -> None:
    """A test run never posts or comments: pytest sets PYTEST_CURRENT_TEST while a test runs. A test
    of a related script once posted for real, because only one function of the network was faked."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        raise PublisherError("Refusing to send to LinkedIn from a test run (PYTEST_CURRENT_TEST is set). "
                             "Nothing was sent.")


# ------------------------------------------------------------------ credentials

def community_call(cfg: Config, kind: str, method: str, url: str, **kwargs: Any) -> requests.Response:
    """The one way to send a request with the community token: counted first (an attempt counts), then sent.
    ``method`` is get, post or put. Main-token calls do not come here."""
    quota.count(cfg, kind)
    return getattr(requests, method)(url, **kwargs)


class CountedSession(requests.Session):
    """A session for a post as a page (community token): every request is counted first."""

    def __init__(self, cfg: Config, kind: str):
        super().__init__()
        self._cfg, self._kind = cfg, kind

    def request(self, method, url, *args, **kwargs):  # type: ignore[override]
        quota.count(self._cfg, self._kind)
        return super().request(method, url, *args, **kwargs)


def load_credentials(cfg: Config, app: str = "main") -> dict[str, str]:
    """Read the .env file; real environment variables win over it."""
    creds: dict[str, str] = {}
    if cfg.env_file.exists():
        for raw in cfg.env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            creds[key.strip()] = value.strip().strip('"').strip("'")
    keys = CREDENTIAL_KEYS[app]
    for key in (*keys, "LINKEDIN_API_VERSION"):
        if os.environ.get(key):
            creds[key] = os.environ[key]
    for required in keys:
        if not creds.get(required):
            raise PublisherError(f"{required} is missing. Put it in {cfg.env_file} "
                                 "or in the environment. See README, 'Set up LinkedIn'.")
    return creds


def client_pair(creds: dict[str, str], app: str) -> tuple[str, str]:
    """The client id and secret of an app, taken from the keys that belong to it."""
    client_id, client_secret = CREDENTIAL_KEYS[app]
    return creds[client_id], creds[client_secret]


def auth_command(app: str) -> str:
    return "linkedin-publisher auth" + (f" --app {app}" if app != "main" else "")


def tokens_path(cfg: Config, app: str = "main") -> Path:
    if app == "main":
        return cfg.tokens_file
    if app == "portability":
        if cfg.portability_tokens_file is None:
            raise PublisherError("The portability app is not configured. Add a [portability] section "
                                 "to the config file. See README, 'Download your own LinkedIn data'.")
        return cfg.portability_tokens_file
    if cfg.community_tokens_file is None:
        raise PublisherError("The community app is not configured. Add a [community] section "
                             "to the config file. See README, 'Community Management API'.")
    return cfg.community_tokens_file


def api_version(cfg: Config, creds: dict[str, str]) -> str:
    return creds.get("LINKEDIN_API_VERSION") or cfg.api_version


def oauth_failure(what: str, status: int, app: str) -> PublisherError:
    """An OAuth step that failed. The message is fixed: the category, the HTTP status and what to do.
    Nothing the server or the browser sent back is shown, because it can repeat a token or a secret."""
    return PublisherError(f"{what} failed (HTTP {status}). Run '{auth_command(app)}' again. "
                          "The answer of LinkedIn is not shown.")


def check_token_app(tokens: dict[str, Any], app: str, where: str = "this token", use: bool = False) -> None:
    """A saved token names the app it belongs to. A token of another app is refused, so it is never
    sent to the endpoint of this one. ``use`` is for a token about to be sent or refreshed: the
    portability app then accepts only a token that names it, because a token without a name could be a
    publishing token copied there, and nothing in it proves otherwise. Main and community tokens saved
    before the name was recorded still pass, as they never go to the portability endpoint."""
    owner = tokens.get("app")
    if owner is None and use and app == "portability":
        raise PublisherError(f"{where} does not say which app it belongs to, so it is not used for the "
                             f"portability app. Nothing was sent. Run '{auth_command(app)}' to sign in again.")
    if owner is not None and owner != app:
        raise PublisherError(f"{where} belongs to the {owner} app, not the {app} app. Nothing was sent. "
                             f"Run '{auth_command(app)}'.")


def read_tokens(cfg: Config, app: str = "main") -> dict[str, Any]:
    path = tokens_path(cfg, app)
    if not path.exists():
        raise PublisherError(f"No tokens yet. Run: {auth_command(app)}")
    tokens = json.loads(path.read_text(encoding="utf-8"))
    check_token_app(tokens, app, f"The token file {path}", use=True)
    return tokens


def write_tokens(cfg: Config, data: dict[str, Any], app: str = "main") -> None:
    path = tokens_path(cfg, app)
    if path.exists():
        try:
            check_token_app(json.loads(path.read_text(encoding="utf-8")), app, f"The token file {path}")
        except ValueError:
            pass
    path.write_text(json.dumps({**data, "app": app}, indent=2), encoding="utf-8")
    path.chmod(0o600)


def token_days_left(cfg: Config, now: dt.datetime | None = None, app: str = "main") -> float | None:
    """Days until the access token expires, or None when there is no token."""
    path = tokens_path(cfg, app)
    if not path.exists():
        return None
    expires = json.loads(path.read_text(encoding="utf-8")).get("access_expires_at")
    if not expires:
        return None
    now = now or dt.datetime.now()
    return (dt.datetime.fromisoformat(expires) - now).total_seconds() / 86400


def parse_me(body: dict[str, Any]) -> str:
    member_id = body.get("id") if isinstance(body, dict) else None
    if not isinstance(member_id, str) or not member_id:
        raise PublisherError("No member id in the /v2/me response.")
    return f"urn:li:person:{member_id}"


def _name(*parts: Any) -> str:
    return " ".join(" ".join(str(p) for p in parts if p).split())


def check_same_account(cfg: Config, community_name: str, log: Log) -> None:
    """Compare the two logins by display name. Person ids differ per LinkedIn app, so the
    community URN never equals the main one, even for the same member."""
    main_token = (json.loads(cfg.tokens_file.read_text(encoding="utf-8")).get("access_token")
                  if cfg.tokens_file.exists() and community_name else None)
    try:
        who = requests.get(USERINFO_URL, headers={"Authorization": f"Bearer {main_token}"},
                           timeout=30) if main_token else None
    except requests.RequestException:
        who = None
    if who is None or who.status_code != 200:
        log("The account could not be cross-checked against the main token.")
        return
    body = who.json()
    main_name = _name(body.get("name")) or _name(body.get("given_name"), body.get("family_name"))
    if main_name.casefold() != community_name.casefold():
        raise PublisherError(f"The browser was signed in to a different LinkedIn account: "
                             f"{community_name!r}, but the main token is for {main_name!r}. "
                             "The community token was not saved.")


# -------------------------------------------------------------------------- auth

def authorize(cfg: Config, log: Log = print, app: str = "main") -> str:
    """Browser login. Returns the author URN and writes the token file of the chosen app."""
    creds = load_credentials(cfg, app)
    client_id, client_secret = client_pair(creds, app)
    scopes = {"main": SCOPES, "community": cfg.community_scopes, "portability": cfg.portability_scopes}[app]
    tokens_path(cfg, app)
    redirect_uri = f"http://localhost:{cfg.redirect_port}/callback"
    state = secrets.token_urlsafe(16)
    url = f"{AUTH_URL}?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": client_id,
        "redirect_uri": redirect_uri, "state": state, "scope": scopes,
    })

    result: dict[str, str] = {}

    class Callback(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            result.update(urllib.parse.parse_qsl(parsed.query))
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<html><body style='font-family:system-ui;padding:3rem'>"
                             b"<h2>Done.</h2><p>You can close this tab and go back to the terminal.</p>"
                             b"</body></html>")

        def log_message(self, *_args: Any) -> None:
            return

    server = http.server.HTTPServer(("localhost", cfg.redirect_port), Callback)
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    log("Opening LinkedIn in your browser. Sign in and allow access.")
    log(f"If nothing opens, paste this URL yourself:\n\n{url}\n")
    webbrowser.open(url)
    thread.join(timeout=300)
    server.server_close()

    if not result:
        raise PublisherError("No callback received within 5 minutes.")
    if result.get("state") != state:
        raise PublisherError("State did not match. Aborted.")
    if "error" in result:
        raise PublisherError("LinkedIn did not complete the sign-in (the answer is not shown, it can hold "
                             f"secrets). Run '{auth_command(app)}' again.")
    if not result.get("code"):
        raise PublisherError("No authorization code received.")

    resp = requests.post(TOKEN_URL, data={
        "grant_type": "authorization_code", "code": result["code"],
        "redirect_uri": redirect_uri,
        "client_id": client_id, "client_secret": client_secret,
    }, timeout=30)
    if resp.status_code != 200:
        raise oauth_failure("The token exchange", resp.status_code, app)
    payload = _token_payload(resp, app)

    if app == "portability":
        # The portability scope reads the member's own data and nothing else: there is no profile call
        # to ask who signed in, and the token is only ever used for that member's own data.
        author = ""
    else:
        author = _identify(cfg, app, payload, log)
    _save_login(cfg, app, payload, scopes, author, log)
    return author


def _token_payload(resp: Any, app: str) -> dict[str, Any]:
    """The JSON of a successful token answer, with an access token in it."""
    try:
        payload = resp.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict) or not isinstance(payload.get("access_token"), str) \
            or not payload["access_token"]:
        raise PublisherError(f"LinkedIn answered without an access_token. Run '{auth_command(app)}' again.")
    return payload


def _identify(cfg: Config, app: str, payload: dict[str, Any], log: Log) -> str:
    community = app == "community"
    headers = {"Authorization": f"Bearer {payload['access_token']}"}
    if community:
        who = community_call(cfg, "verify", "get", ME_URL, headers=headers, timeout=30)
    else:
        who = requests.get(USERINFO_URL, headers=headers, timeout=30)
    if who.status_code != 200:
        raise PublisherError(f"{'/v2/me' if community else 'userinfo'} failed (HTTP {who.status_code}). "
                             + ("Does the community app have the r_basicprofile scope?" if community else
                                "Is 'Sign In with LinkedIn using OpenID Connect' added to your app?")
                             + " The answer of LinkedIn is not shown.")
    if community:
        me = who.json()
        author = parse_me(me)
        name = _name(me.get("localizedFirstName"), me.get("localizedLastName"))
        check_same_account(cfg, name, log)
        log(f"Signed in as: {name or author}")
    else:
        member_id = who.json().get("sub")
        if not member_id:
            raise PublisherError("No member id in the userinfo response.")
        author = f"urn:li:person:{member_id}"
    return author


def _save_login(cfg: Config, app: str, payload: dict[str, Any], scopes: str, author: str, log: Log) -> None:
    now = dt.datetime.now()
    write_tokens(cfg, {
        "access_token": payload["access_token"],
        "access_expires_at": (now + dt.timedelta(seconds=payload.get("expires_in", 0))).isoformat(),
        "refresh_token": payload.get("refresh_token", ""),
        "refresh_expires_at": (now + dt.timedelta(seconds=payload["refresh_token_expires_in"])).isoformat()
        if payload.get("refresh_token_expires_in") else "",
        "author_urn": author,
        "scope": payload.get("scope") or scopes,     # what posting as a page is checked against
        "obtained_at": now.isoformat(),
    }, app)
    log(f"Tokens saved to {tokens_path(cfg, app)}." + (f" Author: {author}" if author else ""))
    if not payload.get("refresh_token"):
        days = payload.get("expires_in", 0) // 86400
        log(f"No refresh token was issued. The access token lasts about {days} days. "
            f"After that, run '{auth_command(app)}' again.")


def ensure_access_token(cfg: Config, creds: dict[str, str], tokens: dict[str, Any],
                        log: Log = print, app: str = "main") -> dict[str, Any]:
    """Refresh the access token when it expires within a day and a refresh token exists."""
    check_token_app(tokens, app, use=True)
    expires = tokens.get("access_expires_at")
    if expires:
        try:
            if dt.datetime.fromisoformat(expires) - dt.datetime.now() > dt.timedelta(days=1):
                return tokens
        except ValueError:
            pass
    if not tokens.get("refresh_token"):
        raise PublisherError("The access token has expired or expires within a day, and there is "
                             f"no refresh token. Run '{auth_command(app)}' again.")
    client_id, client_secret = client_pair(creds, app)
    resp = requests.post(TOKEN_URL, data={
        "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
        "client_id": client_id, "client_secret": client_secret,
    }, timeout=30)
    if resp.status_code != 200:
        raise oauth_failure("Refresh", resp.status_code, app)
    payload = _token_payload(resp, app)
    tokens["access_token"] = payload["access_token"]
    tokens["access_expires_at"] = (
        dt.datetime.now() + dt.timedelta(seconds=payload.get("expires_in", 0))).isoformat()
    if payload.get("refresh_token"):
        tokens["refresh_token"] = payload["refresh_token"]
    write_tokens(cfg, tokens, app)
    log("Access token refreshed.")
    return tokens


# ------------------------------------------------------------------------- posts

def build_post_payload(author: str, commentary: str, media_urn: str | None = None,
                       alt_text: str | None = None, title: str | None = None) -> dict[str, Any]:
    """The JSON body for POST /rest/posts. Pure, so it can be tested."""
    payload: dict[str, Any] = {
        "author": author,
        "commentary": commentary,
        "visibility": "PUBLIC",
        "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [],
                         "thirdPartyDistributionChannels": []},
        "lifecycleState": "PUBLISHED",
        "isReshareDisabledByAuthor": False,
    }
    if media_urn and media_urn.startswith(("urn:li:video:", "urn:li:document:")):
        media: dict[str, str] = {"id": media_urn}
        if title:
            media["title"] = title
        payload["content"] = {"media": media}
    elif media_urn:
        payload["content"] = {"media": {"id": media_urn, "altText": alt_text or ""}}
    return payload


def upload_image(session: requests.Session, author: str, image_path: Path) -> str:
    init = session.post(f"{IMAGES_URL}?action=initializeUpload",
                        json={"initializeUploadRequest": {"owner": author}}, timeout=60)
    if init.status_code not in (200, 201):
        raise PublisherError(f"Starting the image upload failed ({init.status_code}): {init.text}")
    value = init.json()["value"]
    put = requests.put(value["uploadUrl"], data=image_path.read_bytes(),
                       headers={"Authorization": session.headers["Authorization"]}, timeout=180)
    if put.status_code not in (200, 201):
        raise PublisherError(f"Uploading the image failed ({put.status_code}): {put.text}")
    return str(value["image"])


def wait_until_available(session: requests.Session, status_url: str, kind: str,
                         ready_seconds: int, poll_seconds: float) -> None:
    """Poll a video or document until LinkedIn reports AVAILABLE.

    PROCESSING_FAILED and a timeout both raise, before any post is created."""
    deadline = time.monotonic() + ready_seconds
    while True:
        check = session.get(status_url, timeout=60)
        if check.status_code != 200:
            raise PublisherError(f"Could not read the {kind} status ({check.status_code}): {check.text}")
        info = check.json()
        status = info.get("status")
        if status == "AVAILABLE":
            return
        if status == "PROCESSING_FAILED":
            reason = info.get("processingFailureReason") or "no reason given"
            raise PublisherError(f"LinkedIn could not process the {kind}: {reason}")
        if time.monotonic() >= deadline:
            raise PublisherError(f"The {kind} was still {status} after {ready_seconds // 60} minutes. "
                                 "Nothing was posted. Try again later.")
        time.sleep(poll_seconds)


def upload_video(session: requests.Session, author: str, video_path: Path,
                 videos_url: str = VIDEOS_URL, ready_seconds: int = VIDEO_READY_SECONDS,
                 poll_seconds: float = VIDEO_POLL_SECONDS) -> str:
    """Upload an MP4 and wait until LinkedIn has processed it. Returns the video URN.

    LinkedIn hands out one upload URL per 4 MB part. Each part answers with an ETag,
    and finalizeUpload needs those ETags in the same order. A post that points at a
    video that is still processing is refused, so this waits for AVAILABLE. Nothing
    is posted until this returns, so every failure here is a clean one."""
    size = video_path.stat().st_size
    init = session.post(f"{videos_url}?action=initializeUpload",
                        json={"initializeUploadRequest": {"owner": author, "fileSizeBytes": size,
                                                          "uploadCaptions": False,
                                                          "uploadThumbnail": False}}, timeout=60)
    if init.status_code not in (200, 201):
        raise PublisherError(f"Starting the video upload failed ({init.status_code}): {init.text}")
    value = init.json()["value"]
    video_urn = str(value["video"])

    part_ids: list[str] = []
    with video_path.open("rb") as fh:
        for number, part in enumerate(value["uploadInstructions"], start=1):
            first, last = int(part["firstByte"]), int(part["lastByte"])
            fh.seek(first)
            put = requests.put(part["uploadUrl"], data=fh.read(last - first + 1),
                               headers={"Content-Type": "application/octet-stream"}, timeout=300)
            if put.status_code not in (200, 201):
                raise PublisherError(f"Uploading video part {number} failed ({put.status_code}): {put.text}")
            etag = put.headers.get("ETag", "").strip('"')
            if not etag:
                raise PublisherError(f"LinkedIn returned no ETag for video part {number}.")
            part_ids.append(etag)

    done = session.post(f"{videos_url}?action=finalizeUpload",
                        json={"finalizeUploadRequest": {"video": video_urn,
                                                        "uploadToken": value.get("uploadToken", ""),
                                                        "uploadedPartIds": part_ids}}, timeout=60)
    if done.status_code not in (200, 201):
        raise PublisherError(f"Finishing the video upload failed ({done.status_code}): {done.text}")

    wait_until_available(session, f"{videos_url}/{urllib.parse.quote(video_urn, safe='')}",
                         "video", ready_seconds, poll_seconds)
    return video_urn


def upload_document(session: requests.Session, author: str, document_path: Path,
                    documents_url: str = DOCUMENTS_URL, ready_seconds: int = DOCUMENT_READY_SECONDS,
                    poll_seconds: float = DOCUMENT_POLL_SECONDS) -> str:
    """Upload a PDF and wait until LinkedIn has processed it. Returns the document URN.

    One upload URL for the whole file, the way an image goes up. LinkedIn then turns
    the pages into the carousel people swipe through. This waits for AVAILABLE, so a
    post never points at a document that failed. Nothing is posted until this
    returns, so every failure here is a clean one."""
    init = session.post(f"{documents_url}?action=initializeUpload",
                        json={"initializeUploadRequest": {"owner": author}}, timeout=60)
    if init.status_code not in (200, 201):
        raise PublisherError(f"Starting the document upload failed ({init.status_code}): {init.text}")
    value = init.json()["value"]
    document_urn = str(value["document"])
    put = requests.put(value["uploadUrl"], data=document_path.read_bytes(),
                       headers={"Authorization": session.headers["Authorization"]}, timeout=300)
    if put.status_code not in (200, 201):
        raise PublisherError(f"Uploading the document failed ({put.status_code}): {put.text}")

    wait_until_available(session, f"{documents_url}/{urllib.parse.quote(document_urn, safe='')}",
                         "document", ready_seconds, poll_seconds)
    return document_urn


def publish(cfg: Config, creds: dict[str, str], tokens: dict[str, Any], commentary: str,
            image: Path | None = None, alt_text: str | None = None,
            posts_url: str = POSTS_URL, video: Path | None = None, title: str | None = None,
            videos_url: str = VIDEOS_URL, document: Path | None = None,
            documents_url: str = DOCUMENTS_URL, author: str | None = None) -> str:
    """Post it. Returns the post URN. ``author`` is the organization URN of a page post, which then
    owns the media too; without it the post goes out as the member of the token."""
    from .littletext import find_unescaped

    leftover = find_unescaped(commentary)
    if leftover:
        raise PreflightRejected(
            f"unescaped reserved character ({', '.join(sorted(set(leftover)))}), not sent")

    refuse_in_a_test_run()
    # A page posts with the community token: every request of the session is counted. A member post is the main app.
    session = CountedSession(cfg, "page_post") if author else requests.Session()
    session.headers.update({
        "Authorization": f"Bearer {tokens['access_token']}",
        "LinkedIn-Version": api_version(cfg, creds),
        "X-Restli-Protocol-Version": "2.0.0",
        "Content-Type": "application/json",
    })
    author = author or tokens["author_urn"]
    if len([media for media in (image, video, document) if media]) > 1:
        raise PublisherError("A post carries one image, one video or one document, never two of them.")
    if video:
        media_urn: str | None = upload_video(session, author, video, videos_url)
    elif document:
        media_urn = upload_document(session, author, document, documents_url)
    else:
        media_urn = upload_image(session, author, image) if image else None
    try:
        resp = session.post(posts_url,
                            json=build_post_payload(author, commentary, media_urn, alt_text, title),
                            timeout=60)
    except requests.RequestException as exc:
        raise PublishUncertain(f"No clear answer from LinkedIn ({exc}). The post may be live.") from exc
    if resp.status_code == 426:
        raise PublisherError(f"LinkedIn no longer accepts API version {api_version(cfg, creds)}. "
                             "Set a newer LINKEDIN_API_VERSION (format YYYYMM) in your .env. "
                             f"Response: {resp.text}")
    if 400 <= resp.status_code < 500:
        raise PublisherError(f"LinkedIn refused the post ({resp.status_code}): {resp.text}")
    if resp.status_code >= 500:
        raise PublishUncertain(f"LinkedIn answered with a server error ({resp.status_code}). "
                               "The post may be live.")
    if resp.status_code not in (200, 201):
        raise PublishUncertain(f"LinkedIn answered with status {resp.status_code}, which is neither a success "
                               "nor a refusal. The post may be live.")
    urn = _post_id(resp)
    if not urn:
        raise PublishUncertain("LinkedIn accepted the post but returned no id. It is probably live.")
    return urn


def _post_id(resp: requests.Response) -> str:
    """The id of the new post in a successful answer, or "" when there is none that can be used.

    The header wins. In the body only a JSON object with a non-empty string ``id`` counts. A body
    that is a list, a string or a number is no id and not an error: the post is probably live, and the
    caller must treat the answer as unclear instead of as a failure."""
    header = resp.headers.get("x-restli-id")
    if header:
        return header
    if not resp.text:
        return ""
    try:
        body = resp.json()
    except ValueError:
        return ""
    identifier = body.get("id") if isinstance(body, dict) else None
    return identifier if isinstance(identifier, str) else ""


def community_problem(cfg: Config, now: dt.datetime | None = None) -> str | None:
    """Why the community token cannot place a comment at ``now``, or None when it can.

    It judges what placing the comment does (see ``ensure_access_token``). With a refresh token the access
    token is renewed when it is within a day of expiring, so the refresh token must still be valid. Without
    one, the access token must have more than a day left."""
    if cfg.community_tokens_file is None:
        return "the [community] section is missing from the configuration"
    if not cfg.community_tokens_file.exists():
        return f"there is no community token yet. Run: {auth_command('community')}"
    now = now or dt.datetime.now()
    try:
        tokens = read_tokens(cfg, "community")
        if not isinstance(tokens, dict):
            raise ValueError("not a JSON object")
        days = token_days_left(cfg, now, "community")
        refresh_expires = tokens.get("refresh_expires_at")
        refresh_ends = dt.datetime.fromisoformat(refresh_expires) if refresh_expires else None
    except (OSError, ValueError) as exc:
        return f"the community token file cannot be read ({exc}). Run: {auth_command('community')}"
    if tokens.get("refresh_token"):
        if refresh_ends is not None and refresh_ends <= now:
            return f"the community refresh token has expired. Run: {auth_command('community')}"
        return None
    if days is None or days <= 1:
        return f"the community token has expired or expires within a day, and there is no refresh token. Run: {auth_command('community')}"
    return None


def has_page_scope(tokens: dict[str, Any]) -> bool:
    """Whether the token was granted the scope that posting as a page needs. LinkedIn documents the scope
    of a token as space-delimited; a comma is accepted too. A token saved before 0.9.0 has no scope: no."""
    return PAGE_SCOPE in str(tokens.get("scope", "")).replace(",", " ").split()


def page_problem(cfg: Config, now: dt.datetime | None = None) -> str | None:
    """Why the community token cannot post as a page at ``now``, or None when it can.

    It follows the send path (``ensure_access_token``): an access token with more than a day left is used as
    it is, so a refresh token that expired next to it does not hold the post yet. With a day or less left,
    ``community_problem`` judges the token, as for a comment. A scheduled run asks this before it chooses its
    post, so a token that cannot be checked at all is a problem here and never an exception: it holds the
    page posts, and a post as the member still goes out."""
    try:
        days = token_days_left(cfg, now, "community")
        problem = None if days is not None and days > 1 else community_problem(cfg, now)
        if problem or has_page_scope(read_tokens(cfg, "community")):
            return problem
    except Exception as exc:        # a hand-edited time with a zone, a file gone between two reads, ...
        return f"the community token cannot be checked ({exc}). Run: {auth_command('community')}"
    return f"the community token was not granted {PAGE_SCOPE}. Run: {auth_command('community')}"


def build_comment_payload(author: str, post_urn: str, text: str) -> dict[str, Any]:
    """The JSON body for POST /rest/socialActions/{post urn}/comments. Pure, so it can be tested.

    The text goes in as it is. A comment is plain text: Little Text Format escaping is for the
    commentary of a post, and escaping here would show the backslashes."""
    return {"actor": author, "object": post_urn, "message": {"text": text}}


def build_reply_payload(author: str, activity_urn: str, parent_comment_urn: str, text: str) -> dict[str, Any]:
    """The JSON body of an answer, for POST /rest/socialActions/{comment urn}/comments. Pure, so it can be tested.

    ``object`` is the activity of the post, not its share: the URN of the comment is built on the activity.
    The text goes in as it is, as for a comment."""
    return {"actor": author, "object": activity_urn, "parentComment": parent_comment_urn, "message": {"text": text}}


def comments_url(post_urn: str) -> str:
    return f"{SOCIAL_ACTIONS_URL}/{urllib.parse.quote(post_urn, safe='')}/comments"


def comment_headers(cfg: Config, creds: dict[str, str], tokens: dict[str, Any]) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {tokens['access_token']}",
        "LinkedIn-Version": api_version(cfg, creds),
        "X-Restli-Protocol-Version": "2.0.0",
        "Content-Type": "application/json",
    }


def place_comment(cfg: Config, creds: dict[str, str], tokens: dict[str, Any], post_urn: str, text: str,
                  url: str | None = None, kind: str = "comment") -> str:
    """Comment on a post with the community token. Returns the comment id.

    Every answer that is neither a success nor a clear refusal raises PublishUncertain: the
    comment may be there, and the caller never sends it a second time by itself."""
    refuse_in_a_test_run()
    return _send_comment(cfg, creds, tokens, url or comments_url(post_urn),
                         build_comment_payload(tokens["author_urn"], post_urn, text), kind)


def place_reply(cfg: Config, creds: dict[str, str], tokens: dict[str, Any], activity_urn: str,
                parent_comment_urn: str, text: str) -> str:
    """Answer a comment with the community token. Returns the id of the answer. The answers of LinkedIn
    mean what they mean for place_comment. LinkedIn has one level of answers."""
    refuse_in_a_test_run()
    return _send_comment(cfg, creds, tokens, comments_url(parent_comment_urn),
                         build_reply_payload(tokens["author_urn"], activity_urn, parent_comment_urn, text))


def _send_comment(cfg: Config, creds: dict[str, str], tokens: dict[str, Any], url: str,
                  payload: dict[str, Any], kind: str = "comment") -> str:
    try:
        resp = community_call(cfg, kind, "post", url, headers=comment_headers(cfg, creds, tokens),
                              json=payload, timeout=60)
    except requests.RequestException as exc:
        raise PublishUncertain(f"No clear answer from LinkedIn ({exc}). The comment may be there.") from exc
    if resp.status_code == 426:
        raise PublisherError(f"LinkedIn no longer accepts API version {api_version(cfg, creds)}. "
                             f"Set a newer LINKEDIN_API_VERSION (format YYYYMM) in your .env. Response: {resp.text}")
    if 400 <= resp.status_code < 500:
        raise PublisherError(f"LinkedIn refused the comment ({resp.status_code}): {resp.text}")
    if resp.status_code not in (200, 201):
        raise PublishUncertain(f"LinkedIn answered with status {resp.status_code}, which is neither a success "
                               "nor a refusal. The comment may be there.")
    comment_id = _post_id(resp)
    if not comment_id:
        raise PublishUncertain("LinkedIn accepted the comment but returned no id. It is probably there.")
    return comment_id


COMMENT_PAGES = 50


def read_comments(cfg: Config, creds: dict[str, str], tokens: dict[str, Any], target_urn: str) -> list[Any]:
    """The comments under a post, or the answers under a comment: GET on the path a comment is placed on,
    every page. It sends nothing, and still refuses in a test run: it carries the token."""
    refuse_in_a_test_run()
    url, headers = comments_url(target_urn), comment_headers(cfg, creds, tokens)
    return collect_comments(lambda start: community_call(cfg, "read_comments", "get", url, headers=headers,
                                                         params={"start": start}, timeout=60))


def collect_comments(get_page: Callable[[int], Any]) -> list[Any]:
    """Every element of a list LinkedIn hands out in pages. ``get_page(start)`` asks for the page from ``start``.

    It stops at an empty page or at ``paging.total``. A 4xx raises PublisherError. Every other answer that is
    not a readable list raises PublishUncertain: a list that could not be read is never an empty one, or a
    comment that is there would be reported as missing."""
    found: list[Any] = []
    for _page in range(COMMENT_PAGES):
        try:
            resp = get_page(len(found))
        except requests.RequestException as exc:
            raise PublishUncertain(f"No clear answer from LinkedIn while reading the comments ({exc}).") from exc
        if 400 <= resp.status_code < 500:
            raise PublisherError(f"LinkedIn refused to list the comments ({resp.status_code}): {resp.text}")
        try:
            body = resp.json() if resp.status_code == 200 else None
        except ValueError:
            body = None
        elements = body.get("elements") if isinstance(body, dict) else None
        if not isinstance(elements, list):
            raise PublishUncertain(f"LinkedIn answered the list of comments with status {resp.status_code} "
                                   "and no readable list.")
        found += elements
        paging = body.get("paging")
        total = paging.get("total") if isinstance(paging, dict) else None
        if not elements or (isinstance(total, int) and len(found) >= total):
            return found
    raise PublishUncertain(f"The list of comments did not end after {COMMENT_PAGES} pages. Not all were read.")


def verify_online(cfg: Config) -> str:
    """Read-only check that the stored token works. Posts nothing."""
    tokens = read_tokens(cfg)
    resp = requests.get(USERINFO_URL, headers={"Authorization": f"Bearer {tokens['access_token']}"},
                        timeout=30)
    if resp.status_code == 401:
        raise PublisherError("LinkedIn rejects the token (401). Run 'linkedin-publisher auth' again.")
    if resp.status_code != 200:
        raise PublisherError(f"userinfo failed ({resp.status_code}): {resp.text}")
    member = f"urn:li:person:{resp.json().get('sub', '')}"
    if member != tokens.get("author_urn"):
        raise PublisherError(f"Token belongs to {member}, but posts would go out as "
                             f"{tokens.get('author_urn')}. Run 'auth' again.")
    return resp.json().get("name") or member


def post_url_for(post_urn: str) -> str:
    return f"https://www.linkedin.com/feed/update/{post_urn}/"
