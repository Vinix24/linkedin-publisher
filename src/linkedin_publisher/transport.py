"""The one module that imports ``requests``, so the day counter sees every send. A request that carries the community
token (the ``Authorization`` header of the session, never the URL) is counted in ``CountingAdapter.send``, the lowest
point a request passes: redirect follow-ups and uploads included. Everything else goes through ``send``, uncounted."""
from __future__ import annotations

from typing import Any

import requests
from requests.adapters import HTTPAdapter

from . import quota
from .config import Config

RequestException = requests.RequestException
Timeout = requests.Timeout
Response = requests.Response
Session = requests.Session


class CountingAdapter(HTTPAdapter):
    """Counts every sending whose Authorization header is the one of its session."""

    def __init__(self, cfg: Config, kind: str, session: Session):
        super().__init__()
        self._cfg, self._kind, self._session = cfg, kind, session

    def send(self, request, **kwargs):  # type: ignore[override]
        token = self._session.headers.get("Authorization")
        if token and request.headers.get("Authorization") == token:
            quota.count(self._cfg, self._kind)
        return super().send(request, **kwargs)


def community_session(cfg: Config, kind: str, authorization: str) -> Session:
    """A session for the community token (the whole header value); every sending that carries it counts as ``kind``."""
    session = requests.Session()
    session.headers["Authorization"] = authorization
    adapter = CountingAdapter(cfg, kind, session)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def community_call(cfg: Config, kind: str, method: str, url: str, **kwargs: Any) -> Response:
    """One request with the community token, which must be in ``headers['Authorization']``."""
    authorization = (kwargs.get("headers") or {}).get("Authorization")
    if not authorization:
        raise ValueError("a community call needs the Authorization header")
    return community_session(cfg, kind, authorization).request(method.upper(), url, **kwargs)


def plain_session() -> Session:
    return requests.Session()


def send(method: str, url: str, **kwargs: Any) -> Response:
    """A request without the community token, uncounted. ``method`` is get, post or put."""
    return getattr(requests, method)(url, **kwargs)
