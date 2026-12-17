"""24/7 organic load-testing schedule controller for the local Rust bot pool.

Maintains a realistic diurnal player curve (e.g. 1-2 players at 04:00 MSK,
gradual daytime growth, ~45-50 peak around 19:30 MSK with organic variance
and periodic join/quit churn) while automatically provisioning test VoidRP
accounts, legal consents, and launcher PlayTickets before each spawn.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import secrets
from collections import deque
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

SCHEDULE_FILE = Path(__file__).resolve().parents[4] / "data" / "bot_schedule.json"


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
    max_bots: int = Field(default=50, ge=1, le=50)
    variance: int = Field(default=4, ge=0, le=15)
    churn_min_minutes: int = Field(default=3, ge=1, le=120)
    churn_max_minutes: int = Field(default=9, ge=1, le=180)
    nicknames: list[str] = Field(default_factory=list)
    prefix: str = Field(default="TestBot_", max_length=12)
    jitter: bool = True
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


def compute_curve_base(cfg: BotScheduleConfig, minute_of_day: int) -> float:
    """Asymmetric smooth cosine curve from trough (e.g. 04:00) to peak (e.g. 19:30)."""
    peak_m = _parse_hhmm(cfg.peak_time, 19 * 60 + 30)
    trough_m = _parse_hhmm(cfg.trough_time, 4 * 60)
    lo = min(cfg.min_bots, cfg.max_bots)
    hi = max(cfg.min_bots, cfg.max_bots)
    # Keep the curve center slightly below max_bots when variance > 0 so peak
    # organically fluctuates (e.g. 44..50) rather than flat-lining at 50.
    effective_hi = max(float(lo), float(hi) - min(cfg.variance * 0.55, (hi - lo) * 0.15))

    d_up = (peak_m - trough_m) % 1440
    if d_up == 0:
        d_up = 720
    d_down = 1440 - d_up

    since_trough = (minute_of_day - trough_m) % 1440
    if since_trough <= d_up:
        u = since_trough / max(d_up, 1)
        # Slightly steeper afternoon climb, gentler early morning
        shaped = u ** 1.18
        factor = 0.5 * (1.0 - math.cos(math.pi * shaped))
    else:
        u = (since_trough - d_up) / max(d_down, 1)
        factor = 0.5 * (1.0 + math.cos(math.pi * u))

    return lo + (effective_hi - lo) * factor


class BotScheduler:
    def __init__(self) -> None:
        self.config: BotScheduleConfig = self._load_config()
        self._task: asyncio.Task[None] | None = None
        self._wakeup = asyncio.Event()
        self._drift: float = 0.0
        self._next_drift_at: datetime = datetime.now()
        self._next_churn_at: datetime = datetime.now() + timedelta(minutes=4)
        self._recent_quits: dict[str, datetime] = {}  # nick_lower -> cooldown_until
        self._events: deque[dict[str, str]] = deque(maxlen=25)
        self._last_active: int = 0
        self._last_target: int = 0
        self._pw_hash_cache: list[str] = []

    def _load_config(self) -> BotScheduleConfig:
        try:
            if SCHEDULE_FILE.exists():
                raw = json.loads(SCHEDULE_FILE.read_text(encoding="utf-8"))
                return BotScheduleConfig.model_validate(raw)
        except Exception as exc:
            logger.warning("Failed to load bot_schedule.json: %s", exc)
        return BotScheduleConfig()

    def _save_config(self) -> None:
        try:
            SCHEDULE_FILE.parent.mkdir(parents=True, exist_ok=True)
            SCHEDULE_FILE.write_text(
                json.dumps(self.config.model_dump(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.error("Failed to save bot_schedule.json: %s", exc)

    def _tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.config.timezone)
        except Exception:
            return ZoneInfo("Europe/Moscow")

    def _now_local(self) -> datetime:
        return datetime.now(self._tz())

    def _record_event(self, text: str) -> None:
        ts = self._now_local().strftime("%H:%M:%S")
        self._events.append({"ts": ts, "text": text})

    def update_config(self, new_cfg: BotScheduleConfig) -> BotScheduleConfig:
        if new_cfg.churn_max_minutes < new_cfg.churn_min_minutes:
            new_cfg.churn_max_minutes = new_cfg.churn_min_minutes
        if new_cfg.max_bots < new_cfg.min_bots:
            new_cfg.max_bots = new_cfg.min_bots
        was_enabled = self.config.enabled
        self.config = new_cfg
        self._save_config()
        if new_cfg.enabled and not was_enabled:
            self._next_churn_at = datetime.now() + timedelta(
                minutes=random.uniform(new_cfg.churn_min_minutes, new_cfg.churn_max_minutes)
            )
            self._record_event(f"Расписание 24/7 включено (пик {new_cfg.peak_time} до {new_cfg.max_bots})")
        elif not new_cfg.enabled and was_enabled:
            self._record_event("Расписание 24/7 остановлено")
        self._wakeup.set()
        return self.config

    def current_target(self) -> int:
        now = self._now_local()
        minute = now.hour * 60 + now.minute
        base = compute_curve_base(self.config, minute)
        lo = min(self.config.min_bots, self.config.max_bots)
        hi = max(self.config.min_bots, self.config.max_bots)
        # Scale variance gently with current curve level: at night (1-2 bots)
        # keep swing within [0, +1], near peak allow full ±variance.
        span = max(hi - lo, 1)
        ratio = max(0.0, min(1.0, (base - lo) / span))
        if ratio < 0.12:
            # Night mode (e.g. 04:00): allow 1..2 naturally
            eff_drift = 1.0 if self._drift > 0.25 else 0.0
        else:
            eff_drift = self._drift * (0.35 + 0.65 * ratio)
        target = int(round(base + eff_drift))
        return max(lo, min(hi, target))

    def build_curve_preview(self) -> list[dict[str, Any]]:
        points = []
        for slot in range(48):
            m = slot * 30
            points.append(
                {
                    "time": f"{m // 60:02d}:{m % 60:02d}",
                    "minutes": m,
                    "target": round(compute_curve_base(self.config, m), 1),
                }
            )
        return points

    def get_snapshot(self) -> dict[str, Any]:
        now_local = self._now_local()
        churn_in = max(0, int((self._next_churn_at - datetime.now()).total_seconds()))
        return {
            "config": self.config.model_dump(),
            "status": {
                "now_local": now_local.strftime("%H:%M"),
                "now_minutes": now_local.hour * 60 + now_local.minute,
                "timezone": self.config.timezone,
                "target_now": self.current_target(),
                "active_now": self._last_active,
                "next_churn_in_sec": churn_in if self.config.enabled else 0,
                "recent_events": list(self._events),
            },
            "curve": self.build_curve_preview(),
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

    def _build_candidate_pool(self) -> list[str]:
        pool: list[str] = []
        seen: set[str] = set()
        for raw in self.config.nicknames:
            nick = clean_mc_nick(raw)
            if len(nick) >= 2 and nick.lower() not in seen:
                seen.add(nick.lower())
                pool.append(nick)

        # Ensure enough reserve nicknames for smooth rotation
        need = max(self.config.max_bots + 15, 65)
        prefix = "".join(c for c in self.config.prefix if (c.isascii() and c.isalnum()) or c == "_")[:12] or "TestBot_"
        idx = 1
        while len(pool) < need and idx < 999:
            cand = f"{prefix}{idx:02d}"
            idx += 1
            if cand.lower() not in seen:
                seen.add(cand.lower())
                pool.append(cand)
        return pool

    def _step_drift(self) -> None:
        now = datetime.now()
        if now < self._next_drift_at:
            return
        v = float(self.config.variance)
        if v <= 0:
            self._drift = 0.0
        else:
            # Mean-reverting random walk so online fluctuates organically
            step = random.choice([-1.0, -0.5, 0.0, 0.5, 1.0])
            self._drift = max(-v, min(v, self._drift * 0.78 + step))
        self._next_drift_at = now + timedelta(minutes=random.uniform(2.0, 5.5))

    def _prepare_accounts_and_tickets(self, nicks: list[str]) -> None:
        if not nicks or (not self.config.use_play_tickets and not self.config.auto_create_accounts):
            return
        with SessionLocal() as session:
            target_server_id = None
            if self.config.port == 25570:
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
                    auto_create=self.config.auto_create_accounts,
                    target_server_id=target_server_id,
                    pw_hash_cache=self._pw_hash_cache,
                )
                if user is None:
                    continue
                if self.config.use_play_tickets:
                    try:
                        ticket_svc.issue_for_user(
                            user=user,
                            launcher_version="botpool-1.0",
                            launcher_platform="linux",
                            issued_ip="127.0.0.1",
                        )
                    except PlayTicketValidationError:
                        pass

    async def _tick(self) -> None:
        if not self.config.enabled:
            return

        self._step_drift()
        target = self.current_target()
        self._last_target = target

        base = self._botpool_base()
        headers = self._botpool_headers()
        async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
            resp = await client.get(f"{base}/api/bots", headers=headers)
            if resp.status_code >= 400:
                return
            data = resp.json()
            bots = data.get("bots") or []
            active_nicks = {str(b.get("nick", "")).lower(): b for b in bots}
            active_count = len(bots)
            self._last_active = active_count

            now = datetime.now()
            # Clean expired quit cooldowns
            self._recent_quits = {k: v for k, v in self._recent_quits.items() if v > now}

            if active_count < target:
                diff = target - active_count
                step = 2 if diff >= 8 else 1
                pool = self._build_candidate_pool()
                available = [
                    n for n in pool
                    if n.lower() not in active_nicks and n.lower() not in self._recent_quits
                ]
                if len(available) < step:
                    available = [n for n in pool if n.lower() not in active_nicks]
                if not available:
                    return
                chosen = random.sample(available, k=min(step, len(available)))
                await asyncio.to_thread(self._prepare_accounts_and_tickets, chosen)
                spawn_payload: dict[str, Any] = {
                    "nicknames": chosen,
                    "host": self.config.host,
                    "port": self.config.port,
                    "delay_ms": random.randint(450, 1400),
                    "jitter": self.config.jitter,
                }
                if self.config.auto_island and self.config.port == 25570:
                    mode = "oneblock" if random.random() < 0.7 else "classic"
                    spawn_payload["auto_command"] = f"/is create {mode};/is home"
                s_resp = await client.post(f"{base}/api/bots/spawn", json=spawn_payload, headers=headers)
                if s_resp.status_code < 400:
                    self._record_event(f"+ Зашли: {', '.join(chosen)} (цель {target})")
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
                    self._recent_quits[nick.lower()] = now + timedelta(minutes=12)
                    kicked.append(nick)
                if kicked:
                    self._record_event(f"− Вышли: {', '.join(kicked)} (цель {target})")
                return

            # active_count == target: perform rare natural join/quit churn
            if active_count > 0 and now >= self._next_churn_at:
                non_obs = [b for b in bots if not b.get("is_observer")]
                victim = random.choice(non_obs or bots)
                nick = str(victim.get("nick", ""))
                if nick:
                    await client.post(f"{base}/api/bots/{nick}/kick", headers=headers)
                    self._recent_quits[nick.lower()] = now + timedelta(minutes=15)
                    self._record_event(f"↻ Ротация: вышел {nick} (скоро зайдёт другой)")
                self._next_churn_at = now + timedelta(
                    minutes=random.uniform(self.config.churn_min_minutes, self.config.churn_max_minutes)
                )

    async def _loop(self) -> None:
        logger.info("BotScheduler background loop started (enabled=%s)", self.config.enabled)
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("BotScheduler tick error: %s", exc)

            # Randomised tick interval (14-26s) for natural timing
            wait_sec = random.uniform(14.0, 26.0) if self.config.enabled else 30.0
            self._wakeup.clear()
            try:
                await asyncio.wait_for(self._wakeup.wait(), timeout=wait_sec)
            except asyncio.TimeoutError:
                pass


bot_scheduler = BotScheduler()
