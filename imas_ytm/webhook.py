"""Discord webhook delivery with rate-limit handling."""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import requests

log = logging.getLogger(__name__)

MAX_EMBEDS_PER_MESSAGE = 10
MAX_CONTENT_CHARS = 2000
# Never block a CI job for long on a rate limit: give up and let the pending queue retry next run.
MAX_SINGLE_WAIT_SEC = 60.0
MAX_TOTAL_WAIT_SEC = 120.0
API_VERSION = "v10"  # unversioned URLs get Discord's old default API and its legacy error format
_WEBHOOK_URL_RE = re.compile(
    r"https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api/(?:v\d+/)?webhooks/\d+/[\w-]+/?(?:\?[^\s]*)?"
)
_VERSION_RE = re.compile(r"/api/(?:v\d+/)?webhooks/")
_TOKEN_RE = re.compile(r"(webhooks/\d+/)[\w-]+")


def redact(text: str) -> str:
    """Hide webhook tokens: GitHub masks the secret only in the exact form it was stored in."""
    return _TOKEN_RE.sub(lambda m: m.group(1) + "***", text)


def validate_url(url: str, name: str = "DISCORD_WEBHOOK_URL") -> None:
    if not _WEBHOOK_URL_RE.fullmatch(url):
        raise ValueError(f"{name} does not look like a Discord webhook URL (https://discord.com/api/webhooks/<id>/<token>)")


class WebhookError(RuntimeError):
    """Raised when a webhook request fails (the message was not posted)."""

    def __init__(self, message: str, *, status: int | None = None, body: Any = None) -> None:
        super().__init__(redact(message))
        self.status = status  # HTTP status, if Discord answered
        self.body = body  # Discord's JSON error body, if any

    @property
    def webhook_unusable(self) -> bool:
        """The webhook itself is wrong (deleted, wrong token), not a passing problem."""
        return self.status in (401, 403, 404)

    @property
    def webhook_gone(self) -> bool:
        """The webhook was deleted or its token is wrong, so a GET on it shows when that is fixed.
        A 404 about something else (Unknown Channel: a deleted thread) is not."""
        if self.status == 401:
            return True
        if self.status not in (403, 404):
            return False
        code = self.body.get("code") if isinstance(self.body, dict) else None
        return code is None or code in (10015, 50027)  # Unknown Webhook, Invalid Webhook Token


# Refusals of what a message says rather than of the webhook: an empty message, automatic
# moderation (message, title), the harmful links filter.
MESSAGE_CODES = frozenset({50006, 200000, 200001, 240000})


class PayloadError(WebhookError):
    """Discord rejected the request body (HTTP 400/413)."""

    @property
    def message_specific(self) -> bool | None:
        """True if Discord blames the embeds/content of this message, False if it blames the
        webhook request itself (username, avatar_url, forum channel without thread_name, ...),
        None if the response does not say."""
        if self.status == 413:
            return True
        if not isinstance(self.body, dict):
            return None
        if self.body.get("code") in MESSAGE_CODES:
            return True
        errors = self.body.get("errors")
        if isinstance(errors, dict) and errors:
            return all(key in ("embeds", "content") for key in errors)
        if "code" not in self.body and "message" not in self.body and self.body:
            # Legacy (pre-v8) shape: {"embeds": ["0"]}, {"username": ["..."]}
            return all(key in ("embeds", "embed", "content") for key in self.body)
        return False


def _retry_after_seconds(resp: requests.Response) -> float:
    """Seconds to wait after a 429, from the JSON body or the Retry-After header."""
    try:
        body = resp.json()
        if isinstance(body, dict) and body.get("retry_after") is not None:
            return max(float(body["retry_after"]), 0.5)
    except ValueError:
        pass
    header = resp.headers.get("Retry-After")
    try:
        return max(float(header), 0.5) if header else 5.0
    except ValueError:
        return 5.0


