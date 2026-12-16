"""Votes for a server on monitoring sites (top lists): the site calls us when a player votes.

Every monitoring signs its callback its own way, so the check is configured per monitoring in
«Возврат игроков» (``retention_settings.votes.providers``): which request fields hold the
nickname, the time and the signature, the hash (md5 / sha1 / sha256) and the order of what is
hashed, e.g. ``{nick}{time}{secret}``. Copy those from the monitoring's own documentation —
the presets below are just the common shapes.

``GET|POST /votes/{server}/{provider}`` → checks the signature (and that the time is fresh when
it is a unix timestamp), records one vote per player, monitoring and Moscow day, and queues
the reward (kind ``vote``; owed until the player's next login if they are away).
"""
from __future__ import annotations

import hashlib
import hmac
import re
import time
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from apps.api.app.core.retention import MSK, NICK, settings
from apps.api.app.core.security import utc_now
from apps.api.app.models.game_server import GameServer
from apps.api.app.models.player_account import PlayerAccount
from apps.api.app.models.retention import MonitoringVote, RetentionDelivery

PRESETS = {
    "hotmc": {"label": "HotMC — SHA1(nick + time + secret)", "algo": "sha1", "formula": "{nick}{time}{secret}", "nick_field": "nick", "time_field": "time", "sign_field": "sign", "ok_text": "ok"},
    "tmonitoring": {"label": "TMonitoring — MD5(username + time + secret)", "algo": "md5", "formula": "{nick}{time}{secret}", "nick_field": "username", "time_field": "time", "sign_field": "hash", "ok_text": "ok"},
    "monitoringminecraft": {"label": "MonitoringMinecraft — SHA1(username + timestamp + secret)", "algo": "sha1", "formula": "{nick}{time}{secret}", "nick_field": "username", "time_field": "timestamp", "sign_field": "signature", "ok_text": "ok"},
    "mcrate": {"label": "MCRate — MD5(MD5(nick + secret)) / MD5(nick + secret)", "algo": "md5", "formula": "{nick}{secret}", "nick_field": "nick", "time_field": "", "sign_field": "hash", "ok_text": "ok"},
    "sha1_nick_time_secret": {"label": "SHA1(ник + время + секрет)", "algo": "sha1", "formula": "{nick}{time}{secret}"},
    "md5_nick_time_secret": {"label": "MD5(ник + время + секрет)", "algo": "md5", "formula": "{nick}{time}{secret}"},
    "sha256_nick_time_secret": {"label": "SHA256(ник + время + секрет)", "algo": "sha256", "formula": "{nick}{time}{secret}"},
    "sha1_nick_secret_time": {"label": "SHA1(ник + секрет + время)", "algo": "sha1", "formula": "{nick}{secret}{time}"},
    "md5_nick_secret": {"label": "MD5(ник + секрет), без времени", "algo": "md5", "formula": "{nick}{secret}"},
}
ALGOS = {"md5": hashlib.md5, "sha1": hashlib.sha1, "sha256": hashlib.sha256}
KEY = re.compile(r"^[a-z0-9_-]{2,32}$")
FIELD = re.compile(r"^[A-Za-z0-9_\-]{1,40}$")


class VoteRejected(Exception):
    pass


def provider_defaults() -> dict[str, Any]:
    return {"key": "", "name": "", "vote_url": "", "secret": "", "nick_field": "nick", "time_field": "time", "sign_field": "sign",
            "algo": "sha1", "formula": "{nick}{time}{secret}", "ok_text": "ok", "max_skew_minutes": 60}


def validate_provider(p: dict[str, Any]) -> str | None:
    if not KEY.match(p.get("key") or ""):
        return "ключ мониторинга — латиница, цифры, «-», «_» (2–32)"
    if not (p.get("secret") or "").strip():
        return f"«{p['key']}»: нужен секрет из кабинета мониторинга"
    for f in ("nick_field", "sign_field"):
        if not FIELD.match(p.get(f) or ""):
            return f"«{p['key']}»: неверное имя поля {f}"
    if p.get("time_field") and not FIELD.match(p["time_field"]):
        return f"«{p['key']}»: неверное имя поля времени"
    if p.get("algo") not in ALGOS:
        return f"«{p['key']}»: алгоритм — md5, sha1 или sha256"
    if "{secret}" not in (p.get("formula") or ""):
        return f"«{p['key']}»: в формуле должен быть {{secret}}"
    return None


