"""Monitoring sites call this when a player votes for a server (core/votes.py)."""
from __future__ import annotations

from typing import Annotated
import re

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.api.app.dependencies.auth import get_optional_current_user
from apps.api.app.core import votes
from apps.api.app.db import get_db_session
from apps.api.app.models.game_server import GameServer
from apps.api.app.models.user import User

router = APIRouter(prefix="/votes", tags=["votes"])

_TMON_HASH_RE = re.compile(r"^[A-Za-z0-9]{32}$")
_PHP_HASH_RE = re.compile(r's:4:"hash";s:32:"([A-Za-z0-9]{32})"')
_PHP_USER_RE = re.compile(r's:8:"username";s:\d+:"([^"]{1,32})"')


@router.api_route("/tmonitoring", methods=["GET", "POST"], response_class=PlainTextResponse)
async def vote_tmonitoring(
    request: Request,
    session: Annotated[Session, Depends(get_db_session)],
) -> PlainTextResponse:
    """Official TMonitoring.com API v2 callback: verifies hash via tmonitoring.com/api/check/."""
    params: dict[str, str] = dict(request.query_params)
    if request.method == "POST":
        try:
            form = await request.form()
            params.update({k: str(v) for k, v in form.items()})
        except Exception:  # noqa: BLE001
            pass

    vote_hash = (params.get("hash") or "").strip()
    vote_id_raw = (params.get("id") or "").strip()
    if not _TMON_HASH_RE.match(vote_hash) or not vote_id_raw.isdigit():
        return PlainTextResponse("Invalid hash", status_code=403)

    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            resp = await client.get(f"https://tmonitoring.com/api/check/{vote_hash}", params={"id": int(vote_id_raw)})
            body = resp.text
    except Exception:  # noqa: BLE001
        return PlainTextResponse("Check failed", status_code=502)

    m_hash = _PHP_HASH_RE.search(body)
    m_user = _PHP_USER_RE.search(body)
    if not m_hash or not m_user or m_hash.group(1) != vote_hash:
        return PlainTextResponse("Invalid hash", status_code=403)

    username = m_user.group(1).strip()
    ip = request.client.host if request.client else None
    from apps.worker.votifier_bridge import record_vote
    record_vote("tmonitoring", username, ip)
    return PlainTextResponse("OK")


@router.get("/public")
def public_votes(
    session: Annotated[Session, Depends(get_db_session)],
    current_user: Annotated[User | None, Depends(get_optional_current_user)] = None,
    server: str | None = Query(default=None),
) -> dict:
    srv: GameServer | None = None
    if server:
        srv = session.scalar(select(GameServer).where(GameServer.slug == server.lower()))
    if srv is None:
        srv = session.scalar(
            select(GameServer)
            .where(GameServer.is_visible.is_(True), GameServer.staff_only.is_(False))
            .order_by(GameServer.is_default.desc(), GameServer.sort_order.asc())
        )
    if srv is None:
        raise HTTPException(status_code=404, detail="Server not found")
    return votes.public_summary(session, srv, user_id=current_user.id if current_user else None)


@router.api_route("/{slug}/{provider}", methods=["GET", "POST"], response_class=PlainTextResponse)
async def vote(slug: str, provider: str, request: Request, session: Annotated[Session, Depends(get_db_session)]) -> PlainTextResponse:
    params: dict[str, str] = dict(request.query_params)
    if request.method == "POST":
        try:
            form = await request.form()
            params.update({k: str(v) for k, v in form.items()})
        except Exception:  # noqa: BLE001 — a JSON body instead of a form
            try:
                body = await request.json()
                if isinstance(body, dict):
                    params.update({k: str(v) for k, v in body.items()})
            except Exception:  # noqa: BLE001
                pass
    server = session.scalar(select(GameServer).where(GameServer.slug == slug.lower()))
    if server is None:
        return PlainTextResponse("unknown server", status_code=404)
    try:
        text = votes.handle(session, server, provider.lower(), params, request.client.host if request.client else None)
    except votes.VoteRejected as exc:
        return PlainTextResponse(str(exc), status_code=403)
    return PlainTextResponse(text)
