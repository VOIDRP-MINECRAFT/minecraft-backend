"""Admin panel proxy to the local Rust Minecraft load-test bot pool (127.0.0.1:8095).

All endpoints are guarded by RBAC permissions (`bots.view` / `bots.manage`).
The Rust binary never binds publicly and authenticates via `X-Botpool-Secret`.
"""
from __future__ import annotations

import asyncio
import secrets
from typing import Annotated, Any
from urllib.parse import urlencode
from uuid import UUID

import httpx
import jwt
import websockets
from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from apps.api.app.config import get_settings
from apps.api.app.core.legal_documents import DOC_DISTRIBUTION
from apps.api.app.core.permissions import resolve_user_permissions
from apps.api.app.core.security import decode_access_token, hash_password
from apps.api.app.db import get_db_session
from apps.api.app.dependencies.admin import request_server_id, require_permission
from apps.api.app.models.game_server import GameServer
from apps.api.app.models.player_account import PlayerAccount
from apps.api.app.models.user import User
from apps.api.app.services.consent_service import ConsentService
from apps.api.app.services.play_ticket_service import PlayTicketService, PlayTicketValidationError

router = APIRouter(prefix="/admin/bots", tags=["admin-bots"])

TARGET_PRESETS = [
    {"id": "skyblock", "label": "SkyBlock (Paper 26.4)", "host": "127.0.0.1", "port": 25570},
    {"id": "mc_test", "label": "Тестовый стенд (mc_test)", "host": "127.0.0.1", "port": 25566},
    {"id": "velocity", "label": "Velocity Proxy", "host": "127.0.0.1", "port": 25565},
]


def _botpool_headers() -> dict[str, str]:
    s = get_settings()
    return {"X-Botpool-Secret": s.botpool_secret} if s.botpool_secret else {}


def _botpool_base() -> str:
    return get_settings().botpool_url.rstrip("/")


async def _proxy_request(method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    url = f"{_botpool_base()}{path}"
    try:
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            resp = await client.request(method, url, json=payload, headers=_botpool_headers())
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Сервис пула ботов недоступен ({exc.__class__.__name__}). Убедитесь, что voidrp-botpool запущен.",
        ) from exc

    try:
        data = resp.json()
    except ValueError:
        data = {"detail": resp.text}

    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=data.get("detail") or "Ошибка сервиса ботов")
    return data


class SpawnBotsBody(BaseModel):
    nicknames: list[str] = Field(default_factory=list)
    prefix: str = Field(default="TestBot_", max_length=12)
    count: int = Field(default=5, ge=1, le=50)
    delay_ms: int = Field(default=200, ge=50, le=5000)
    host: str = Field(default="127.0.0.1", max_length=64)
    port: int = Field(default=25570, ge=1, le=65535)
    login_password: str | None = Field(default=None, max_length=128)
    auto_command: str | None = Field(default=None, max_length=256)
    jitter: bool = True
    use_play_tickets: bool = True
    auto_create_accounts: bool = True


class BotChatBody(BaseModel):
    message: str = Field(min_length=1, max_length=256)


class BroadcastChatBody(BaseModel):
    message: str = Field(min_length=1, max_length=256)
    delay_ms: int = Field(default=150, ge=50, le=3000)


@router.get("", dependencies=[Depends(require_permission("bots.view"))])
async def list_bots() -> dict[str, Any]:
    try:
        data = await _proxy_request("GET", "/api/bots")
        data["service_online"] = True
        data["presets"] = TARGET_PRESETS
        return data
    except HTTPException as exc:
        if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
            return {
                "service_online": False,
                "active": 0,
                "max_bots": 50,
                "rss_mb": 0.0,
                "bots": [],
                "presets": TARGET_PRESETS,
                "detail": exc.detail,
            }
        raise


def _clean_mc_nick(raw: str) -> str:
    nick_part = raw.strip().split(":", 1)[0].strip()
    return "".join(c for c in nick_part if (c.isascii() and c.isalnum()) or c == "_")[:16]


def _ensure_bot_consents(session: Session, user: User) -> None:
    """Auto-accept legal consents for botpool accounts so VoidRpAuth skips pre-join dialogs."""
    svc = ConsentService(session)
    st = svc.status(user.id)
    changed = False
    for doc in st["missing"]:
        svc.record(user.id, doc, granted=True, source="botpool", ip="127.0.0.1")
        changed = True
    if not st["distribution_answered"]:
        svc.record(user.id, DOC_DISTRIBUTION, granted=False, source="botpool", options={}, ip="127.0.0.1")
        changed = True
    if changed:
        session.commit()