def _provider(server: GameServer, key: str) -> tuple[dict[str, Any], dict[str, Any]]:
    cfg = settings(server)
    votes = cfg.get("votes") or {}
    for p in votes.get("providers") or []:
        if p.get("key") == key:
            return {**provider_defaults(), **p}, votes
    raise VoteRejected("unknown monitoring")


def check(p: dict[str, Any], params: dict[str, str]) -> str:
    """The nickname when the request is genuine, else VoteRejected."""
    nick = (params.get(p["nick_field"]) or "").strip()
    sign = (params.get(p["sign_field"]) or "").strip().lower()
    ts = (params.get(p["time_field"]) or "").strip() if p.get("time_field") else ""
    if not nick or not sign:
        raise VoteRejected("missing fields")
    raw = p["formula"].replace("{nick}", nick).replace("{time}", ts).replace("{secret}", p["secret"])
    want = ALGOS[p["algo"]](raw.encode("utf-8")).hexdigest()
    if not hmac.compare_digest(want, sign):
        raise VoteRejected("bad signature")
    skew = int(p.get("max_skew_minutes") or 0)
    if skew and ts.isdigit():
        stamp = int(ts) / (1000 if len(ts) > 11 else 1)
        if abs(time.time() - stamp) > skew * 60:
            raise VoteRejected("stale vote")
    return nick


def handle(session: Session, server: GameServer, key: str, params: dict[str, str], ip: str | None) -> str:
    p, votes = _provider(server, key)
    nick = check(p, params)
    day = datetime.now(MSK).date()
    res = session.execute(pg_insert(MonitoringVote).values(server_id=server.id, provider=key, nickname=nick[:32], vote_day=day, ip=ip)
                          .on_conflict_do_nothing(index_elements=["server_id", "provider", "nickname", "vote_day"]).returning(MonitoringVote.id))
    vote_id = res.scalar()
    if vote_id is None:  # the monitoring re-sent today's vote
        session.commit()
        return p["ok_text"]
    account = session.scalar(select(PlayerAccount).where(PlayerAccount.minecraft_nickname_normalized == nick.lower()))
    if account is not None:
        session.execute(MonitoringVote.__table__.update().where(MonitoringVote.id == vote_id).values(user_id=account.user_id))
    if votes.get("enabled") and votes.get("commands") and NICK.match(nick):
        session.add(RetentionDelivery(server_id=server.id, user_id=account.user_id if account else None,
                                      nickname=account.minecraft_nickname if account else nick, kind="vote",
                                      deliver_after=utc_now(), created_by=f"vote:{key}"))
        session.execute(MonitoringVote.__table__.update().where(MonitoringVote.id == vote_id).values(rewarded=True))
    session.commit()
    return p["ok_text"]


def stats(session: Session, server: GameServer, days: int = 30) -> list[dict[str, Any]]:
    from datetime import timedelta

    since = datetime.now(MSK).date() - timedelta(days=days)
    rows = session.execute(select(MonitoringVote.provider, func.count(), func.count(func.distinct(MonitoringVote.nickname)))
                           .where(MonitoringVote.server_id == server.id, MonitoringVote.vote_day >= since)
                           .group_by(MonitoringVote.provider)).all()
    return [{"provider": p, "votes": n, "players": u} for p, n, u in rows]


