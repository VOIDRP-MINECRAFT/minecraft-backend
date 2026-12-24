"""Admin panel proxy to the local Rust Minecraft load-test bot pool (127.0.0.1:8095).

All endpoints are server-scoped and guarded by RBAC permissions (`bots.view` / `bots.manage`).
The Rust binary never binds publicly and authenticates via `X-Botpool-Secret`.
"""
from __future__ import annotations

import asyncio
import json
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
from apps.api.app.core import server_ops, server_reports
from apps.api.app.core.permissions import resolve_user_permissions
from apps.api.app.core.security import decode_access_token
from apps.api.app.db import get_db_session
from apps.api.app.dependencies.admin import request_server_id, require_permission
from apps.api.app.models.game_server import GameServer
from apps.api.app.models.player_account import PlayerAccount
from apps.api.app.models.user import User
from apps.api.app.services.bot_ai import BotAiTestBody, BotAiUpdateBody, bot_ai_agent
from apps.api.app.services.bot_scheduler import (
    BotScheduleConfig,
    bot_scheduler,
    clean_mc_nick as _clean_mc_nick,
    get_or_create_bot_user as _get_or_create_bot_user,
)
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


def _resolve_current_server(request: Request, session: Session) -> tuple[str, GameServer | None]:
    sid = request_server_id(request, session)
    srv = session.get(GameServer, sid) if sid is not None else None
    if srv is None:
        srv = session.query(GameServer).filter(GameServer.slug == "skyblock").first()
    if srv is None:
        srv = session.query(GameServer).filter(GameServer.is_default.is_(True)).first()
    return (srv.slug if srv else "skyblock"), srv


def _collect_server_metrics(session: Session, server: GameServer | None) -> dict[str, Any] | None:
    if server is None:
        return None
    report = server_reports.monitoring(session, server)
    if report is not None:
        return {
            "online": True,
            "tps": report.get("tps"),
            "mspt": report.get("mspt"),
            "memory_used_mb": report.get("memory_used_mb"),
            "memory_max_mb": report.get("memory_max_mb"),
            "players_online": report.get("online"),
            "players_max": report.get("max"),
            "source": "plugin",
        }
    if server.rcon_port and server.rcon_password is not None:
        try:
            tps_info = server_ops.query_tps(server)
            if tps_info:
                return {
                    "online": True,
                    "tps": tps_info.get("tps"),
                    "mspt": tps_info.get("mspt"),
                    "memory_used_mb": None,
                    "memory_max_mb": None,
                    "players_online": None,
                    "players_max": None,
                    "source": "rcon",
                }
        except Exception:
            pass
    return None


