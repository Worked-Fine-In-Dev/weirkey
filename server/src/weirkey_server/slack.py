"""Slack approvals: post pending requests to a channel and verify Slack's signed callbacks."""

import hashlib
import hmac
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from weirkey_server.models import AccessRequest, Actor, System
from weirkey_server.schemas import is_hidden

log = logging.getLogger(__name__)

APPROVE_ACTION = "weirkey_approve"
DENY_ACTION = "weirkey_deny"
MAX_CLOCK_SKEW_SECONDS = 300
SECTION_LIMIT = 3000  # Slack rejects the whole message if a section's text is longer.


def external_id(user_id: str) -> str:
    """The `external_id` an actor needs so Weirkey knows which Slack user it is."""
    return f"slack:{user_id}"


def verify_signature(
    secret: str, timestamp: str, body: bytes, signature: str, now: float | None = None
) -> bool:
    """Check Slack's v0 request signature and reject replays older than five minutes."""
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs((now if now is not None else time.time()) - ts) > MAX_CLOCK_SKEW_SECONDS:
        return False
    base = b"v0:" + timestamp.encode() + b":" + body
    expected = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def escape(text: str) -> str:
    """Escape Slack mrkdwn control characters so request text can't ping @channel or link."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def one_line(text: str) -> str:
    """Show line breaks and other hidden characters as escapes, so text can't add lines."""
    return "".join(c.encode("unicode_escape").decode() if is_hidden(c) else c for c in text)


def duration_text(seconds: int) -> str:
    """Exact duration: whole minutes when they divide evenly, else seconds."""
    return f"{seconds // 60} min" if seconds % 60 == 0 else f"{seconds} s"


def clip(escaped: str, limit: int) -> str:
    """Shorten escaped text to `limit` characters without cutting an `&amp;`-style entity."""
    if len(escaped) <= limit:
        return escaped
    return re.sub(r"&[a-z]*$", "", escaped[: limit - 1]) + "…"


@dataclass(frozen=True)
class ApprovalCard:
    """What approvers see, copied out of the ORM so it can be sent after the session closes."""

    request_id: str
    requester: str
    on_behalf_of: str | None
    text: str | None
    system: str | None
    scope: dict[str, Any] | None
    reasons: list[str]

    @classmethod
    def from_request(cls, req: AccessRequest) -> "ApprovalCard":
        def name(a: Actor | None) -> str | None:
            return a.name if a else None

        system: System | None = req.system
        return cls(
            request_id=req.id,
            requester=req.requester.name,
            on_behalf_of=name(req.on_behalf_of),
            text=req.raw_text,
            system=f"{system.name} ({system.environment})" if system else None,
            scope=req.scope,
            reasons=list(req.decisions[-1].reasons) if req.decisions else [],
        )

    def summary(self) -> str:
        who = clip(escape(one_line(self.requester)), 100)
        if self.on_behalf_of:
            who += f" for {clip(escape(one_line(self.on_behalf_of)), 100)}"
        return f"Approval needed: request from {who}"

    def blocks(self) -> list[dict[str, Any]]:
        lines = [f"*{self.summary()}*"]
        complete = True

        def show(text: str, limit: int) -> str:
            nonlocal complete
            full = escape(one_line(text))
            shown = clip(full, limit)
            complete = complete and shown == full
            return shown

        if self.system:
            lines.append(f"*System:* {clip(escape(one_line(self.system)), 200)}")
        if self.scope:
            resources = ", ".join(str(r) for r in self.scope.get("resources", []))
            action = show(str(self.scope.get("action")), 200)
            lines.append(f"*Action:* `{action}` on {show(resources, 600)}")
            seconds = int(self.scope.get("duration_seconds", 0))
            lines.append(f"*Duration:* {duration_text(seconds)}")
            if params := self.scope.get("params"):
                lines.append(f"*Params:* `{show(str(params), 600)}`")
        if self.reasons:
            lines.append("*Policy:* " + clip(escape(one_line("; ".join(self.reasons))), 1000))
        lines.append(f"Request `{self.request_id}`")
        if not complete:
            # Approvers must see all they approve, so a clipped scope can only be denied here.
            lines.append(
                "_The scope is too long to show here. Review it with "
                f"`weirkey show {self.request_id}` and approve from the CLI._"
            )
        blocks: list[dict[str, Any]] = [_section("\n".join(lines))]
        if self.text:
            # Requester text gets its own block on one line, so it can't pose as the details.
            wrote = clip(escape(" ".join(self.text.split())), SECTION_LIMIT - 100)
            blocks.append(_section(f"*Requester wrote:*\n> {wrote}"))
        buttons = [
            {
                "type": "button",
                "action_id": APPROVE_ACTION,
                "text": {"type": "plain_text", "text": "Approve"},
                "style": "primary",
                "value": self.request_id,
            },
            {
                "type": "button",
                "action_id": DENY_ACTION,
                "text": {"type": "plain_text", "text": "Deny"},
                "style": "danger",
                "value": self.request_id,
            },
        ]
        if not complete:
            buttons = buttons[1:]
        return [*blocks, {"type": "actions", "block_id": "weirkey_approval", "elements": buttons}]


def _section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": clip(text, SECTION_LIMIT)}}


class Notifier(Protocol):
    def pending_approval(self, card: ApprovalCard) -> None: ...


class SlackClient:
    def __init__(
        self,
        token: str | None,
        api_url: str = "https://slack.com/api",
        timeout_seconds: float = 5.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._token = token
        self._api_url = api_url.rstrip("/")
        self._http = httpx.Client(timeout=timeout_seconds, transport=transport)

    @property
    def has_token(self) -> bool:
        return bool(self._token)

    def post_message(self, channel: str, text: str, blocks: list[dict[str, Any]]) -> None:
        if not self._token:
            raise RuntimeError("WEIRKEY_SLACK_BOT_TOKEN is not set")
        resp = self._http.post(
            f"{self._api_url}/chat.postMessage",
            headers={"Authorization": f"Bearer {self._token}"},
            json={"channel": channel, "text": text, "blocks": blocks},
        )
        resp.raise_for_status()
        body = resp.json()
        if not body.get("ok"):
            raise RuntimeError(f"Slack chat.postMessage failed: {body.get('error')}")

    def respond(self, response_url: str, message: dict[str, Any]) -> None:
        """Reply through an interaction's response_url, which needs no token."""
        self._http.post(response_url, json=message).raise_for_status()


class SlackNotifier:
    def __init__(self, client: SlackClient, channel: str) -> None:
        self.client = client
        self.channel = channel

    def pending_approval(self, card: ApprovalCard) -> None:
        # Runs after the request is committed; a Slack outage must not undo or fail it.
        try:
            self.client.post_message(self.channel, card.summary(), card.blocks())
        except Exception:
            log.exception("could not post approval for request %s to Slack", card.request_id)
