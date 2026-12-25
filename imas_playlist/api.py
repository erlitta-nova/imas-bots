"""The few calls to the official YouTube Data API (v3) that the playlist needs, and its OAuth tokens.

Costs a day (2026-12): 100 searches; 10,000 units for everything else, of which adding a song takes 50 and
reading 1. Both start again at midnight Pacific time.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

import requests

log = logging.getLogger(__name__)

API = "https://www.googleapis.com/youtube/v3/"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/youtube"
UNITS_ADD, UNITS_READ = 50, 1

QUOTA = frozenset({"quotaExceeded", "dailyLimitExceeded"})
SLOW_DOWN = frozenset({"rateLimitExceeded", "userRateLimitExceeded"})


class ApiError(RuntimeError):
    """Google refused a request, or did not answer it (``status`` 0)."""

    def __init__(self, status: int, reason: str, message: str = "") -> None:
        super().__init__(f"{status or '応答なし'} {reason}: {message}"[:300])
        self.status = status
        self.reason = reason

    @property
    def quota(self) -> bool:
        """Today's allowance is used up."""
        return self.reason in QUOTA or "per day" in str(self)

    @property
    def passing(self) -> bool:
        """Worth trying again later, unchanged. A write may have been carried out all the same."""
        return not self.quota and (
            self.status in (0, 409, 429) or self.status >= 500 or self.reason in SLOW_DOWN)


class LoginNeeded(ApiError):
    """The saved permission is no longer valid: the owner has to log in again."""


def _error(response: requests.Response) -> ApiError:
    try:
        body = response.json()
    except ValueError:
        body = {}
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        details = error.get("errors") or [{}]
        return ApiError(response.status_code, str(details[0].get("reason") or error.get("status") or "unknown"),
                        str(error.get("message") or ""))
    description = str(body.get("error_description") or "") if isinstance(body, dict) else ""
    return ApiError(response.status_code, str(error or "unknown"), description)


def token_request(session: requests.Session, fields: dict[str, str]) -> dict[str, Any]:
    try:
        response = session.post(TOKEN_URL, data=fields, timeout=20)
    except requests.RequestException as exc:
        raise ApiError(0, type(exc).__name__) from None  # (its text may quote the request)
    if response.status_code != 200:
        error = _error(response)
        if error.reason in ("invalid_grant", "invalid_client", "unauthorized_client", "deleted_client"):
            # (401 whatever Google answered: a 400 would look like an answer about a search or a video)
            raise LoginNeeded(401, error.reason, str(error))
        raise error
    return dict(response.json())


class YouTubeApi:
    def __init__(self, credentials: dict[str, str], *, session: requests.Session | None = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> None:
        self._credentials = credentials
        self._session = session or requests.Session()
        self._sleep = sleep
        self._clock = clock
        self._token = ""
        self._token_until = 0.0

    def _access_token(self) -> str:
        if not self._token or self._clock() >= self._token_until:
            answer = token_request(self._session, {
                "client_id": self._credentials["client_id"], "client_secret": self._credentials["client_secret"],
                "refresh_token": self._credentials["refresh_token"], "grant_type": "refresh_token"})
            self._token = str(answer["access_token"])
            self._token_until = self._clock() + float(answer.get("expires_in") or 3600) - 120
        return self._token

    def _call(self, method: str, path: str, params: dict[str, Any], body: dict[str, Any] | None = None) -> dict[str, Any]:
        headers = {"Authorization": "Bearer " + self._access_token()}
        try:
            response = self._session.request(method, API + path, params=params, json=body, headers=headers, timeout=20)
        except requests.RequestException as exc:
            raise ApiError(0, type(exc).__name__) from None
        if response.status_code >= 300:
            raise _error(response)
        try:
            return dict(response.json())
        except ValueError:
            raise ApiError(0, "unreadable answer") from None

    def _read(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        try:
            return self._call("GET", path, params)
        except ApiError as exc:
            if not exc.passing:
                raise
            log.info("asking again: %s", exc)
            self._sleep(3)
            return self._call("GET", path, params)

    def search(self, query: str) -> list[str]:
        """The IDs of the music videos and songs found (never asked again by itself: 100 searches a day)."""
        answer = self._call("GET", "search", {
            "part": "id", "type": "video", "videoCategoryId": "10", "maxResults": 50, "regionCode": "JP",
            "relevanceLanguage": "ja", "q": query})
        ids = [(item.get("id") or {}).get("videoId") for item in answer.get("items") or []]
        return [str(i) for i in ids if i]

    def contains(self, playlist_id: str, video_id: str) -> bool:
        answer = self._read("playlistItems", {"part": "id", "playlistId": playlist_id, "videoId": video_id})
        return bool(answer.get("items"))

    def add(self, playlist_id: str, video_id: str) -> None:
        self._call("POST", "playlistItems", {"part": "snippet"}, {
            "snippet": {"playlistId": playlist_id, "resourceId": {"kind": "youtube#video", "videoId": video_id}}})

    def create_playlist(self, title: str, privacy: str) -> str:
        answer = self._call("POST", "playlists", {"part": "snippet,status"}, {
            "snippet": {"title": title, "defaultLanguage": "ja"}, "status": {"privacyStatus": privacy}})
        return str(answer["id"])

    def own_playlists(self) -> dict[str, str]:
        """{ID: title} of the playlists of the account."""
        found: dict[str, str] = {}
        params: dict[str, Any] = {"part": "snippet", "mine": "true", "maxResults": 50}
        while True:
            answer = self._read("playlists", params)
            for item in answer.get("items") or []:
                found[str(item["id"])] = str((item.get("snippet") or {}).get("title") or "")
            if not answer.get("nextPageToken"):
                return found
            params = {**params, "pageToken": answer["nextPageToken"]}