async def _proxy_request(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    url = f"{_botpool_base()}{path}"
    try:
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            resp = await client.request(method, url, json=payload, params=params, headers=_botpool_headers())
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
    activity: bool = True
    activity_commands: list[str] = Field(default_factory=list)
    use_play_tickets: bool = True
    auto_create_accounts: bool = True
    auto_island: bool = True


class BotChatBody(BaseModel):
    message: str = Field(min_length=1, max_length=256)


class BroadcastChatBody(BaseModel):
    message: str = Field(min_length=1, max_length=256)
    delay_ms: int = Field(default=150, ge=50, le=3000)


@router.get("", dependencies=[Depends(require_permission("bots.view"))])
async def list_bots(
    request: Request,
    session: Annotated[Session, Depends(get_db_session)],
) -> dict[str, Any]:
    slug, server = _resolve_current_server(request, session)
    botpool_accounts = (
        session.query(func.count(User.id)).filter(User.signup_source == "botpool").scalar() or 0
    )
    server_metrics = await asyncio.to_thread(_collect_server_metrics, session, server)
    try:
        data = await _proxy_request("GET", "/api/bots", params={"server_slug": slug})
        ai_cfg = bot_ai_agent.get_config(slug)
        ai_active = bool(ai_cfg.enabled and bot_ai_agent.get_api_key(slug))
        ai_assigned = 0
        for b in data.get("bots") or []:
            if ai_active and b.get("status") == "online" and ai_assigned < ai_cfg.max_ai_bots:
                b["is_ai"] = True
                ai_assigned += 1
            else:
                b["is_ai"] = False
        data["service_online"] = True
        data["server_slug"] = slug
        data["presets"] = TARGET_PRESETS
        data["server_metrics"] = server_metrics
        data["botpool_accounts_count"] = int(botpool_accounts)
        return data
    except HTTPException as exc:
        if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
            return {
                "service_online": False,
                "server_slug": slug,
                "active": 0,
                "total_active": 0,
                "max_bots": 50,
                "rss_mb": 0.0,
                "bots": [],
                "presets": TARGET_PRESETS,
                "server_metrics": server_metrics,
                "botpool_accounts_count": int(botpool_accounts),
                "detail": exc.detail,
            }
        raise


@router.get("/neuro", dependencies=[Depends(require_permission("bots.view"))])
async def get_bots_neuro(
    request: Request,
    session: Annotated[Session, Depends(get_db_session)],
) -> dict[str, Any]:
    """Per-bot neural telemetry: goals, plans, decisions, tool calls and interactions."""
    slug, _ = _resolve_current_server(request, session)
    try:
        return await _proxy_request("GET", "/api/neuro", params={"server_slug": slug})
    except HTTPException as exc:
        if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
            return {"server_slug": slug, "generated_at": "", "default_plan": [], "bots": [], "detail": exc.detail}
        raise


@router.get("/schedule", dependencies=[Depends(require_permission("bots.view"))])
async def get_bot_schedule(
    request: Request,
    session: Annotated[Session, Depends(get_db_session)],
) -> dict[str, Any]:
    slug, _ = _resolve_current_server(request, session)
    return bot_scheduler.get_snapshot(slug)


@router.put("/schedule", dependencies=[Depends(require_permission("bots.manage"))])
async def update_bot_schedule(
    body: BotScheduleConfig,
    request: Request,
    session: Annotated[Session, Depends(get_db_session)],
) -> dict[str, Any]:
    slug, _ = _resolve_current_server(request, session)
    bot_scheduler.update_config(slug, body)
    return bot_scheduler.get_snapshot(slug)


@router.get("/ai", dependencies=[Depends(require_permission("bots.view"))])
async def get_bot_ai(
    request: Request,
    session: Annotated[Session, Depends(get_db_session)],
) -> dict[str, Any]:
    slug, _ = _resolve_current_server(request, session)
    return await bot_ai_agent.get_snapshot_async(slug)


@router.put("/ai", dependencies=[Depends(require_permission("bots.manage"))])
async def update_bot_ai(
    body: BotAiUpdateBody,
    request: Request,
    session: Annotated[Session, Depends(get_db_session)],
) -> dict[str, Any]:
    slug, _ = _resolve_current_server(request, session)
    return await bot_ai_agent.update_config_async(slug, body)


@router.post("/ai/test", dependencies=[Depends(require_permission("bots.manage"))])
async def test_bot_ai(
    body: BotAiTestBody,
    request: Request,
    session: Annotated[Session, Depends(get_db_session)],
) -> dict[str, Any]:
    slug, _ = _resolve_current_server(request, session)
    return await bot_ai_agent.test_connection(slug, body)


@router.delete("/accounts", dependencies=[Depends(require_permission("bots.manage"))])
async def cleanup_bot_accounts(
    session: Annotated[Session, Depends(get_db_session)],
) -> dict[str, Any]:
    """Delete inactive technical botpool accounts from DB (keeps currently online bots)."""
    active_nicks: set[str] = set()
    try:
        cur = await _proxy_request("GET", "/api/bots")
        active_nicks = {str(b.get("nick", "")).lower() for b in cur.get("bots", [])}
    except HTTPException:
        pass

    users = session.query(User).filter(User.signup_source == "botpool").all()
    deleted = 0
    kept_online = 0
    for u in users:
        nick = (u.player_account.minecraft_nickname.lower() if u.player_account else "")
        if nick and nick in active_nicks:
            kept_online += 1
            continue
        session.delete(u)
        deleted += 1
    if deleted:
        session.commit()
    return {"ok": True, "deleted": deleted, "kept_online": kept_online}


@router.post("/spawn", dependencies=[Depends(require_permission("bots.manage"))])
async def spawn_bots(
    body: SpawnBotsBody,
    request: Request,
    session: Annotated[Session, Depends(get_db_session)],
) -> dict[str, Any]:
    slug, server = _resolve_current_server(request, session)
    issued_tickets: list[str] = []
    created_accounts: list[str] = []
    missing_accounts: list[str] = []

    proxy_payload = body.model_dump(exclude={"use_play_tickets", "auto_create_accounts", "auto_island"})
    proxy_payload["server_slug"] = slug
    if body.auto_island and (slug == "skyblock" or body.port == 25570) and not proxy_payload.get("auto_command"):
        proxy_payload["auto_command"] = "/is create oneblock;/is home"
    if body.activity and not proxy_payload.get("activity_commands") and (slug == "skyblock" or body.port == 25570):
        proxy_payload["activity_commands"] = ["/bal", "/is level", "/quests"]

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
        target_server_id = server.id if server is not None else None
        if target_server_id is None and body.port == 25570:
            sb = session.query(GameServer.id).filter(GameServer.slug == "skyblock").first()
            target_server_id = sb[0] if sb else None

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
async def broadcast_chat(
    body: BroadcastChatBody,
    request: Request,
    session: Annotated[Session, Depends(get_db_session)],
) -> dict[str, Any]:
    slug, _ = _resolve_current_server(request, session)
    payload = body.model_dump()
    payload["server_slug"] = slug
    return await _proxy_request("POST", "/api/bots/broadcast", payload)


@router.post("/stop-all", dependencies=[Depends(require_permission("bots.manage"))])
async def stop_all_bots(
    request: Request,
    session: Annotated[Session, Depends(get_db_session)],
) -> dict[str, Any]:
    slug, _ = _resolve_current_server(request, session)
    return await _proxy_request("POST", "/api/bots/stop-all", {"server_slug": slug})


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
    """SSE chat stream filtered by server slug."""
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
    filter_slug = server.strip().lower()

    async def event_gen():
        yield ": connected\n\n"
        try:
            async with websockets.connect(upstream_url, proxy=None) as upstream:
                while True:
                    try:
                        msg = await asyncio.wait_for(upstream.recv(), timeout=20.0)
                        if isinstance(msg, str):
                            if filter_slug:
                                try:
                                    ev = json.loads(msg)
                                    ev_slug = str(ev.get("server_slug") or "").lower()
                                    if ev_slug and ev_slug != filter_slug:
                                        continue
                                except ValueError:
                                    pass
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
            _, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            for p in pending:
                p.cancel()
    except Exception:
        try:
            await websocket.close(code=1011)
        except Exception:
            pass
