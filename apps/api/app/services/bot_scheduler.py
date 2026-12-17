"""Per-server 24/7 organic load-testing schedule controller for the local Rust bot pool.

Each GameServer slug (e.g. "skyblock", "desert", ...) has its own independent
schedule, nickname pool, diurnal curve, weekend boost, island/activity flags,
and join/quit rotation state.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import secrets
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func
from sqlalchemy.orm import Session

from apps.api.app.config import get_settings
from apps.api.app.core.legal_documents import DOC_DISTRIBUTION
from apps.api.app.core.security import hash_password
from apps.api.app.db import SessionLocal
from apps.api.app.models.game_server import GameServer
from apps.api.app.models.player_account import PlayerAccount
from apps.api.app.models.user import User
from apps.api.app.services.consent_service import ConsentService
from apps.api.app.services.play_ticket_service import PlayTicketService, PlayTicketValidationError

logger = logging.getLogger("voidrp.bot_scheduler")

DATA_DIR = Path(__file__).resolve().parents[4] / "data"
SCHEDULES_FILE = DATA_DIR / "bot_schedules.json"
LEGACY_SCHEDULE_FILE = DATA_DIR / "bot_schedule.json"

DEFAULT_SERVER_PORTS = {
    "skyblock": 25570,
    "desert": 25565,
    "mc_test": 25566,
}


def clean_mc_nick(raw: str) -> str:
    nick_part = raw.strip().split(":", 1)[0].strip()
    return "".join(c for c in nick_part if (c.isascii() and c.isalnum()) or c == "_")[:16]


def ensure_bot_consents(session: Session, user: User) -> None:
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


def get_or_create_bot_user(
    session: Session,
    nick: str,
    *,
    auto_create: bool,
    target_server_id: UUID | None,
    pw_hash_cache: list[str],
    raw_password: str | None = None,
) -> tuple[User | None, bool]:
    pa = (
        session.query(PlayerAccount)
        .filter(func.lower(PlayerAccount.minecraft_nickname) == nick.lower())
        .first()
    )
    if pa is not None and pa.user is not None:
        if pa.user.signup_source == "botpool":
            ensure_bot_consents(session, pa.user)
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
    ensure_bot_consents(session, user)
    session.commit()
    return user, True


def _parse_hhmm(value: str, fallback: int) -> int:
    try:
        parts = value.strip().split(":")
        h = int(parts[0]) % 24
        m = int(parts[1]) % 60
        return h * 60 + m
    except Exception:
        return fallback


class BotScheduleConfig(BaseModel):
    enabled: bool = False
    host: str = Field(default="127.0.0.1", max_length=64)
    port: int = Field(default=25570, ge=1, le=65535)
    timezone: str = Field(default="Europe/Moscow", max_length=64)
    peak_time: str = Field(default="19:30", max_length=5)
    trough_time: str = Field(default="04:00", max_length=5)
    min_bots: int = Field(default=1, ge=0, le=50)
    max_bots: int = Field(default=44, ge=1, le=50)
    weekend_boost_pct: int = Field(default=15, ge=0, le=50)
    variance: int = Field(default=4, ge=0, le=15)
    churn_min_minutes: int = Field(default=3, ge=1, le=120)
    churn_max_minutes: int = Field(default=9, ge=1, le=180)
    nicknames: list[str] = Field(default_factory=list)
    prefix: str = Field(default="TestBot_", max_length=12)
    jitter: bool = True
    activity: bool = True
    activity_commands: list[str] = Field(default_factory=lambda: ["/bal", "/is level", "/quests"])
    use_play_tickets: bool = True
    auto_create_accounts: bool = True
    auto_island: bool = True

    @field_validator("peak_time", "trough_time")
    @classmethod
    def _validate_hhmm(cls, v: str) -> str:
        mins = _parse_hhmm(v, -1)
        if mins < 0:
            raise ValueError("Формат времени HH:MM")
        return f"{mins // 60:02d}:{mins % 60:02d}"


def default_config_for_server(server_slug: str) -> BotScheduleConfig:
    slug = (server_slug or "skyblock").strip().lower()
    is_sb = slug == "skyblock"
    return BotScheduleConfig(
        host="127.0.0.1",
        port=DEFAULT_SERVER_PORTS.get(slug, 25570),
        auto_island=is_sb,
        activity_commands=["/bal", "/is level", "/quests"] if is_sb else [],
    )


def compute_curve_base(cfg: BotScheduleConfig, minute_of_day: int, *, is_weekend: bool = False) -> float:
    """Asymmetric smooth cosine curve from trough (e.g. 04:00) to peak (e.g. 19:30)."""
    peak_m = _parse_hhmm(cfg.peak_time, 19 * 60 + 30)
    trough_m = _parse_hhmm(cfg.trough_time, 4 * 60)
    lo = min(cfg.min_bots, cfg.max_bots)
    hi_raw = max(cfg.min_bots, cfg.max_bots)
    if is_weekend and cfg.weekend_boost_pct > 0:
        hi = min(50, int(round(hi_raw * (1.0 + cfg.weekend_boost_pct / 100.0))))
    else:
        hi = hi_raw
    effective_hi = max(float(lo), float(hi) - min(cfg.variance * 0.55, (hi - lo) * 0.15))

    d_up = (peak_m - trough_m) % 1440
    if d_up == 0:
        d_up = 720
    d_down = 1440 - d_up

    since_trough = (minute_of_day - trough_m) % 1440
    if since_trough <= d_up:
        u = since_trough / max(d_up, 1)
        shaped = u ** 1.18
        factor = 0.5 * (1.0 - math.cos(math.pi * shaped))
    else:
        u = (since_trough - d_up) / max(d_down, 1)
        factor = 0.5 * (1.0 + math.cos(math.pi * u))

    return lo + (effective_hi - lo) * factor


@dataclass
class _ServerRuntime:
    drift: float = 0.0
    next_drift_at: datetime = field(default_factory=datetime.now)
    next_churn_at: datetime = field(default_factory=lambda: datetime.now() + timedelta(minutes=4))
    recent_quits: dict[str, datetime] = field(default_factory=dict)
    events: deque[dict[str, str]] = field(default_factory=lambda: deque(maxlen=25))
    last_active: int = 0
    last_target: int = 0


class BotScheduler:
    def __init__(self) -> None:
        self.configs: dict[str, BotScheduleConfig] = self._load_configs()
        self._rt: dict[str, _ServerRuntime] = {}
        self._task: asyncio.Task[None] | None = None
        self._wakeup = asyncio.Event()
        self._pw_hash_cache: list[str] = []

    def _load_configs(self) -> dict[str, BotScheduleConfig]:
        out: dict[str, BotScheduleConfig] = {}
        try:
            if SCHEDULES_FILE.exists():
                raw = json.loads(SCHEDULES_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for slug, item in raw.items():
                        try:
                            out[slug] = BotScheduleConfig.model_validate(item)
                        except Exception:
                            pass
            elif LEGACY_SCHEDULE_FILE.exists():
                raw = json.loads(LEGACY_SCHEDULE_FILE.read_text(encoding="utf-8"))
                out["skyblock"] = BotScheduleConfig.model_validate(raw)
        except Exception as exc:
            logger.warning("Failed to load bot_schedules.json: %s", exc)
        if "skyblock" not in out:
            out["skyblock"] = default_config_for_server("skyblock")
        return out

    def _save_configs(self) -> None:
        try:
            SCHEDULES_FILE.parent.mkdir(parents=True, exist_ok=True)
            data = {slug: cfg.model_dump() for slug, cfg in self.configs.items()}
            SCHEDULES_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.error("Failed to save bot_schedules.json: %s", exc)

    def get_config(self, server_slug: str) -> BotScheduleConfig:
        slug = (server_slug or "skyblock").strip().lower()
        if slug not in self.configs:
            self.configs[slug] = default_config_for_server(slug)
        return self.configs[slug]

    def _runtime(self, server_slug: str) -> _ServerRuntime:
        slug = (server_slug or "skyblock").strip().lower()
        if slug not in self._rt:
            self._rt[slug] = _ServerRuntime()
        return self._rt[slug]

    def _tz(self, cfg: BotScheduleConfig) -> ZoneInfo:
        try:
            return ZoneInfo(cfg.timezone)
        except Exception:
            return ZoneInfo("Europe/Moscow")

    def _now_local(self, cfg: BotScheduleConfig) -> datetime:
        return datetime.now(self._tz(cfg))

    def _record_event(self, slug: str, cfg: BotScheduleConfig, text: str) -> None:
        ts = self._now_local(cfg).strftime("%H:%M:%S")
        self._runtime(slug).events.append({"ts": ts, "text": text})

    def update_config(self, server_slug: str, new_cfg: BotScheduleConfig) -> BotScheduleConfig:
        slug = (server_slug or "skyblock").strip().lower()
        if new_cfg.churn_max_minutes < new_cfg.churn_min_minutes:
            new_cfg.churn_max_minutes = new_cfg.churn_min_minutes
        if new_cfg.max_bots < new_cfg.min_bots:
            new_cfg.max_bots = new_cfg.min_bots
        prev = self.configs.get(slug)
        was_enabled = bool(prev and prev.enabled)
        self.configs[slug] = new_cfg
        self._save_configs()
        rt = self._runtime(slug)
        if new_cfg.enabled and not was_enabled:
            rt.next_churn_at = datetime.now() + timedelta(
                minutes=random.uniform(new_cfg.churn_min_minutes, new_cfg.churn_max_minutes)
            )
            self._record_event(slug, new_cfg, f"Расписание 24/7 включено ({slug}, пик {new_cfg.peak_time} до {new_cfg.max_bots})")
        elif not new_cfg.enabled and was_enabled:
            self._record_event(slug, new_cfg, f"Расписание 24/7 остановлено ({slug})")
        self._wakeup.set()
        return new_cfg

    def current_target(self, server_slug: str) -> int:
        slug = (server_slug or "skyblock").strip().lower()
        cfg = self.get_config(slug)
        rt = self._runtime(slug)
        now = self._now_local(cfg)
        minute = now.hour * 60 + now.minute
        is_weekend = now.weekday() >= 5
        base = compute_curve_base(cfg, minute, is_weekend=is_weekend)
        lo = min(cfg.min_bots, cfg.max_bots)
        hi_raw = max(cfg.min_bots, cfg.max_bots)
        hi = min(50, int(round(hi_raw * (1.0 + cfg.weekend_boost_pct / 100.0)))) if (is_weekend and cfg.weekend_boost_pct > 0) else hi_raw

        span = max(hi - lo, 1)
        ratio = max(0.0, min(1.0, (base - lo) / span))
        if ratio < 0.12:
            eff_drift = 1.0 if rt.drift > 0.25 else 0.0
        else:
            eff_drift = rt.drift * (0.35 + 0.65 * ratio)
        target = int(round(base + eff_drift))
        return max(lo, min(hi, target))

    def build_curve_preview(self, cfg: BotScheduleConfig) -> list[dict[str, Any]]:
        points = []
        for slot in range(48):
            m = slot * 30
            points.append(
                {
                    "time": f"{m // 60:02d}:{m % 60:02d}",
                    "minutes": m,
                    "target": round(compute_curve_base(cfg, m, is_weekend=False), 1),
                    "weekend_target": round(compute_curve_base(cfg, m, is_weekend=True), 1),
                }
            )
        return points

    def get_snapshot(self, server_slug: str) -> dict[str, Any]:
        slug = (server_slug or "skyblock").strip().lower()
        cfg = self.get_config(slug)
        rt = self._runtime(slug)
        now_local = self._now_local(cfg)
        churn_in = max(0, int((rt.next_churn_at - datetime.now()).total_seconds()))
        return {
            "server_slug": slug,
            "config": cfg.model_dump(),
            "status": {
                "now_local": now_local.strftime("%H:%M"),
                "now_minutes": now_local.hour * 60 + now_local.minute,
                "is_weekend": now_local.weekday() >= 5,
                "timezone": cfg.timezone,
                "target_now": self.current_target(slug),
                "active_now": rt.last_active,
                "next_churn_in_sec": churn_in if cfg.enabled else 0,
                "recent_events": list(rt.events),
            },
            "curve": self.build_curve_preview(cfg),
        }

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="voidrp-bot-scheduler")

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    def _botpool_headers(self) -> dict[str, str]:
        s = get_settings()
        return {"X-Botpool-Secret": s.botpool_secret} if s.botpool_secret else {}

    def _botpool_base(self) -> str:
        return get_settings().botpool_url.rstrip("/")

    def _build_candidate_pool(self, cfg: BotScheduleConfig) -> list[str]:
        pool: list[str] = []
        seen: set[str] = set()
        for raw in cfg.nicknames:
            nick = clean_mc_nick(raw)
            if len(nick) >= 2 and nick.lower() not in seen:
                seen.add(nick.lower())
                pool.append(nick)

        need = max(cfg.max_bots + 15, 65)
        prefix = "".join(c for c in cfg.prefix if (c.isascii() and c.isalnum()) or c == "_")[:12] or "TestBot_"
        idx = 1
        while len(pool) < need and idx < 999:
            cand = f"{prefix}{idx:02d}"
            idx += 1
            if cand.lower() not in seen:
                seen.add(cand.lower())
                pool.append(cand)
        return pool

    def _step_drift(self, slug: str, cfg: BotScheduleConfig) -> None:
        rt = self._runtime(slug)
        now = datetime.now()
        if now < rt.next_drift_at:
            return
        v = float(cfg.variance)
        if v <= 0:
            rt.drift = 0.0
        else:
            step = random.choice([-1.0, -0.5, 0.0, 0.5, 1.0])
            rt.drift = max(-v, min(v, rt.drift * 0.78 + step))
        rt.next_drift_at = now + timedelta(minutes=random.uniform(2.0, 5.5))

    def _prepare_accounts_and_tickets(self, slug: str, cfg: BotScheduleConfig, nicks: list[str]) -> None:
        if not nicks or (not cfg.use_play_tickets and not cfg.auto_create_accounts):
            return
        with SessionLocal() as session:
            row = session.query(GameServer.id).filter(GameServer.slug == slug).first()
            target_server_id = row[0] if row else None
            if target_server_id is None and cfg.port == 25570:
                row = session.query(GameServer.id).filter(GameServer.slug == "skyblock").first()
                target_server_id = row[0] if row else None
            if target_server_id is None:
                row = session.query(GameServer.id).filter(GameServer.is_default.is_(True)).first()
                target_server_id = row[0] if row else None
            if target_server_id is None:
                return

            ticket_svc = PlayTicketService(session, target_server_id)
            for nick in nicks:
                user, _ = get_or_create_bot_user(
                    session,
                    nick,
                    auto_create=cfg.auto_create_accounts,
                    target_server_id=target_server_id,
                    pw_hash_cache=self._pw_hash_cache,
                )
                if user is None:
                    continue
                if cfg.use_play_tickets:
                    try:
                        ticket_svc.issue_for_user(
                            user=user,
                            launcher_version="botpool-1.0",
                            launcher_platform="linux",
                            issued_ip="127.0.0.1",
                        )
                    except PlayTicketValidationError:
                        pass

    async def _tick_server(self, slug: str, cfg: BotScheduleConfig) -> None:
        self._step_drift(slug, cfg)
        rt = self._runtime(slug)
        target = self.current_target(slug)
        rt.last_target = target

        base = self._botpool_base()
        headers = self._botpool_headers()
        async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
            resp = await client.get(f"{base}/api/bots", params={"server_slug": slug}, headers=headers)
            if resp.status_code >= 400:
                return
            data = resp.json()
            bots = data.get("bots") or []
            active_nicks = {str(b.get("nick", "")).lower(): b for b in bots}
            active_count = len(bots)
            rt.last_active = active_count

            now = datetime.now()
            rt.recent_quits = {k: v for k, v in rt.recent_quits.items() if v > now}

            if active_count < target:
                diff = target - active_count
                if diff >= 15:
                    step = 5
                elif diff >= 6:
                    step = 3
                else:
                    step = 1
                pool = self._build_candidate_pool(cfg)
                available = [
                    n for n in pool
                    if n.lower() not in active_nicks and n.lower() not in rt.recent_quits
                ]
                if len(available) < step:
                    available = [n for n in pool if n.lower() not in active_nicks]
                if not available:
                    return
                chosen = random.sample(available, k=min(step, len(available)))
                await asyncio.to_thread(self._prepare_accounts_and_tickets, slug, cfg, chosen)
                spawn_payload: dict[str, Any] = {
                    "server_slug": slug,
                    "nicknames": chosen,
                    "host": cfg.host,
                    "port": cfg.port,
                    "delay_ms": random.randint(550, 1100) if diff >= 6 else random.randint(450, 1400),
                    "jitter": cfg.jitter,
                    "activity": cfg.activity,
                    "activity_commands": cfg.activity_commands,
                }
                if cfg.auto_island and (slug == "skyblock" or cfg.port == 25570):
                    mode = "oneblock" if random.random() < 0.7 else "classic"
                    spawn_payload["auto_command"] = f"/is create {mode};/is home"
                s_resp = await client.post(f"{base}/api/bots/spawn", json=spawn_payload, headers=headers)
                if s_resp.status_code < 400:
                    self._record_event(slug, cfg, f"+ Зашли: {', '.join(chosen)} (цель {target})")
                return

            if active_count > target:
                diff = active_count - target
                step = 2 if diff >= 8 else 1
                non_obs = [b for b in bots if not b.get("is_observer")]
                candidates = non_obs if len(non_obs) >= step else bots
                chosen_bots = random.sample(candidates, k=min(step, len(candidates)))
                kicked = []
                for b in chosen_bots:
                    nick = str(b.get("nick", ""))
                    if not nick:
                        continue
                    await client.post(f"{base}/api/bots/{nick}/kick", headers=headers)
                    rt.recent_quits[nick.lower()] = now + timedelta(minutes=12)
                    kicked.append(nick)
                if kicked:
                    self._record_event(slug, cfg, f"− Вышли: {', '.join(kicked)} (цель {target})")
                return

            if active_count > 0 and now >= rt.next_churn_at:
                non_obs = [b for b in bots if not b.get("is_observer")]
                victim = random.choice(non_obs or bots)
                nick = str(victim.get("nick", ""))
                if nick:
                    await client.post(f"{base}/api/bots/{nick}/kick", headers=headers)
                    rt.recent_quits[nick.lower()] = now + timedelta(minutes=15)
                    self._record_event(slug, cfg, f"↻ Ротация: вышел {nick} (скоро зайдёт другой)")
                rt.next_churn_at = now + timedelta(
                    minutes=random.uniform(cfg.churn_min_minutes, cfg.churn_max_minutes)
                )

    async def _loop(self) -> None:
        logger.info("BotScheduler per-server background loop started")
        while True:
            any_enabled = False
            for slug, cfg in list(self.configs.items()):
                if not cfg.enabled:
                    continue
                any_enabled = True
                try:
                    await self._tick_server(slug, cfg)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("BotScheduler tick error (%s): %s", slug, exc)

            # Fast warm-restore wave when a server is far below target (e.g. after voidrp-botpool restart)
            max_deficit = 0
            for slug, cfg in self.configs.items():
                if cfg.enabled:
                    rt = self._runtime(slug)
                    max_deficit = max(max_deficit, rt.last_target - rt.last_active)

            if not any_enabled:
                wait_sec = 30.0
            elif max_deficit >= 15:
                wait_sec = random.uniform(6.0, 9.0)
            elif max_deficit >= 6:
                wait_sec = random.uniform(8.0, 12.0)
            else:
                wait_sec = random.uniform(14.0, 26.0)
            self._wakeup.clear()
            try:
                await asyncio.wait_for(self._wakeup.wait(), timeout=wait_sec)
            except asyncio.TimeoutError:
                pass


bot_scheduler = BotScheduler()