def public_summary(session: Session, server: GameServer, user_id=None, days: int = 30) -> dict[str, Any]:
    from datetime import timedelta

    cfg = settings(server)
    vcfg = cfg.get("votes") or {}
    now_msk = datetime.now(MSK)
    today = now_msk.date()
    since = today - timedelta(days=days)
    next_reset = (now_msk + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)

    voted_today_keys: set[str] = set()
    my_votes_30d = 0
    if user_id is not None:
        acct = session.scalar(select(PlayerAccount).where(PlayerAccount.user_id == user_id))
        nick_norm = acct.minecraft_nickname_normalized if acct else None
        if nick_norm:
            today_rows = session.scalars(
                select(MonitoringVote.provider).where(
                    MonitoringVote.server_id == server.id,
                    MonitoringVote.vote_day == today,
                    func.lower(MonitoringVote.nickname) == nick_norm,
                )
            ).all()
            voted_today_keys = set(today_rows)
            my_votes_30d = int(
                session.scalar(
                    select(func.count()).select_from(MonitoringVote).where(
                        MonitoringVote.server_id == server.id,
                        MonitoringVote.vote_day >= since,
                        func.lower(MonitoringVote.nickname) == nick_norm,
                    )
                )
                or 0
            )

    providers = []
    for raw in vcfg.get("providers") or []:
        key = str(raw.get("key") or "").strip()
        if not key:
            continue
        providers.append({
            "key": key,
            "name": str(raw.get("name") or key),
            "vote_url": str(raw.get("vote_url") or "").strip(),
            "voted_today": key in voted_today_keys,
        })

    lb_rows = session.execute(
        select(MonitoringVote.nickname, func.count().label("cnt"))
        .where(MonitoringVote.server_id == server.id, MonitoringVote.vote_day >= since)
        .group_by(MonitoringVote.nickname)
        .order_by(func.count().desc(), MonitoringVote.nickname.asc())
        .limit(10)
    ).all()

    total_votes_30d = int(
        session.scalar(
            select(func.count()).select_from(MonitoringVote).where(
                MonitoringVote.server_id == server.id,
                MonitoringVote.vote_day >= since,
            )
        )
        or 0
    )

    # Pull reward & streak showcase from the active voting server (e.g. SkyBlock while Desert is paused)
    reward_srv = server
    reward_cfg = cfg
    if not vcfg.get("enabled"):
        alt_servers = session.scalars(
            select(GameServer)
            .where(GameServer.is_visible.is_(True), GameServer.staff_only.is_(False))
            .order_by(GameServer.sort_order.asc())
        ).all()
        for alt in alt_servers:
            acfg = settings(alt)
            if (acfg.get("votes") or {}).get("enabled"):
                reward_srv = alt
                reward_cfg = acfg
                break

    rvcfg = reward_cfg.get("votes") or {}

    def _clean_reward_msg(raw_msg: str) -> str:
        txt = (raw_msg or "").replace("{player}", "").replace("✦", "").strip()
        if "!" in txt:
            after = txt.split("!", 1)[1].strip()
            if after:
                return after.rstrip(".")
        return txt.rstrip(".")

    streak_milestones: list[dict[str, Any]] = []
    if reward_cfg.get("enabled"):
        streak_milestones.append({
            "day": 2,
            "kind": "day2",
            "reward": _clean_reward_msg(str(reward_cfg.get("reward_message") or reward_cfg.get("reward_label") or "")),
        })
    if reward_cfg.get("streak_enabled"):
        for item in sorted(reward_cfg.get("streak") or [], key=lambda x: int(x.get("day") or 0)):
            d = int(item.get("day") or 0)
            if d > 0:
                streak_milestones.append({
                    "day": d,
                    "kind": "streak",
                    "reward": _clean_reward_msg(str(item.get("message") or "")),
                })

    my_streak = 0
    if user_id is not None:
        from apps.api.app.core.retention import streak_of
        my_streak = int(streak_of(session, user_id, reward_srv.id, today) or 0)

    return {
        "server": {
            "slug": server.slug,
            "name": server.name,
            "host": server.host,
            "port": server.port,
        },
        "rewards_server": {
            "slug": reward_srv.slug,
            "name": reward_srv.name,
        },
        "enabled": bool(rvcfg.get("enabled")),
        "reward_text": _clean_reward_msg(str(rvcfg.get("message") or "")),
        "providers": providers,
        "leaderboard_30d": [{"nickname": nick, "votes": int(cnt)} for nick, cnt in lb_rows],
        "total_votes_30d": total_votes_30d,
        "my_votes_30d": my_votes_30d,
        "my_streak": my_streak,
        "streak_milestones": streak_milestones,
        "next_reset_msk": next_reset.isoformat(),
    }