def _get_or_create_bot_user(
    session: Session,
    nick: str,
    *,
    auto_create: bool,
    target_server_id: UUID | None,
    pw_hash_cache: list[str],
    raw_password: str | None,
) -> tuple[User | None, bool]:
    pa = (
        session.query(PlayerAccount)
        .filter(func.lower(PlayerAccount.minecraft_nickname) == nick.lower())
        .first()
    )
    if pa is not None and pa.user is not None:
        if pa.user.signup_source == "botpool":
            _ensure_bot_consents(session, pa.user)
        return pa.user, False
    if not auto_create:
        return None, False

    if not pw_hash_cache:
        pw_hash_cache.append(hash_password(raw_password or secrets.token_urlsafe(18)))

    base_login = f"bot_{nick.lower()}"[:32]
    site_login = base_login
    if session.query(User.id).filter(User.site_login_normalized == site_login).first() is not None:
        site_login = f"bot_{nick.lower()[:20]}_{secrets.token_hex(3)}"[:32]

    email = f"{site_login}@bots.void-rp.local"
    user = User(
        site_login=site_login,
        site_login_normalized=site_login.lower(),
        email=email,
        email_normalized=email.lower(),
        password_hash=pw_hash_cache[0],
        email_verified=True,
        is_active=True,
        signup_source="botpool",
    )
    account = PlayerAccount(
        user=user,
        minecraft_nickname=nick,
        minecraft_nickname_normalized=nick.lower(),
        registration_source="botpool",
        registration_server_id=target_server_id,
        nickname_locked=True,
    )
    session.add(user)
    session.add(account)
    session.flush()
    _ensure_bot_consents(session, user)
    session.commit()
    return user, True


@router.post("/spawn", dependencies=[Depends(require_permission("bots.manage"))])
async def spawn_bots(
    body: SpawnBotsBody,
    request: Request,
    session: Annotated[Session, Depends(get_db_session)],
) -> dict[str, Any]:
    issued_tickets: list[str] = []
    created_accounts: list[str] = []
    missing_accounts: list[str] = []

    # Resolve target nickname list for both custom and prefix modes
    proxy_payload = body.model_dump(exclude={"use_play_tickets", "auto_create_accounts"})
    target_nicks: list[str] = []
    if body.nicknames:
        for raw in body.nicknames[:50]:
            nick = _clean_mc_nick(raw)
            if len(nick) >= 2:
                target_nicks.append(nick)
    elif body.use_play_tickets or body.auto_create_accounts:
        clean_prefix = "".join(c for c in body.prefix if (c.isascii() and c.isalnum()) or c == "_")[:12] or "TestBot_"
        existing_nicks: set[str] = set()
        try:
            cur = await _proxy_request("GET", "/api/bots")
            existing_nicks = {str(b.get("nick", "")).lower() for b in cur.get("bots", [])}
        except HTTPException:
            pass
        idx = 1
        while len(target_nicks) < body.count and idx < 999:
            cand = f"{clean_prefix}{idx:02d}"
            idx += 1
            if cand.lower() not in existing_nicks:
                target_nicks.append(cand)
        if target_nicks:
            proxy_payload["nicknames"] = target_nicks

    if (body.use_play_tickets or body.auto_create_accounts) and target_nicks:
        # Pick server_id matching target port (25570 -> skyblock), falling back to request server
        target_server_id = None
        if body.port == 25570:
            sb = session.query(GameServer.id).filter(GameServer.slug == "skyblock").first()
            target_server_id = sb[0] if sb else None
        if target_server_id is None:
            target_server_id = request_server_id(request, session)

        if target_server_id is not None:
            ticket_svc = PlayTicketService(session, target_server_id)
            pw_hash_cache: list[str] = []
            for nick in target_nicks[:50]:
                user, was_created = _get_or_create_bot_user(
                    session,
                    nick,
                    auto_create=body.auto_create_accounts,
                    target_server_id=target_server_id,
                    pw_hash_cache=pw_hash_cache,
                    raw_password=body.login_password,
                )
                if was_created:
                    created_accounts.append(nick)
                if user is None:
                    missing_accounts.append(nick)
                    continue
                if body.use_play_tickets:
                    try:
                        ticket_svc.issue_for_user(
                            user=user,
                            launcher_version="botpool-1.0",
                            launcher_platform="linux",
                            issued_ip="127.0.0.1",
                        )
                        issued_tickets.append(nick)
                    except PlayTicketValidationError:
                        missing_accounts.append(nick)

    res = await _proxy_request("POST", "/api/bots/spawn", proxy_payload)
    res["tickets_issued"] = issued_tickets
    res["created_accounts"] = created_accounts
    res["missing_accounts"] = missing_accounts
    return res


