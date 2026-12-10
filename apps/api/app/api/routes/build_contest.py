"""Build tournament (турнир стройки): the VoidRpBuild plugin posts the live state and the final
results here; the admin panel runs the host console, keeps the registered-participant list and
shows/exports the results for the Academy's staff.

Mirrors Royale: settings set in the admin panel (mode, theme, times, prizes) are kept in
``game_servers.integration_settings["build"]`` and the plugin polls them, so a change reaches the
server within a poll with no restart. Prizes (Void Coins) are awarded here when results arrive.
The portal (Origins → Build) reuses the same one-time Redis ticket scheme as Royale.
"""
from __future__ import annotations

import csv
import io
import re
import secrets
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from apps.api.app.core import server_ops
from apps.api.app.core.audit import record_audit
from apps.api.app.db import get_db_session
from apps.api.app.dependencies.admin import get_current_staff_user, require_any_permission, require_permission
from apps.api.app.dependencies.server_auth import require_game_server
from apps.api.app.dependencies.server_context import resolve_server
from apps.api.app.models.build_contest import BuildContest, BuildParticipant, BuildRegistration
from apps.api.app.models.game_server import GameServer
from apps.api.app.models.player_account import PlayerAccount
from apps.api.app.models.user import User
from apps.api.app.services.redis_cache_service import RedisCacheService
from apps.api.app.utils.normalization import normalize_minecraft_nickname

MOSCOW = ZoneInfo("Europe/Moscow")

plugin_router = APIRouter(prefix="/game-sync/build", tags=["game-sync", "build"])
public_router = APIRouter(prefix="/build", tags=["build"])
admin_router = APIRouter(
    prefix="/admin/build",
    tags=["admin", "build"],
    dependencies=[Depends(require_permission("build.view"))],
)

_NICK = re.compile(r"^[A-Za-z0-9_]{1,16}$")
_PORTAL_TTL = 30
_DEFAULT_CATEGORIES = ["7-9", "10-14"]


def _portal_key(token: str) -> str:
    return f"build_portal:{token}"


def _live_key(slug: str) -> str:
    return f"build_live:{slug}"


# ── Admin-set settings (kept on the server row) ──────────────────────────────────

def _settings(server: GameServer) -> dict:
    raw = (server.integration_settings or {}).get("build") or {}
    rewards = raw.get("rewards") if isinstance(raw.get("rewards"), dict) else {}
    cats = raw.get("age_categories")
    if not isinstance(cats, list) or not cats:
        cats = _DEFAULT_CATEGORIES
    return {
        "mode": "public" if raw.get("mode") == "public" else "event",
        "theme": str(raw.get("theme") or "Свободная тема"),
        "build_seconds": int(raw.get("build_seconds") or 1800),
        "judge_seconds": int(raw.get("judge_seconds") or 600),
        "min_participants": int(raw.get("min_participants") or 1),
        "age_categories": [str(c)[:16] for c in cats][:6],
        "rewards": {
            "enabled": bool(rewards.get("enabled")),
            "coins_participant": int(rewards.get("coins_participant") or 0),
            "coins_placement": {
                str(k): int(v) for k, v in (rewards.get("coins_placement") or {}).items()
                if str(k).isdigit() and 1 <= int(k) <= 16
            },
        },
    }


# ── Plugin-facing ────────────────────────────────────────────────────────────────

class PortalTicketIn(BaseModel):
    uuid: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=32)


@plugin_router.post("/portal-ticket")
def portal_ticket(body: PortalTicketIn, server: Annotated[GameServer, Depends(require_game_server)]) -> dict:
    """Origins mints a one-time portal ticket for a player it already authorised."""
    if server.is_external:
        raise HTTPException(status_code=403, detail="This server may not mint portal tickets")
    token = secrets.token_urlsafe(32)
    RedisCacheService().set_json(
        _portal_key(token),
        {"uuid": str(body.uuid), "name": body.name, "from_slug": server.slug,
         "created": datetime.now(tz=MOSCOW).isoformat()},
        ttl_seconds=_PORTAL_TTL,
    )
    return {"ok": True, "token": token, "ttl": _PORTAL_TTL}