class DiscordWebhook:
    """Minimal Discord webhook client.

    Honors 429 ``retry_after`` and the ``X-RateLimit-*`` bucket headers so a
    burst of notifications (e.g. a large album drop) is delivered in order
    without being dropped.
    """

    def __init__(
        self,
        url: str,
        *,
        username: str | None = None,
        avatar_url: str | None = None,
        session: requests.Session | None = None,
        max_retries: int = 6,
        timeout: float = 20.0,
        name: str = "DISCORD_WEBHOOK_URL",
    ) -> None:
        validate_url(url, name)
        self.url = _VERSION_RE.sub(f"/api/{API_VERSION}/webhooks/", url, count=1)
        self.username = username
        self.avatar_url = avatar_url
        self.session = session or requests.Session()
        self.max_retries = max_retries
        self.timeout = timeout

    def check(self) -> bool | None:
        """Whether the webhook exists, without posting anything (GET returns its settings):
        True, False (deleted or wrong token: 401/403/404) or None (could not tell)."""
        try:
            resp = self.session.get(self.url, timeout=self.timeout)
        except requests.RequestException:
            return None
        if resp.status_code in (401, 403, 404):
            return False
        return True if resp.status_code < 300 else None

    def send(self, *, content: str | None = None, embeds: list[dict[str, Any]] | None = None,
             allow_mentions: bool = False) -> None:
        if not content and not embeds:
            return
        if embeds and len(embeds) > MAX_EMBEDS_PER_MESSAGE:
            raise ValueError(f"at most {MAX_EMBEDS_PER_MESSAGE} embeds per message")

        payload: dict[str, Any] = {
            # Never ping anyone unless the operator explicitly configured a mention.
            "allowed_mentions": {"parse": ["roles", "users", "everyone"] if allow_mentions else []},
        }
        if content:
            payload["content"] = content[:MAX_CONTENT_CHARS]
        if embeds:
            payload["embeds"] = embeds
        if self.username:
            payload["username"] = self.username
        if self.avatar_url:
            payload["avatar_url"] = self.avatar_url

        waited = 0.0
        for attempt in range(self.max_retries + 1):
            try:
                resp = self.session.post(self.url, json=payload, params={"wait": "true"}, timeout=self.timeout)
            except requests.RequestException as exc:
                if attempt >= self.max_retries:
                    # The exception text contains the request URL, token included: never pass it on,
                    # not even as the cause of a traceback.
                    raise WebhookError(f"network error posting to Discord: {type(exc).__name__}") from None
                time.sleep(min(2 ** attempt, 30))
                continue

            if resp.status_code == 429:
                wait = _retry_after_seconds(resp)
                if wait > MAX_SINGLE_WAIT_SEC or waited + wait > MAX_TOTAL_WAIT_SEC:
                    raise WebhookError(f"Discord rate limit too long ({wait:.0f}s); will retry on the next run")
                log.warning("Discord rate limited; retrying in %.1fs", wait)
                time.sleep(wait)
                waited += wait
                continue
            if resp.status_code >= 500:
                if attempt >= self.max_retries:
                    raise WebhookError(f"Discord {resp.status_code}: {resp.text[:300]}", status=resp.status_code)
                time.sleep(min(2 ** attempt, 30))
                continue
            if resp.status_code in (400, 413):
                try:
                    body = resp.json()
                except ValueError:
                    body = None
                raise PayloadError(f"Discord {resp.status_code}: {resp.text[:500]}", status=resp.status_code, body=body)
            if resp.status_code >= 400:
                # 401/403/404: the webhook itself is unusable (deleted, wrong token).
                try:
                    body = resp.json()
                except ValueError:
                    body = None
                raise WebhookError(f"Discord {resp.status_code}: {resp.text[:500]}", status=resp.status_code, body=body)

            # Respect the bucket proactively so the next call does not hit 429.
            if resp.headers.get("X-RateLimit-Remaining") == "0":
                try:
                    reset_after = float(resp.headers.get("X-RateLimit-Reset-After", "1"))
                except ValueError:
                    reset_after = 1.0
                time.sleep(min(max(reset_after, 0.0), 10.0))
            return

        raise WebhookError("gave up after repeated Discord rate limits")