@router.post("/broadcast", dependencies=[Depends(require_permission("bots.manage"))])
async def broadcast_chat(body: BroadcastChatBody) -> dict[str, Any]:
    return await _proxy_request("POST", "/api/bots/broadcast", body.model_dump())


@router.post("/stop-all", dependencies=[Depends(require_permission("bots.manage"))])
async def stop_all_bots() -> dict[str, Any]:
    return await _proxy_request("POST", "/api/bots/stop-all")


@router.post("/{nick}/chat", dependencies=[Depends(require_permission("bots.manage"))])
async def send_bot_chat(nick: str, body: BotChatBody) -> dict[str, Any]:
    return await _proxy_request("POST", f"/api/bots/{nick}/chat", body.model_dump())


@router.post("/{nick}/kick", dependencies=[Depends(require_permission("bots.manage"))])
async def kick_bot(nick: str) -> dict[str, Any]:
    return await _proxy_request("POST", f"/api/bots/{nick}/kick")


@router.get("/stream")
async def sse_chat_stream(
    session: Annotated[Session, Depends(get_db_session)],
    token: str = Query(default=""),
    server: str = Query(default=""),
) -> StreamingResponse:
    """SSE chat stream (works through any HTTP/2 nginx proxy without WebSocket Upgrade)."""
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing token")
    try:
        payload = decode_access_token(token)
        user = session.get(User, UUID(payload["sub"]))
    except (jwt.PyJWTError, KeyError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token") from exc
    if user is None or not user.is_active or not (user.is_admin or user.is_moderator):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Staff access required")

    server_id = None
    if server:
        row = session.query(GameServer.id).filter(GameServer.slug == server).first()
        server_id = row[0] if row else None
    else:
        row = session.query(GameServer.id).filter(GameServer.is_default.is_(True)).first()
        server_id = row[0] if row else None

    perms = resolve_user_permissions(user) if user.is_admin else resolve_user_permissions(user, server_id)
    if "bots.view" not in perms:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Missing permission: bots.view")

    settings = get_settings()
    ws_base = settings.botpool_url.rstrip("/").replace("http://", "ws://").replace("https://", "wss://")
    qs = urlencode({"secret": settings.botpool_secret}) if settings.botpool_secret else ""
    upstream_url = f"{ws_base}/api/ws/chat" + (f"?{qs}" if qs else "")

    async def event_gen():
        yield ": connected\n\n"
        try:
            async with websockets.connect(upstream_url, proxy=None) as upstream:
                while True:
                    try:
                        msg = await asyncio.wait_for(upstream.recv(), timeout=20.0)
                        if isinstance(msg, str):
                            yield f"data: {msg}\n\n"
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
        except Exception:
            yield ": closed\n\n"

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.websocket("/ws/chat")
async def ws_chat_proxy(
    websocket: WebSocket,
    session: Annotated[Session, Depends(get_db_session)],
    token: str = Query(default=""),
    server: str = Query(default=""),
) -> None:
    # Authenticate staff JWT + bots.view permission before accepting WS
    if not token:
        await websocket.close(code=4401)
        return
    try:
        payload = decode_access_token(token)
        user = session.get(User, UUID(payload["sub"]))
    except (jwt.PyJWTError, KeyError, ValueError):
        await websocket.close(code=4401)
        return
    if user is None or not user.is_active or not (user.is_admin or user.is_moderator):
        await websocket.close(code=4403)
        return

    server_id = None
    if server:
        row = session.query(GameServer.id).filter(GameServer.slug == server).first()
        server_id = row[0] if row else None
    else:
        row = session.query(GameServer.id).filter(GameServer.is_default.is_(True)).first()
        server_id = row[0] if row else None

    perms = resolve_user_permissions(user) if user.is_admin else resolve_user_permissions(user, server_id)
    if "bots.view" not in perms:
        await websocket.close(code=4403)
        return

    await websocket.accept()

    settings = get_settings()
    ws_base = settings.botpool_url.rstrip("/").replace("http://", "ws://").replace("https://", "wss://")
    qs = urlencode({"secret": settings.botpool_secret}) if settings.botpool_secret else ""
    upstream_url = f"{ws_base}/api/ws/chat" + (f"?{qs}" if qs else "")

    try:
        async with websockets.connect(upstream_url, proxy=None) as upstream:
            async def from_upstream():
                async for msg in upstream:
                    if isinstance(msg, str):
                        await websocket.send_text(msg)

            async def from_client():
                try:
                    while True:
                        await websocket.receive_text()
                except WebSocketDisconnect:
                    pass

            t1 = asyncio.create_task(from_upstream())
            t2 = asyncio.create_task(from_client())
            done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            for p in pending:
                p.cancel()
    except Exception:
        try:
            await websocket.close(code=1011)
        except Exception:
            pass
