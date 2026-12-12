"""Slack callbacks: approval buttons and the `/weirkey` slash command.

Slack signs every callback with the app's signing secret; nothing here uses bearer tokens.
A Slack user acts as the Weirkey actor whose `external_id` is `slack:<user id>`.
"""

import json
import logging
from typing import Annotated, Any
from urllib.parse import parse_qs

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from weirkey_server import lifecycle
from weirkey_server.api.deps import SessionDep, SettingsDep, SlackDep
from weirkey_server.errors import WeirkeyError
from weirkey_server.models import Actor, ActorKind, ApprovalVerdict, RequestStatus
from weirkey_server.schemas import RequestCreate
from weirkey_server.slack import (
    APPROVE_ACTION,
    DENY_ACTION,
    ApprovalCard,
    SlackClient,
    escape,
    external_id,
    verify_signature,
)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/slack", tags=["slack"], include_in_schema=False)

HELP = (
    "Ask for access in plain language, e.g. `/weirkey restart the payments pods in staging`. "
    "Weirkey scopes it, policy decides, and approvers get a message if a human must approve."
)


async def slack_form(request: Request, settings: SettingsDep) -> dict[str, str]:
    # A blank secret is a public signing key, so treat it as not configured.
    secret = (
        settings.slack_signing_secret.get_secret_value() if settings.slack_signing_secret else ""
    )
    if not secret:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Slack is not configured")
    body = await request.body()
    if not verify_signature(
        secret,
        request.headers.get("X-Slack-Request-Timestamp", ""),
        body,
        request.headers.get("X-Slack-Signature", ""),
    ):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid Slack signature")
    return {k: v[0] for k, v in parse_qs(body.decode(), keep_blank_values=True).items()}


SlackForm = Annotated[dict[str, str], Depends(slack_form)]


def _ephemeral(text: str) -> dict[str, Any]:
    return {"response_type": "ephemeral", "replace_original": False, "text": text}


def _actor_for(session: Session, user_id: str) -> Actor | None:
    actor = session.scalars(select(Actor).where(Actor.external_id == external_id(user_id))).first()
    if actor is None or actor.kind is not ActorKind.HUMAN or actor.disabled:
        return None
    return actor


def _unknown_user(user_id: str) -> dict[str, Any]:
    return _ephemeral(
        "You are not linked to Weirkey. Ask an admin to set external_id "
        f"`{external_id(user_id)}` on your existing human actor."
    )


def _respond(client: SlackClient, response_url: str, message: dict[str, Any]) -> None:
    try:
        client.respond(response_url, message)
    except Exception:
        log.exception("could not reply to Slack")


@router.post("/interactions")
def interactions(
    form: SlackForm, session: SessionDep, slack: SlackDep, background: BackgroundTasks
) -> Response:
    try:
        payload = json.loads(form.get("payload", ""))
        action = payload["actions"][0]
        user_id = str(payload["user"]["id"])
        response_url = str(payload["response_url"])
    except (ValueError, KeyError, IndexError, TypeError):
        return Response(status_code=status.HTTP_200_OK)
    verdicts = {APPROVE_ACTION: ApprovalVerdict.APPROVE, DENY_ACTION: ApprovalVerdict.DENY}
    verdict = verdicts.get(action.get("action_id"))
    if payload.get("type") != "block_actions" or verdict is None:
        return Response(status_code=status.HTTP_200_OK)

    actor = _actor_for(session, user_id)
    if actor is None:
        reply = _unknown_user(user_id)
    else:
        try:
            req = lifecycle.load_for_update(session, actor, str(action.get("value")))
            controlled_by = lifecycle.credential_controller(actor, None)
            lifecycle.approve(
                session, actor, req, verdict, None, via="slack", controlled_by=controlled_by
            )
            session.commit()
        except WeirkeyError as exc:
            session.rollback()
            reply = _ephemeral(f"Could not record that: {escape(exc.detail)}")
        else:
            done = "Approved" if verdict is ApprovalVerdict.APPROVE else "Denied"
            card = [
                b
                for b in payload.get("message", {}).get("blocks", [])
                if b.get("type") != "actions"
            ]
            context = {"type": "mrkdwn", "text": f"{done} by <@{user_id}>"}
            reply = {
                "replace_original": True,
                "text": f"{done} by <@{user_id}>",
                "blocks": [*card, {"type": "context", "elements": [context]}],
            }
    # End the transaction so the reply, sent after this ack, can't hold SQLite's write lock.
    session.close()
    # Slack wants an answer within 3 seconds; the visible reply goes out after this ack.
    background.add_task(_respond, slack, response_url, reply)
    return Response(status_code=status.HTTP_200_OK)


@router.post("/commands")
def commands(form: SlackForm, request: Request, background: BackgroundTasks) -> dict[str, Any]:
    text = form.get("text", "").strip()
    if not text or text.lower() == "help":
        return _ephemeral(HELP)
    # Scoping may call a model and OPA, which can outlast Slack's 3-second deadline.
    background.add_task(
        submit_from_slack, request.app, form.get("user_id", ""), text, form.get("response_url", "")
    )
    return _ephemeral(f"Working on: {escape(text)}")


def submit_from_slack(app: Any, user_id: str, text: str, response_url: str) -> None:
    state = app.state
    reply, card = _submit(state, user_id, text)
    # The session is closed by now, so a slow Slack can't hold SQLite's write lock.
    _respond(state.slack, response_url, reply)
    if card is not None and state.notifier is not None:
        state.notifier.pending_approval(card)


def _submit(state: Any, user_id: str, text: str) -> tuple[dict[str, Any], ApprovalCard | None]:
    with state.session_factory() as session:
        actor = _actor_for(session, user_id)
        if actor is None:
            return _unknown_user(user_id), None
        try:
            body = RequestCreate(text=text)
            req = lifecycle.submit(
                session,
                actor,
                body,
                state.policy,
                state.settings,
                state.proposer,
                controlled_by=lifecycle.credential_controller(actor, None),
            )
            session.commit()
            session.refresh(req)
        except ValidationError:
            session.rollback()
            return _ephemeral("That request is too long."), None
        except WeirkeyError as exc:
            session.rollback()
            return _ephemeral(f"Request failed: {escape(exc.detail)}"), None
        pending = req.status is RequestStatus.PENDING_APPROVAL
        card = ApprovalCard.from_request(req) if pending else None
        reply = _ephemeral(_outcome(req.id, req.status, state.notifier))
        session.rollback()
        return reply, card


def _outcome(request_id: str, status: RequestStatus, notifier: object) -> str:
    pending = "needs approval" + ("; approvers have been notified" if notifier else "")
    messages = {
        RequestStatus.SUBMITTED: "couldn't be scoped automatically; set the scope with the CLI",
        RequestStatus.PENDING_APPROVAL: pending,
        RequestStatus.APPROVED: "was approved by policy",
        RequestStatus.DENIED: "was denied by policy",
    }
    return f"Request `{request_id}` {messages.get(status, f'is {status.value}')}."