class PortalRedeemIn(BaseModel):
    token: str = Field(min_length=1, max_length=128)
    uuid: str | None = Field(default=None, max_length=40)


@plugin_router.post("/portal-redeem")
def portal_redeem(body: PortalRedeemIn, server: Annotated[GameServer, Depends(require_game_server)]) -> dict:
    """Build redeems the ticket the client carried in its cookie. Single use."""
    cache = RedisCacheService()
    key = _portal_key(body.token)
    data = cache.get_json(key)
    if not data:
        return {"ok": False, "reason": "expired"}
    cache.delete(key)
    if body.uuid and str(body.uuid) != str(data.get("uuid")):
        return {"ok": False, "reason": "mismatch"}
    return {"ok": True, "uuid": data.get("uuid"), "name": data.get("name"), "from": data.get("from_slug")}


@plugin_router.get("/settings")
def plugin_settings(server: Annotated[GameServer, Depends(require_game_server)]) -> dict:
    """What the admin set — the plugin polls this and applies mode/theme/times/prizes."""
    return _settings(server)


@plugin_router.get("/participants")
def plugin_participants(
    session: Annotated[Session, Depends(get_db_session)],
    server: Annotated[GameServer, Depends(require_game_server)],
) -> dict:
    """The allowed participant list for the registered mode."""
    rows = session.execute(
        select(BuildRegistration).where(BuildRegistration.server_id == server.id)
    ).scalars().all()
    return {"participants": [{"nick": r.nick, "uuid": r.uuid, "category": r.category} for r in rows]}


class BuildRegisterIn(BaseModel):
    uuid: str | None = Field(default=None, max_length=40)
    name: str = Field(min_length=1, max_length=32)
    category: str | None = Field(default=None, max_length=16)


@plugin_router.post("/register")
def plugin_register(
    body: BuildRegisterIn,
    session: Annotated[Session, Depends(get_db_session)],
    server: Annotated[GameServer, Depends(require_game_server)],
) -> dict:
    """A player signs up in-game (/турнир). Upserts the registration for this server."""
    norm = normalize_minecraft_nickname(body.name)
    row = session.execute(
        select(BuildRegistration).where(
            BuildRegistration.server_id == server.id, BuildRegistration.nick_normalized == norm
        )
    ).scalar_one_or_none()
    cat = (body.category or "")[:16]
    if row is None:
        row = BuildRegistration(server_id=server.id, nick=body.name, nick_normalized=norm,
                                uuid=body.uuid, category=cat, source="ingame")
        session.add(row)
    else:
        if body.uuid:
            row.uuid = body.uuid
        if cat:
            row.category = cat
    session.commit()
    return {"ok": True}


@plugin_router.post("/state")
def plugin_state(
    payload: dict[str, Any],
    server: Annotated[GameServer, Depends(require_game_server)],
) -> dict:
    """Live state, kept in Redis briefly for the Origins board and the admin panel."""
    out = {
        "state": str(payload.get("state") or "lobby"),
        "online": int(payload.get("online") or 0),
        "theme": str(payload.get("theme") or ""),
        "mode": str(payload.get("mode") or "event"),
        "seconds_left": int(payload.get("seconds_left") or 0),
        "participants": int(payload.get("participants") or 0),
        "submitted": int(payload.get("submitted") or 0),
        "plots": payload.get("plots") if isinstance(payload.get("plots"), list) else [],
        "at": datetime.now(tz=MOSCOW).isoformat(),
    }
    RedisCacheService().set_json(_live_key(server.slug), out, ttl_seconds=20)
    return {"ok": True}


def _grant_coins(session: Session, nickname: str, amount: int) -> bool:
    if amount == 0:
        return False
    acc = session.execute(
        select(PlayerAccount).where(PlayerAccount.minecraft_nickname_normalized == normalize_minecraft_nickname(nickname))
    ).scalar_one_or_none()
    if acc is None:
        return False
    acc.void_coins = max(0, int(acc.void_coins or 0) + int(amount))
    return True


