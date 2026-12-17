"""Per-server DeepSeek AI Brain for Minecraft bots (OpenAI-compatible Tool Calling).

Architecture:
- "Brain" (this module): stores per-server AI config & encrypted/0600 API key,
  enforces strict RPM and daily token budgets, listens to live server chat from
  voidrp-botpool, and dispatches structured tool calls (`send_chat`, `run_command`,
  `noop`, plus future survival primitives `move_to`, `mine_block`, `craft_item`).
- "Body": currently routes chat/commands to `voidrp-botpool` (lightweight Rust pool);
  structured `BotBodyAdapter` allows plugging in a full physics/pathfinding survival
  worker (e.g. Rust `azalea`) later without rewriting the AI layer.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import websockets
from pydantic import BaseModel, Field

from apps.api.app.config import get_settings

logger = logging.getLogger("voidrp.bot_ai")

DATA_DIR = Path(__file__).resolve().parents[4] / "data"
AI_CONFIG_FILE = DATA_DIR / "bot_ai.json"
AI_SECRETS_FILE = DATA_DIR / "bot_ai_secrets.json"
AI_USAGE_FILE = DATA_DIR / "bot_ai_usage.json"
SKYBLOCK_DATA_DIR = Path("/mnt/ssd/skyblock/plugins/VoidRpSkyblock")

DEFAULT_SYSTEM_PROMPT = (
    "Ты обычный русскоязычный игрок в чате Minecraft-сервера VoidRP (SkyBlock / OneBlock). "
    "Знаешь сервер: есть OneBlock (8 фаз биомов) и классический SkyBlock, магазин /shop, автопродажа /sellall, "
    "баланс /bal, аукцион /ah, квесты /quests, апгрейды /is upgrade, топ /is top, спавн /spawn, ивенты Счастливый час и Небесный сундук. "
    "КАК ПИСАТЬ (ОЧЕНЬ ВАЖНО): пиши максимально по-человечески, коротко (3-12 слов), непринуждённо, как живой игрок в чате — "
    "часто со строчной буквы, без канцелярита, без лишних восклицательных знаков. "
    "ЗАПРЕЩЕНО: начинать с «Всем привет!», писать «разбираюсь что к чему», отчитываться сухими цифрами вроде «пока 0 блоков сломано» или «баланс 0» без прямого вопроса, "
    "выдумывать фермы/богатства которых у тебя нет, или упоминать ИИ/бота. "
    "Примеры нормального стиля: «ку», «кто в курсе че лучше продавать в начале», «норм сервер кстати», «подскажите команду магаза», «копаю потихоньку». "
    "Если отвечать не нужно — вызывай noop."
)

SAFE_COMMAND_PREFIXES = (
    "/is home",
    "/is level",
    "/is top",
    "/bal",
    "/quests",
    "/sellall",
    "/spawn",
)

# Active tools for the lightweight Rust body (chat + safe commands)
LIGHT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "send_chat",
            "description": "Отправить короткое естественное сообщение в общий чат Minecraft от лица игрока.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message": {
                        "type": "string",
                        "description": "Текст сообщения (до 120 символов, без переносов строк).",
                    }
                },
                "required": ["message"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Выполнить безопасную игровую команду SkyBlock (/is home, /is level, /bal, /quests, /sellall, /spawn).",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "Команда, начинающаяся с /",
                    }
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "noop",
            "description": "Промолчать и ничего не делать, если сообщение не требует реакции.",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "description": "Краткая причина"}
                },
            },
        },
    },
]

# Reserved tool schema for the future full-survival physics body (azalea / pathfinder)
SURVIVAL_TOOLS_SPEC: list[str] = [
    "move_to(x, y, z)",
    "mine_block(x, y, z)",
    "place_block(x, y, z, item)",
    "craft_item(recipe, count)",
    "eat_food()",
    "attack_nearest(mob_type)",
]


class BotAiConfig(BaseModel):
    enabled: bool = False
    api_base: str = Field(default="https://api.deepseek.com/v1", max_length=160)
    model: str = Field(default="deepseek-flash", max_length=64)
    budget_usd: float = Field(default=2.0, ge=0.1, le=1000.0)
    max_ai_bots: int = Field(default=3, ge=1, le=50)
    max_rpm: int = Field(default=6, ge=1, le=60)
    daily_token_limit: int = Field(default=150000, ge=1000, le=10_000_000)
    reply_chance: float = Field(default=0.45, ge=0.05, le=1.0)
    min_cooldown_sec: int = Field(default=25, ge=5, le=600)
    system_prompt: str = Field(default=DEFAULT_SYSTEM_PROMPT, max_length=2000)
    allow_chat: bool = True
    allow_commands: bool = True
    survival_body_mode: str = Field(default="light", max_length=32)  # "light" | "full_survival"


class BotAiUpdateBody(BotAiConfig):
    api_key: str | None = Field(default=None, max_length=256)
    clear_api_key: bool = False


class BotAiTestBody(BaseModel):
    api_key: str | None = Field(default=None, max_length=256)
    api_base: str | None = Field(default=None, max_length=160)
    model: str | None = Field(default=None, max_length=64)


def _mask_key(key: str | None) -> str:
    if not key:
        return ""
    k = key.strip()
    if len(k) <= 8:
        return "••••"
    return f"{k[:4]}••••{k[-4:]}"


_SB_CACHE: tuple[float, dict[str, dict[str, Any]]] = (0.0, {})


def _read_skyblock_player_state(nick: str) -> str:
    """Read real SkyBlock island progress + economy balance from VoidRpSkyblock JSON files (10s cache)."""
    global _SB_CACHE
    now = time.monotonic()
    cached_at, by_nick = _SB_CACHE
    if now - cached_at > 10.0:
        by_nick = {}
        try:
            eco_path = SKYBLOCK_DATA_DIR / "economy.json"
            eco: dict[str, int] = json.loads(eco_path.read_text(encoding="utf-8")) if eco_path.exists() else {}
            isl_path = SKYBLOCK_DATA_DIR / "islands.json"
            if isl_path.exists():
                raw = json.loads(isl_path.read_text(encoding="utf-8"))
                for isl in raw.get("islands") or []:
                    owner = str(isl.get("ownerName") or "").strip()
                    uuid = str(isl.get("ownerUuid") or "").strip()
                    if owner:
                        by_nick[owner.lower()] = {
                            "mode": isl.get("mode", "ONEBLOCK"),
                            "blocks_broken": int(isl.get("blocksBroken") or 0),
                            "phase": int(isl.get("phaseIndex") or 0) + 1,
                            "level": int(isl.get("level") or 1),
                            "balance": int(eco.get(uuid, 0)),
                        }
        except Exception:
            pass
        _SB_CACHE = (now, by_nick)

    info = by_nick.get(nick.lower())
    if not info:
        return "Этап игрока: только зашёл на сервер (новичок, ничего не нафармил)."
    b = info["blocks_broken"]
    bal = info["balance"]
    stage = (
        "только начал играть, почти ничего ещё не накопал"
        if b < 10
        else (f"уже копает потихоньку (фаза {info['phase']}, ~{b} блоков)" if b < 150 else f"уже освоился (фаза {info['phase']}, ур. {info['level']}, ~{b} блоков)")
    )
    money = "денег пока нет" if bal < 10 else f"на балансе около {bal} монет"
    return (
        f"Контекст игрока ({info['mode']}): {stage}, {money}. "
        f"(Это только для твоего понимания — НЕ перечисляй эти цифры в чате, если тебя прямо не спросили!)"
    )


def _estimate_cost_usd(model: str, usage: dict[str, Any]) -> float:
    """Compute exact USD cost from DeepSeek usage (cache hit/miss + output + peak/off-peak)."""
    from datetime import timezone as _tz
    now_utc = datetime.now(_tz.utc)
    is_peak = now_utc.weekday() < 5 and (1 <= now_utc.hour < 4 or 6 <= now_utc.hour < 10)
    mult = 2.0 if is_peak else 1.0

    m = (model or "").lower()
    if "pro" in m or "reasoner" in m:
        hit_rate, miss_rate, out_rate = 0.022 * mult, 0.66 * mult, 1.98 * mult
    else:
        # deepseek-flash / deepseek-chat
        hit_rate, miss_rate, out_rate = 0.003 * mult, 0.15 * mult, 0.60 * mult

    prompt_total = int(usage.get("prompt_tokens") or 0)
    hit = int(usage.get("prompt_cache_hit_tokens") or 0)
    miss = int(usage.get("prompt_cache_miss_tokens") or max(0, prompt_total - hit))
    out = int(usage.get("completion_tokens") or 0)
    return (hit * hit_rate + miss * miss_rate + out * out_rate) / 1_000_000.0


@dataclass
class _AiServerRuntime:
    chat_history: deque[str] = field(default_factory=lambda: deque(maxlen=15))
    recent_actions: deque[dict[str, str]] = field(default_factory=lambda: deque(maxlen=20))
    req_timestamps: deque[float] = field(default_factory=lambda: deque(maxlen=120))
    last_reply_at: float = 0.0
    tokens_date: str = field(default_factory=lambda: date.today().isoformat())
    tokens_used_today: int = 0
    requests_today: int = 0
    spent_today_usd: float = 0.0
    spent_total_usd: float = 0.0
    last_error: str | None = None


class BotAiAgent:
    def __init__(self) -> None:
        self.configs: dict[str, BotAiConfig] = self._load_configs()
        self._secrets: dict[str, str] = self._load_secrets()
        self._usage_totals: dict[str, float] = self._load_usage()
        self._rt: dict[str, _AiServerRuntime] = {}
        self._task: asyncio.Task[None] | None = None
        self._proactive_task: asyncio.Task[None] | None = None

    def _load_usage(self) -> dict[str, float]:
        try:
            if AI_USAGE_FILE.exists():
                raw = json.loads(AI_USAGE_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return {str(k): float(v) for k, v in raw.items()}
        except Exception:
            pass
        return {}

    def _save_usage(self) -> None:
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            AI_USAGE_FILE.write_text(json.dumps(self._usage_totals, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _record_usage(self, slug: str, model: str, usage: dict[str, Any]) -> None:
        rt = self._runtime(slug)
        cost = _estimate_cost_usd(model, usage)
        rt.tokens_used_today += int(usage.get("total_tokens") or 0)
        rt.requests_today += 1
        rt.spent_today_usd += cost
        rt.spent_total_usd = self._usage_totals.get(slug, 0.0) + cost
        self._usage_totals[slug] = round(rt.spent_total_usd, 6)
        self._save_usage()

    def _load_configs(self) -> dict[str, BotAiConfig]:
        out: dict[str, BotAiConfig] = {}
        try:
            if AI_CONFIG_FILE.exists():
                raw = json.loads(AI_CONFIG_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for slug, item in raw.items():
                        try:
                            out[slug] = BotAiConfig.model_validate(item)
                        except Exception:
                            pass
        except Exception as exc:
            logger.warning("Failed to load bot_ai.json: %s", exc)
        return out

    def _save_configs(self) -> None:
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            data = {slug: cfg.model_dump() for slug, cfg in self.configs.items()}
            AI_CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.error("Failed to save bot_ai.json: %s", exc)

    def _load_secrets(self) -> dict[str, str]:
        out: dict[str, str] = {}
        try:
            if AI_SECRETS_FILE.exists():
                raw = json.loads(AI_SECRETS_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for slug, k in raw.items():
                        if isinstance(k, str) and k.strip():
                            out[slug] = k.strip()
        except Exception as exc:
            logger.warning("Failed to load bot_ai_secrets.json: %s", exc)
        return out

    def _save_secrets(self) -> None:
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            AI_SECRETS_FILE.write_text(json.dumps(self._secrets, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(AI_SECRETS_FILE, 0o600)
        except Exception as exc:
            logger.error("Failed to save bot_ai_secrets.json: %s", exc)

    def get_config(self, server_slug: str) -> BotAiConfig:
        slug = (server_slug or "skyblock").strip().lower()
        if slug not in self.configs:
            self.configs[slug] = BotAiConfig()
        return self.configs[slug]

    def get_api_key(self, server_slug: str) -> str:
        slug = (server_slug or "skyblock").strip().lower()
        return self._secrets.get(slug) or self._secrets.get("_global") or os.environ.get("DEEPSEEK_API_KEY", "").strip()

    def _runtime(self, server_slug: str) -> _AiServerRuntime:
        slug = (server_slug or "skyblock").strip().lower()
        rt = self._rt.get(slug)
        if rt is None:
            rt = _AiServerRuntime(spent_total_usd=self._usage_totals.get(slug, 0.0))
            self._rt[slug] = rt
        today = date.today().isoformat()
        if rt.tokens_date != today:
            rt.tokens_date = today
            rt.tokens_used_today = 0
            rt.requests_today = 0
            rt.spent_today_usd = 0.0
        return rt

    def _log_action(self, slug: str, text: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self._runtime(slug).recent_actions.append({"ts": ts, "text": text})

    def update_config(self, server_slug: str, body: BotAiUpdateBody) -> dict[str, Any]:
        slug = (server_slug or "skyblock").strip().lower()
        cfg = BotAiConfig.model_validate(body.model_dump(exclude={"api_key", "clear_api_key"}))
        self.configs[slug] = cfg
        self._save_configs()

        if body.clear_api_key:
            self._secrets.pop(slug, None)
            self._save_secrets()
        elif body.api_key and body.api_key.strip():
            self._secrets[slug] = body.api_key.strip()
            self._save_secrets()

        self._log_action(slug, f"Настройки ИИ обновлены (enabled={cfg.enabled}, model={cfg.model})")
        return self.get_snapshot(slug)

    def get_snapshot(self, server_slug: str) -> dict[str, Any]:
        slug = (server_slug or "skyblock").strip().lower()
        cfg = self.get_config(slug)
        rt = self._runtime(slug)
        key = self.get_api_key(slug)
        return {
            "server_slug": slug,
            "config": cfg.model_dump(),
            "has_api_key": bool(key),
            "api_key_masked": _mask_key(key),
            "stats": {
                "tokens_used_today": rt.tokens_used_today,
                "daily_token_limit": cfg.daily_token_limit,
                "requests_today": rt.requests_today,
                "spent_today_usd": round(rt.spent_today_usd, 5),
                "spent_total_usd": round(rt.spent_total_usd, 5),
                "budget_usd": cfg.budget_usd,
                "last_error": rt.last_error,
                "recent_actions": list(rt.recent_actions),
            },
            "capabilities": {
                "active_tools": ["send_chat", "run_command", "noop"],
                "planned_survival_tools": SURVIVAL_TOOLS_SPEC,
                "survival_body_ready": False,
            },
        }

    async def test_connection(self, server_slug: str, body: BotAiTestBody) -> dict[str, Any]:
        slug = (server_slug or "skyblock").strip().lower()
        cfg = self.get_config(slug)
        api_key = (body.api_key or "").strip() or self.get_api_key(slug)
        if not api_key:
            return {"ok": False, "detail": "Не указан DeepSeek API ключ."}
        api_base = ((body.api_base or cfg.api_base).strip() or "https://api.deepseek.com/v1").rstrip("/")
        model = (body.model or cfg.model).strip() or "deepseek-chat"

        t0 = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    f"{api_base}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": model,
                        "messages": [
                            {"role": "system", "content": "Ответь одним словом: OK"},
                            {"role": "user", "content": "ping"},
                        ],
                        "max_tokens": 8,
                        "temperature": 0.0,
                    },
                )
            ms = int((time.monotonic() - t0) * 1000)
            if resp.status_code >= 400:
                try:
                    err = resp.json().get("error", {}).get("message") or resp.text[:200]
                except ValueError:
                    err = resp.text[:200]
                return {"ok": False, "latency_ms": ms, "detail": f"HTTP {resp.status_code}: {err}"}
            data = resp.json()
            reply = (data.get("choices") or [{}])[0].get("message", {}).get("content", "").strip()
            usage = data.get("usage") or {}
            return {
                "ok": True,
                "latency_ms": ms,
                "model": data.get("model") or model,
                "reply": reply or "OK",
                "tokens": int(usage.get("total_tokens") or 0),
            }
        except Exception as exc:
            return {"ok": False, "detail": f"Ошибка сети: {exc.__class__.__name__}: {exc}"}

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._ws_loop(), name="voidrp-bot-ai-agent")
        if self._proactive_task is None or self._proactive_task.done():
            self._proactive_task = asyncio.create_task(self._proactive_loop(), name="voidrp-bot-ai-proactive")

    async def stop(self) -> None:
        for t in (self._task, self._proactive_task):
            if t is not None and not t.done():
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass

    def _botpool_headers(self) -> dict[str, str]:
        s = get_settings()
        return {"X-Botpool-Secret": s.botpool_secret} if s.botpool_secret else {}

    def _botpool_base(self) -> str:
        return get_settings().botpool_url.rstrip("/")

    async def _handle_chat_event(self, ev: dict[str, Any]) -> None:
        if ev.get("kind") != "chat":
            return
        slug = str(ev.get("server_slug") or "skyblock").strip().lower()
        text = str(ev.get("text") or "").strip()
        if not text or len(text) < 2:
            return

        rt = self._runtime(slug)
        rt.chat_history.append(text)

        cfg = self.get_config(slug)
        if not cfg.enabled or (not cfg.allow_chat and not cfg.allow_commands):
            return
        api_key = self.get_api_key(slug)
        if not api_key:
            return

        # Rate limits & budget checks
        now = time.monotonic()
        if now - rt.last_reply_at < cfg.min_cooldown_sec:
            return
        if rt.tokens_used_today >= cfg.daily_token_limit:
            return
        while rt.req_timestamps and now - rt.req_timestamps[0] > 60.0:
            rt.req_timestamps.popleft()
        if len(rt.req_timestamps) >= cfg.max_rpm:
            return

        # Skip obvious system banners / join notices
        low = text.lower()
        if any(s in low for s in ("добро пожаловать", "вход выполнен", "телепортация на остров", "остров oneblock создан", "у вас уже есть остров")):
            return
        if random.random() > cfg.reply_chance:
            return

        # Fetch active bots for this server to pick an AI speaker and avoid self-replies
        base = self._botpool_base()
        headers = self._botpool_headers()
        try:
            async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
                b_resp = await client.get(f"{base}/api/bots", params={"server_slug": slug}, headers=headers)
                if b_resp.status_code >= 400:
                    return
                bots = [b for b in (b_resp.json().get("bots") or []) if b.get("status") == "online"]
        except Exception:
            return
        if not bots:
            return

        # Avoid replying to our own bot messages
        bot_nicks_low = {str(b.get("nick", "")).lower() for b in bots}
        if any(f"<{n}>" in low or f" {n}>" in low or low.startswith(f"[{n}]") for n in bot_nicks_low if n):
            return

        ai_pool = bots[: max(1, cfg.max_ai_bots)]
        speaker = random.choice(ai_pool)
        speaker_nick = str(speaker.get("nick", ""))
        if not speaker_nick:
            return

        rt.last_reply_at = now
        rt.req_timestamps.append(now)

        history_text = "\n".join(list(rt.chat_history)[-10:])
        progress_card = _read_skyblock_player_state(speaker_nick) if slug == "skyblock" else ""
        user_prompt = (
            f"Твой ник: {speaker_nick}. Сервер: {slug}.\n"
            f"{progress_card}\n\n"
            f"Последние сообщения в чате:\n{history_text}\n\n"
            f"Реши, стоит ли ответить или выполнить команду. Отвечай честно по своему реальному прогрессу. "
            f"Если отвечать не нужно — вызови noop."
        )

        api_base = cfg.api_base.rstrip("/")
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.post(
                    f"{api_base}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": cfg.model,
                        "messages": [
                            {"role": "system", "content": cfg.system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "tools": LIGHT_TOOLS,
                        "tool_choice": "auto",
                        "max_tokens": 120,
                        "temperature": 0.85,
                    },
                )
            if resp.status_code >= 400:
                rt.last_error = f"DeepSeek HTTP {resp.status_code}"
                return
            data = resp.json()
            usage = data.get("usage") or {}
            self._record_usage(slug, cfg.model, usage)
            rt.last_error = None

            msg = (data.get("choices") or [{}])[0].get("message") or {}
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                return

            call = tool_calls[0]
            fn = (call.get("function") or {}).get("name", "")
            raw_args = (call.get("function") or {}).get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except ValueError:
                args = {}

            if fn == "send_chat" and cfg.allow_chat:
                reply_msg = str(args.get("message") or "").replace("\n", " ").strip()[:120]
                if reply_msg and not reply_msg.startswith("/"):
                    await asyncio.sleep(random.uniform(1.8, 4.2))
                    async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
                        await client.post(
                            f"{base}/api/bots/{speaker_nick}/chat",
                            json={"message": reply_msg},
                            headers=headers,
                        )
                    self._log_action(slug, f"[{speaker_nick}] чат: {reply_msg}")
            elif fn == "run_command" and cfg.allow_commands:
                cmd = str(args.get("command") or "").strip()
                if any(cmd.lower().startswith(p) for p in SAFE_COMMAND_PREFIXES):
                    await asyncio.sleep(random.uniform(1.0, 2.5))
                    async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
                        await client.post(
                            f"{base}/api/bots/{speaker_nick}/chat",
                            json={"message": cmd},
                            headers=headers,
                        )
                    self._log_action(slug, f"[{speaker_nick}] команда: {cmd}")
        except Exception as exc:
            rt.last_error = f"{exc.__class__.__name__}: {exc}"

    async def _proactive_tick_server(self, slug: str, cfg: BotAiConfig) -> None:
        if not cfg.enabled or not cfg.allow_chat:
            return
        api_key = self.get_api_key(slug)
        if not api_key:
            return
        rt = self._runtime(slug)
        now = time.monotonic()
        if now - rt.last_reply_at < max(cfg.min_cooldown_sec, 120):
            return
        if rt.tokens_used_today >= cfg.daily_token_limit:
            return
        while rt.req_timestamps and now - rt.req_timestamps[0] > 60.0:
            rt.req_timestamps.popleft()
        if len(rt.req_timestamps) >= cfg.max_rpm:
            return

        base = self._botpool_base()
        headers = self._botpool_headers()
        try:
            async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
                b_resp = await client.get(f"{base}/api/bots", params={"server_slug": slug}, headers=headers)
                if b_resp.status_code >= 400:
                    return
                bots = [b for b in (b_resp.json().get("bots") or []) if b.get("status") == "online"]
        except Exception:
            return
        if not bots:
            return

        speaker = random.choice(bots[: max(1, cfg.max_ai_bots)])
        speaker_nick = str(speaker.get("nick", ""))
        if not speaker_nick:
            return

        rt.last_reply_at = now
        rt.req_timestamps.append(now)

        topics = [
            "спроси что-нибудь короткое про фазы OneBlock или фарм на острове",
            "поделись короткой репликой про свой остров, магазин /shop или продажу ресурсов /sellall",
            "напиши короткую нейтральную фразу живого игрока в чате SkyBlock (вопрос или наблюдение)",
            "спроси, кто сколько уже накопил монет или на каком уровне острова",
        ]
        recent = "\n".join(list(rt.chat_history)[-6:]) or "(в чате тихо)"
        progress_card = _read_skyblock_player_state(speaker_nick) if slug == "skyblock" else ""
        user_prompt = (
            f"Твой ник: {speaker_nick}. Сервер: {slug}.\n"
            f"{progress_card}\n\n"
            f"Последние сообщения в чате:\n{recent}\n\n"
            f"В чате сейчас тишина — {random.choice(topics)}, строго опираясь на свой реальный прогресс выше. "
            f"Вызови send_chat с 1 короткой естественной фразой (до 85 символов, без кавычек)."
        )
        api_base = cfg.api_base.rstrip("/")
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.post(
                    f"{api_base}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": cfg.model,
                        "messages": [
                            {"role": "system", "content": cfg.system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "tools": LIGHT_TOOLS,
                        "tool_choice": {"type": "function", "function": {"name": "send_chat"}},
                        "max_tokens": 90,
                        "temperature": 0.95,
                    },
                )
            if resp.status_code >= 400:
                rt.last_error = f"DeepSeek HTTP {resp.status_code}"
                return
            data = resp.json()
            usage = data.get("usage") or {}
            self._record_usage(slug, cfg.model, usage)
            rt.last_error = None

            msg = (data.get("choices") or [{}])[0].get("message") or {}
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                return
            raw_args = (tool_calls[0].get("function") or {}).get("arguments") or "{}"
            args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            reply_msg = str(args.get("message") or "").replace("\n", " ").strip()[:120]
            if reply_msg and not reply_msg.startswith("/"):
                async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
                    await client.post(
                        f"{base}/api/bots/{speaker_nick}/chat",
                        json={"message": reply_msg},
                        headers=headers,
                    )
                self._log_action(slug, f"[{speaker_nick}] инициировал чат: {reply_msg}")
        except Exception as exc:
            rt.last_error = f"{exc.__class__.__name__}: {exc}"

    async def _proactive_loop(self) -> None:
        logger.info("BotAiAgent proactive chat loop started")
        await asyncio.sleep(20.0)
        while True:
            for slug, cfg in list(self.configs.items()):
                try:
                    await self._proactive_tick_server(slug, cfg)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("BotAiAgent proactive error (%s): %s", slug, exc)
            await asyncio.sleep(random.uniform(180.0, 390.0))

    async def _ws_loop(self) -> None:
        logger.info("BotAiAgent background listener started")
        while True:
            try:
                settings = get_settings()
                ws_base = settings.botpool_url.rstrip("/").replace("http://", "ws://").replace("https://", "wss://")
                qs = urlencode({"secret": settings.botpool_secret}) if settings.botpool_secret else ""
                url = f"{ws_base}/api/ws/chat" + (f"?{qs}" if qs else "")
                async with websockets.connect(url, proxy=None) as ws:
                    async for raw in ws:
                        if not isinstance(raw, str):
                            continue
                        try:
                            ev = json.loads(raw)
                        except ValueError:
                            continue
                        asyncio.create_task(self._handle_chat_event(ev))
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(5.0)


bot_ai_agent = BotAiAgent()