@plugin_router.post("/results")
def plugin_results(
    payload: dict[str, Any],
    session: Annotated[Session, Depends(get_db_session)],
    server: Annotated[GameServer, Depends(require_game_server)],
) -> dict:
    """Final results: store the contest + entries and award the prizes (Void Coins)."""
    contest_uuid = str(payload.get("contest_uuid") or secrets.token_hex(16))
    entries = payload.get("entries") if isinstance(payload.get("entries"), list) else []
    existing = session.execute(
        select(BuildContest).where(BuildContest.contest_uuid == contest_uuid)
    ).scalar_one_or_none()
    if existing is not None:
        return {"ok": True, "duplicate": True}

    contest = BuildContest(
        server_id=server.id,
        server_slug=server.slug,
        contest_uuid=contest_uuid,
        theme=str(payload.get("theme") or "")[:160],
        mode="public" if payload.get("mode") == "public" else "event",
        started_at=None,
        ended_at=datetime.now(tz=MOSCOW),
        participants_count=len(entries),
        payload=payload,
    )
    session.add(contest)
    session.flush()

    settings = _settings(server)
    rewards = settings["rewards"]
    awarded: list[dict] = []
    for e in entries:
        nick = str(e.get("nick") or "")[:32]
        if not nick:
            continue
        place = int(e.get("place") or 0)
        session.add(BuildParticipant(
            contest_id=contest.id,
            server_id=server.id,
            nick=nick,
            nick_normalized=normalize_minecraft_nickname(nick),
            uuid=(str(e.get("uuid")) if e.get("uuid") else None),
            category=str(e.get("category") or "")[:16],
            plot=int(e.get("plot") or 0),
            score=float(e.get("score") or 0.0),
            votes=int(e.get("votes") or 0),
            place=place,
        ))
        if rewards["enabled"]:
            coins = int(rewards["coins_placement"].get(str(place), 0))
            if coins == 0 and bool(e.get("submitted")):
                coins = int(rewards["coins_participant"] or 0)
            if coins and _grant_coins(session, nick, coins):
                awarded.append({"nick": nick, "place": place, "coins": coins})

    session.commit()
    return {"ok": True, "contest_uuid": contest_uuid, "awarded": awarded}


# ── Public ───────────────────────────────────────────────────────────────────────

@public_router.get("/live")
def public_live(server: Annotated[GameServer, Depends(resolve_server)], response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    data = RedisCacheService().get_json(_live_key(server.slug))
    if not data:
        return {"state": "offline", "online": 0, "theme": "", "seconds_left": 0, "participants": 0}
    return data


@public_router.get("/leaderboard")
def public_leaderboard(
    session: Annotated[Session, Depends(get_db_session)],
    server: Annotated[GameServer, Depends(resolve_server)],
    limit: int = Query(default=20, ge=1, le=100),
) -> dict:
    """Best average score per player across this server's contests."""
    rows = session.execute(
        select(
            BuildParticipant.nick,
            func.max(BuildParticipant.score).label("best"),
            func.count(BuildParticipant.id).label("entries"),
            func.min(BuildParticipant.place).label("top_place"),
        )
        .where(BuildParticipant.server_id == server.id)
        .group_by(BuildParticipant.nick)
        .order_by(func.max(BuildParticipant.score).desc())
        .limit(limit)
    ).all()
    return {"players": [
        {"nick": r.nick, "best": round(float(r.best), 2), "entries": r.entries, "top_place": r.top_place}
        for r in rows
    ]}


# ── Admin ────────────────────────────────────────────────────────────────────────

@admin_router.get("/overview")
def admin_overview(
    session: Annotated[Session, Depends(get_db_session)],
    server: Annotated[GameServer, Depends(resolve_server)],
) -> dict:
    live = RedisCacheService().get_json(_live_key(server.slug)) or {"state": "offline", "online": 0}
    total_contests = session.execute(
        select(func.count(BuildContest.id)).where(BuildContest.server_id == server.id)
    ).scalar() or 0
    total_participants = session.execute(
        select(func.count(func.distinct(BuildParticipant.nick_normalized))).where(BuildParticipant.server_id == server.id)
    ).scalar() or 0
    registered = session.execute(
        select(func.count(BuildRegistration.id)).where(BuildRegistration.server_id == server.id)
    ).scalar() or 0
    last = session.execute(
        select(BuildContest).where(BuildContest.server_id == server.id).order_by(BuildContest.ended_at.desc()).limit(1)
    ).scalar_one_or_none()
    top = session.execute(
        select(BuildParticipant.nick, func.max(BuildParticipant.score).label("best"))
        .where(BuildParticipant.server_id == server.id)
        .group_by(BuildParticipant.nick).order_by(func.max(BuildParticipant.score).desc()).limit(5)
    ).all()
    return {
        "server_online": live.get("state") not in (None, "offline"),
        "state": live.get("state", "offline"),
        "online": live.get("online", 0),
        "theme": live.get("theme", ""),
        "seconds_left": live.get("seconds_left", 0),
        "live_participants": live.get("participants", 0),
        "plots": live.get("plots", []),
        "settings": _settings(server),
        "totals": {"contests": total_contests, "participants": total_participants, "registered": registered},
        "last_contest": _contest_brief(last) if last else None,
        "top": [{"nick": r.nick, "best": round(float(r.best), 2)} for r in top],
    }


def _contest_brief(c: BuildContest) -> dict:
    return {
        "id": str(c.id), "contest_uuid": c.contest_uuid, "theme": c.theme, "mode": c.mode,
        "participants": c.participants_count,
        "ended_at": c.ended_at.isoformat() if c.ended_at else None,
    }


@admin_router.get("/settings")
def admin_settings(server: Annotated[GameServer, Depends(resolve_server)]) -> dict:
    return _settings(server)


class RewardsIn(BaseModel):
    enabled: bool | None = None
    coins_participant: int | None = Field(default=None, ge=0, le=100000)
    coins_placement: dict[str, int] | None = None


class BuildSettingsIn(BaseModel):
    mode: str | None = Field(default=None, pattern="^(event|public)$")
    theme: str | None = Field(default=None, max_length=160)
    build_seconds: int | None = Field(default=None, ge=30, le=36000)
    judge_seconds: int | None = Field(default=None, ge=30, le=36000)
    min_participants: int | None = Field(default=None, ge=1, le=256)
    age_categories: list[str] | None = None
    rewards: RewardsIn | None = None


@admin_router.put("/settings", dependencies=[Depends(require_any_permission("build.control", "build.manage"))])
def admin_put_settings(
    body: BuildSettingsIn,
    session: Annotated[Session, Depends(get_db_session)],
    server: Annotated[GameServer, Depends(resolve_server)],
    actor: Annotated[User, Depends(get_current_staff_user)],
) -> dict:
    build = dict((server.integration_settings or {}).get("build") or {})
    meta: dict[str, Any] = {}
    for field in ("mode", "theme", "build_seconds", "judge_seconds", "min_participants"):
        val = getattr(body, field)
        if val is not None:
            meta[field] = [build.get(field), val]
            build[field] = val
    if body.age_categories is not None:
        cats = [str(c)[:16] for c in body.age_categories if str(c).strip()][:6]
        build["age_categories"] = cats
        meta["age_categories"] = cats
    if body.rewards is not None:
        r = dict(build.get("rewards") or {})
        if body.rewards.enabled is not None:
            r["enabled"] = body.rewards.enabled
        if body.rewards.coins_participant is not None:
            r["coins_participant"] = body.rewards.coins_participant
        if body.rewards.coins_placement is not None:
            r["coins_placement"] = {str(k): int(v) for k, v in body.rewards.coins_placement.items()
                                    if str(k).isdigit() and 1 <= int(k) <= 16 and 0 <= int(v) <= 100000}
        build["rewards"] = r
        meta["rewards"] = r
    if not meta:
        raise HTTPException(status_code=400, detail="Нечего менять")
    integration = dict(server.integration_settings or {})
    integration["build"] = build
    server.integration_settings = integration
    record_audit(session, category="build", action="build.settings", actor=actor,
                 target_type="server", target_id=server.slug, target_label=server.name,
                 server_id=server.id, commit=False, meta=meta)
    session.commit()
    return _settings(server)


_ACTIONS = {
    "start": "bc start",
    "start_force": "bc start force",
    "judging": "bc judging",
    "finish": "bc finish",
    "stop": "bc stop",
    "reload": "bc reload",
}
_ACTION_LABELS = {
    "start": "старт турнира", "start_force": "старт без проверок", "judging": "фаза оценки",
    "finish": "итоги", "stop": "остановка", "reload": "перечитать настройки", "theme": "тема",
    "score": "оценка жюри",
}


class BuildCommandIn(BaseModel):
    action: str
    theme: str | None = Field(default=None, max_length=160)
    plot: int | None = Field(default=None, ge=1, le=256)
    value: int | None = Field(default=None, ge=1, le=10)


@admin_router.post("/command", dependencies=[Depends(require_permission("build.control"))])
def admin_command(
    body: BuildCommandIn,
    session: Annotated[Session, Depends(get_db_session)],
    server: Annotated[GameServer, Depends(resolve_server)],
    actor: Annotated[User, Depends(get_current_staff_user)],
) -> dict:
    if body.action == "theme":
        theme = re.sub(r"\s+", " ", (body.theme or "").replace("§", "").replace("<", "").replace(">", "")).strip()[:120]
        if not theme:
            raise HTTPException(status_code=400, detail="Пустая тема")
        line = f"bc theme {theme}"
    elif body.action == "score":
        if body.plot is None or body.value is None:
            raise HTTPException(status_code=400, detail="Нужен участок и балл")
        line = f"bc score {int(body.plot)} {int(body.value)}"
    else:
        line = _ACTIONS.get(body.action)
        if not line:
            raise HTTPException(status_code=400, detail="Неизвестное действие")
    try:
        out = server_ops.strip_color_codes(server_ops.rcon_command(server, line, timeout=8.0)).strip()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Сервер не ответил: {exc}") from exc
    if body.action != "score":  # scoring is high-frequency — don't flood the audit log
        record_audit(session, category="build", action="build.command", actor=actor,
                     target_type="server", target_id=server.slug, target_label=_ACTION_LABELS.get(body.action, body.action),
                     server_id=server.id, meta={"command": line, "answer": out[:300]})
    return {"ok": True, "command": line, "answer": out or "Готово"}


# ── Registered-participant list (admin-managed) ─────────────────────────────────

@admin_router.get("/registrations")
def admin_registrations(
    session: Annotated[Session, Depends(get_db_session)],
    server: Annotated[GameServer, Depends(resolve_server)],
) -> dict:
    rows = session.execute(
        select(BuildRegistration).where(BuildRegistration.server_id == server.id)
        .order_by(BuildRegistration.created_at.desc())
    ).scalars().all()
    return {"registrations": [
        {"id": str(r.id), "nick": r.nick, "uuid": r.uuid, "category": r.category, "source": r.source,
         "created_at": r.created_at.isoformat() if r.created_at else None}
        for r in rows
    ]}


class RegistrationIn(BaseModel):
    nick: str = Field(min_length=1, max_length=32)
    category: str | None = Field(default=None, max_length=16)


@admin_router.post("/registrations", dependencies=[Depends(require_permission("build.manage"))])
def admin_add_registration(
    body: RegistrationIn,
    session: Annotated[Session, Depends(get_db_session)],
    server: Annotated[GameServer, Depends(resolve_server)],
    actor: Annotated[User, Depends(get_current_staff_user)],
) -> dict:
    if not _NICK.match(body.nick):
        raise HTTPException(status_code=400, detail="Неверный ник")
    norm = normalize_minecraft_nickname(body.nick)
    row = session.execute(
        select(BuildRegistration).where(
            BuildRegistration.server_id == server.id, BuildRegistration.nick_normalized == norm
        )
    ).scalar_one_or_none()
    cat = (body.category or "")[:16]
    if row is None:
        row = BuildRegistration(server_id=server.id, nick=body.nick, nick_normalized=norm,
                                category=cat, source="admin")
        session.add(row)
    else:
        row.category = cat
    record_audit(session, category="build", action="build.register", actor=actor,
                 target_type="player", target_id=body.nick, target_label=body.nick,
                 server_id=server.id, commit=False, meta={"category": cat})
    session.commit()
    return {"ok": True}


@admin_router.delete("/registrations/{nick}", dependencies=[Depends(require_permission("build.manage"))])
def admin_del_registration(
    nick: str,
    session: Annotated[Session, Depends(get_db_session)],
    server: Annotated[GameServer, Depends(resolve_server)],
    actor: Annotated[User, Depends(get_current_staff_user)],
) -> dict:
    row = session.execute(
        select(BuildRegistration).where(
            BuildRegistration.server_id == server.id,
            BuildRegistration.nick_normalized == normalize_minecraft_nickname(nick),
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Не найдено")
    session.delete(row)
    record_audit(session, category="build", action="build.unregister", actor=actor,
                 target_type="player", target_id=nick, target_label=nick, server_id=server.id, commit=False)
    session.commit()
    return {"ok": True}


# ── Contest history ──────────────────────────────────────────────────────────────

@admin_router.get("/contests")
def admin_contests(
    session: Annotated[Session, Depends(get_db_session)],
    server: Annotated[GameServer, Depends(resolve_server)],
    limit: int = Query(default=30, ge=1, le=200),
) -> dict:
    rows = session.execute(
        select(BuildContest).where(BuildContest.server_id == server.id)
        .order_by(BuildContest.ended_at.desc()).limit(limit)
    ).scalars().all()
    return {"contests": [_contest_brief(c) for c in rows]}


@admin_router.get("/contest/{contest_id}")
def admin_contest(
    contest_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    server: Annotated[GameServer, Depends(resolve_server)],
) -> dict:
    c = session.get(BuildContest, contest_id)
    if c is None or c.server_id != server.id:
        raise HTTPException(status_code=404, detail="Турнир не найден")
    entries = session.execute(
        select(BuildParticipant).where(BuildParticipant.contest_id == c.id).order_by(BuildParticipant.category, BuildParticipant.place)
    ).scalars().all()
    return {
        **_contest_brief(c),
        "entries": [
            {"nick": e.nick, "uuid": e.uuid, "category": e.category, "plot": e.plot,
             "score": round(float(e.score), 2), "votes": e.votes, "place": e.place}
            for e in entries
        ],
    }


@admin_router.delete("/contest/{contest_id}", dependencies=[Depends(require_permission("build.manage"))])
def admin_del_contest(
    contest_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    server: Annotated[GameServer, Depends(resolve_server)],
    actor: Annotated[User, Depends(get_current_staff_user)],
) -> dict:
    c = session.get(BuildContest, contest_id)
    if c is None or c.server_id != server.id:
        raise HTTPException(status_code=404, detail="Турнир не найден")
    session.delete(c)
    record_audit(session, category="build", action="build.delete", actor=actor,
                 target_type="contest", target_id=c.contest_uuid, target_label=c.theme,
                 server_id=server.id, commit=False)
    session.commit()
    return {"ok": True}


@admin_router.get("/contest/{contest_id}/export.csv")
def admin_contest_csv(
    contest_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    server: Annotated[GameServer, Depends(resolve_server)],
) -> Response:
    c = session.get(BuildContest, contest_id)
    if c is None or c.server_id != server.id:
        raise HTTPException(status_code=404, detail="Турнир не найден")
    entries = session.execute(
        select(BuildParticipant).where(BuildParticipant.contest_id == c.id).order_by(BuildParticipant.category, BuildParticipant.place)
    ).scalars().all()
    buf = io.StringIO()
    buf.write("﻿")  # BOM so Excel reads UTF-8
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Место", "Участник", "Категория", "Участок", "Балл", "Голосов жюри"])
    for e in entries:
        w.writerow([e.place, e.nick, e.category, e.plot, round(float(e.score), 2), e.votes])
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="build_contest_{c.contest_uuid[:8]}.csv"'},
    )
