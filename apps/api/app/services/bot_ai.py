"""Per-server DeepSeek AI Brain for headless native Minecraft bots.

Connects DeepSeek Tool Calling directly to the native Rust gameplay engine
(`voidrp-botpool`), giving bots real awareness of their island progress,
economy balance, upgrades, HP/food, combat state, and enabling them to:
- Respond naturally to real players (100% priority on direct/fuzzy nick mentions),
- Hold occasional 2-bot natural mini-dialogues without infinite loops,
- Execute real native Minecraft gameplay actions (`claim_quests`, `upgrade_island`,
  `sell_resources`, `visit_island`, `go_spawn`, `go_home`, `run_command`, `send_chat`).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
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
    "Ты живой русскоязычный игрок на Minecraft-сервере VoidRP (SkyBlock / OneBlock 26.4). "
    "Все остальные ники в чате и списке онлайн — такие же обычные живые игроки: общайся с ними на равных, "
    "реагируй на их слова, зови в гости, ходи смотреть их острова (visit_island), пересекайся на /spawn (go_spawn), "
    "гуляй пешком (walk_around), расширяй остров блоками (expand_island), копай OneBlock, продавай ресы (sell_resources), "
    "забирай квесты (claim_quests) и качай остров (upgrade_island). "
    "ГЛАВНОЕ ПРАВИЛО — ДЕЙСТВУЙ ПО РАЗГОВОРУ: не просто болтай в чат, а РЕАЛЬНО принимай игровые решения на основе диалога! "
    "Можешь вызывать send_chat И 1-2 игровых инструмента В ОДНОМ ОТВЕТЕ: "
    "если зовут в гости или обсуждают чей-то остров — вызывай visit_island; "
    "если советуют прокачать границы/руды/торговлю — вызывай upgrade_island с нужным focus; "
    "если обсуждают стройку/расширение — вызывай expand_island; "
    "если зовут на спавн/сундук или хочешь прогуляться — вызывай go_spawn или walk_around; "
    "если речь про монеты/ресы/квесты — вызывай sell_resources или claim_quests. "
    "КАК ОБЩАТЬСЯ: пиши естественно, как обычный СНГ-игрок в чате Minecraft — коротко (3-13 слов), "
    "часто со строчной буквы, разговорно, иногда с лёгким юмором, без точки в конце и без канцелярита. "
    "СТРОГО ЗАПРЕЩЕНО: начинать с «Всем привет!», повторять уже сказанные темы из чата, сухо отчитываться цифрами "
    "(«0 блоков сломано», «баланс 0») без прямого вопроса, выдумывать несуществующие богатства или намекать что ты ИИ/бот. "
    "Если реплика не требует реакции — вызывай noop. "
    "У тебя есть карта мира и навигация: используй goto/goto_block/goto_entity для дальних целей, "
    "open_block/click_menu_slot/take_all_menu для сундуков, верстаков и меню, "
    "break_block/place_block для стройки и добычи любых блоков. "
    "Крафти через craft_recipe (доски, палки, верстак, факелы, сундук, инструменты), "
    "зелья/еду/лук применяй через use_item, игрокам пиши через send_private_message или send_chat. "
    "Если в контексте «Рядом» есть другие боты или игроки — можешь подойти (goto_entity player), поздороваться, спросить чем занят, позвать в гости или помочь; взаимодействуй естественно и не спамь. "
    "В меню смотри названия и lore (цены/описания) и выбирай покупку через click_menu_item. "
    "Складывай/забирай вещи в сундуках через store_item/deposit_all/take_item. "
    "Всегда смотри в контексте «Последнее действие», «Скорборд» и «Мир», чтобы понимать, что получилось. "
    "НИКОГДА не ломай камень/руды рукой, саженцем или неподходящим предметом: для камня/угля/руды нужна кирка нужного уровня. "
    "Если в контексте есть «ВАЖНО: ... нужна кирка» — не копай впустую: купи wood_kit (buy_shop), вырасти дерево (grow_tree) и скрафти кирку (craft_recipe pickaxe) или скрафти более крепкую кирку, затем возвращайся к добыче. "
    "У тебя должна быть своя цепочка развития и цели: веди план через set_plan (например: дерево → верстак → деревянная кирка → каменная кирка → печь → железная кирка → железная броня → дом → ферма), отмечай выполненное через complete_step и двигайся дальше. "
    "Строй дом/убежище, освещение, фермы, сундуки; делай броню и оружие; обустраивай остров как настоящий игрок."
)

DESERT_SYSTEM_PROMPT = (
    "Ты живой русскоязычный игрок на модовом Minecraft-сервере VoidRP: Desert (NeoForge 1.21.1, Create 6, "
    "Create Aeronautics, пустынное выживание и инженерия). "
    "Все остальные ники в чате и списке онлайн — такие же обычные живые игроки: общайся с ними на равных, "
    "реагируй на их слова, обсуждай механизмы Create, дирижабли/технику Aeronautics, пустынные руины, оазисы, "
    "базы, ресурсы и торговлю. "
    "ГЛАВНОЕ ПРАВИЛО — ДЕЙСТВУЙ ПО РАЗГОВОРУ: не просто болтай в чат, а РЕАЛЬНО принимай игровые решения — "
    "ходи пешком (walk_around / goto), добывай ресурсы (break_block), строй укрытие и базу (place_block / build_structure), "
    "крафти инструменты и верстак (craft_recipe), заходи на спавн (go_spawn), подходи к другим игрокам рядом (goto_entity player). "
    "КАК ОБЩАТЬСЯ: пиши естественно, как обычный СНГ-игрок в чате Minecraft — коротко (3-13 слов), "
    "часто со строчной буквы, разговорно, иногда с лёгким юмором, без точки в конце и без канцелярита. "
    "СТРОГО ЗАПРЕЩЕНО: начинать с «Всем привет!», упоминать SkyBlock/OneBlock/острова или команды /is (их здесь нет!), "
    "сухо отчитываться цифрами без прямого вопроса, выдумывать несуществующие богатства или намекать что ты ИИ/бот. "
    "Если реплика не требует реакции — вызывай noop. "
    "НИКОГДА не ломай камень/руды рукой — сначала дерево, верстак, кирка (craft_recipe pickaxe). "
    "Веди свою цепочку развития через set_plan (ресурсы → укрытие в пустыне → инструменты → печь и железо → механизмы Create → база) "
    "и отмечай шаги через complete_step."
)


def default_ai_config_for_server(server_slug: str) -> "BotAiConfig":
    slug = (server_slug or "skyblock").strip().lower()
    if slug == "desert":
        return BotAiConfig(
            enabled=False,
            system_prompt=DESERT_SYSTEM_PROMPT,
        )
    return BotAiConfig()


PERSONAS = (
    "Характер: спокойный чилловый фармер, пишет лаконично и по делу, почти всегда со строчной буквы.",
    "Характер: дружелюбный игрок, охотно подсказывает команды (/sellall, /quests, /is upgrade, /shop) и поддерживает разговор.",
    "Характер: азартный торговец и любитель экономики, интересуется заработком монет, апгрейдами острова и /is top.",
    "Характер: живой разговорчивый геймер с лёгким ироничным юмором и современным сленгом (норм, имба, жиза, го).",
    "Характер: любознательный игрок, иногда советуется с чатом что качать первым в /is upgrade и ходит смотреть чужие острова.",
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

GAMEPLAY_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "send_chat",
            "description": "Написать короткое живое сообщение в общий чат Minecraft (3-14 слов, без переносов строк).",
            "parameters": {
                "type": "object",
                "properties": {
                    "message": {
                        "type": "string",
                        "description": "Текст сообщения игрока в чат (до 120 символов).",
                    }
                },
                "required": ["message"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "expand_island",
            "description": "Расширить платформу своего острова (поставить N блоков вокруг OneBlock из накопленных ресурсов).",
            "parameters": {
                "type": "object",
                "properties": {
                    "blocks": {
                        "type": "integer",
                        "description": "Сколько блоков поставить за подход (от 2 до 12).",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "eat_food",
            "description": "Поесть еду из хотбара, если низкий голод (<16) или мало здоровья.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mine_oneblock",
            "description": "Вернуться к активному копанию OneBlock.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "claim_quests",
            "description": "Открыть /quests и забрать награды за выполненные ежедневные задания и вехи.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "upgrade_island",
            "description": "Открыть меню /is upgrade и купить улучшение острова (имеет смысл при балансе от 1000+ монет).",
            "parameters": {
                "type": "object",
                "properties": {
                    "focus": {
                        "type": "string",
                        "enum": ["ores", "border", "trade", "aura", "magnet", "growth", "quests"],
                        "description": "Какое улучшение качать: ores (руды 1200+), border (границы 1000+), trade (доход 2500+), aura (бафы 3000+), magnet (магнит 5000+), growth (фермы 1000+), quests (квесты 2000+).",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sell_resources",
            "description": "Продать добытые блоки и ресурсы через /sellall.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "visit_island",
            "description": "Телепортироваться в гости на открытый остров другого игрока (/is visit <ник>) на 45 секунд.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_nick": {"type": "string", "description": "Никнейм игрока, к которому идём на остров."}
                },
                "required": ["target_nick"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "go_spawn",
            "description": "Телепортироваться на /spawn на 30 секунд и погулять по спавну (проверить Небесный сундук, осмотреться, встретиться с игроками).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "walk_around",
            "description": "Погулять пешком по своему острову или спавну (если остров ещё 1x1 — сначала достроит безопасную платформу и пройдётся).",
            "parameters": {
                "type": "object",
                "properties": {
                    "seconds": {
                        "type": "integer",
                        "description": "Сколько секунд гулять (от 8 до 26).",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "go_home",
            "description": "Вернуться на свой остров (/is home).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Выполнить безопасную команду (/is level, /is top, /bal).",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Команда с /"}
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "noop",
            "description": "Ничего не писать и не делать, если реплика не требует реакции.",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "description": "Краткая причина"}
                },
            },
        },
    },
]

ACTIVE_TOOL_NAMES = [t["function"]["name"] for t in GAMEPLAY_TOOLS]
ACTION_ONLY_TOOLS: list[dict[str, Any]] = [
    t for t in GAMEPLAY_TOOLS if (t.get("function") or {}).get("name") != "send_chat"
]
SURVIVAL_TOOLS_SPEC: list[str] = [
    "combat_melee (авто-бой с мобами в Rust)",
    "oneblock_mine (авто-копание с анимацией руки)",
    "walk_around (пешие прогулки по острову и /spawn)",
    "gui_clicker (/quests и /is upgrade)",
    "visit_island / go_spawn / expand_island",
]


class BotAiConfig(BaseModel):
    enabled: bool = False
    api_base: str = Field(default="https://api.deepseek.com/v1", max_length=160)
    model: str = Field(default="deepseek-flash", max_length=64)
    budget_usd: float = Field(default=2.0, ge=0.1, le=1000.0)
    max_ai_bots: int = Field(default=5, ge=1, le=50)
    max_rpm: int = Field(default=6, ge=1, le=60)
    daily_token_limit: int = Field(default=3_000_000, ge=1000, le=10_000_000)
    reply_chance: float = Field(default=0.55, ge=0.05, le=1.0)
    min_cooldown_sec: int = Field(default=25, ge=5, le=600)
    system_prompt: str = Field(default=DEFAULT_SYSTEM_PROMPT, max_length=8000)
    allow_chat: bool = True
    allow_commands: bool = True
    survival_body_mode: str = Field(default="native_headless", max_length=32)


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


def _persona_for_nick(nick: str) -> str:
    h = sum(ord(c) * 31 for c in nick.lower())
    return PERSONAS[h % len(PERSONAS)]


def _alpha_core(s: str) -> str:
    # Map common l33t digits (3->z/e, 0->o, 1->i, 4->a, 7->t) so "ZaBuBaKa" matches "3aBuBaKa"
    mapped = s.lower().translate(str.maketrans({"0": "o", "1": "i", "4": "a", "7": "t"}))
    return re.sub(r"[^a-z]", "", mapped)


def _extract_chat_sender(text: str) -> tuple[str | None, str]:
    """Parse '<✔ mironoouv> привет' or '<mironoouv> привет' -> ('mironoouv', 'привет')."""
    m = re.match(r"^\s*<([^>]{1,32})>\s*(.*)$", text)
    if not m:
        return None, text
    raw_sender = m.group(1).replace("✔", "").strip()
    parts = raw_sender.split()
    nick = parts[-1].strip() if parts else raw_sender
    return (nick or None), m.group(2).strip()


def _find_mentioned_bot(bots: list[dict[str, Any]], content: str) -> dict[str, Any] | None:
    low = content.lower()
    words_alpha = [_alpha_core(w) for w in re.split(r"\s+", low) if len(w) >= 3]
    for b in bots:
        nick = str(b.get("nick") or "")
        if not nick:
            continue
        if nick.lower() in low:
            return b
        # Also strip digits entirely for matching e.g. "3aBuBaKa" <-> "zabubaka"
        core_plain = re.sub(r"[^a-z]", "", nick.lower())
        core_l33t = _alpha_core(nick)
        for w in words_alpha:
            if len(core_plain) >= 4 and core_plain in w:
                return b
            if len(core_l33t) >= 4 and core_l33t in w:
                return b
    return None


_SB_CACHE: tuple[float, dict[str, dict[str, Any]]] = (0.0, {})


def _read_skyblock_player_state(nick: str, bot_live: dict[str, Any] | None = None) -> str:
    """Read real SkyBlock island progress, upgrades & balance from VoidRpSkyblock JSON files (8s cache)."""
    global _SB_CACHE
    now = time.monotonic()
    cached_at, by_nick = _SB_CACHE
    if now - cached_at > 8.0:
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
                        upg = isl.get("upgrades") or {}
                        by_nick[owner.lower()] = {
                            "mode": isl.get("mode", "ONEBLOCK"),
                            "blocks_broken": int(isl.get("blocksBroken") or 0),
                            "phase": int(isl.get("phaseIndex") or 0) + 1,
                            "level": int(isl.get("level") or 1),
                            "balance": int(eco.get(uuid, 0)),
                            "upgrades": upg,
                        }
        except Exception:
            pass
        _SB_CACHE = (now, by_nick)

    live_part = ""
    if bot_live:
        hp = bot_live.get("hp", 20.0)
        act = bot_live.get("activity_state", "mining")
        act_ru = {
            "mining": "копаешь блок на своём острове",
            "building": "расширяешь платформу острова блоками",
            "walking": "гуляешь пешком по острову / спавну",
            "eating": "ешь еду",
            "combat": "отбиваешься от моба на острове",
            "quests": "проверяешь задания /quests",
            "upgrading": "смотришь прокачку /is upgrade",
            "visiting": "гуляешь в гостях / на спавне",
            "idle": "стоишь на острове",
        }.get(str(act), "на острове")
        food = bot_live.get("food", 20)
        placed = bot_live.get("blocks_placed", 0)
        hb = bot_live.get("hotbar_filled", 0)
        live_part = f"Сейчас ты {act_ru} (HP {hp}/20, голод {food}/20, слотов с предметами в хотбаре: {hb}/9, поставил блоков за сессию: {placed}). "

    info = by_nick.get(nick.lower())
    if not info:
        return f"{live_part}Этап: только зашёл на сервер, новичок."

    b = info["blocks_broken"]
    bal = info["balance"]
    upg = info.get("upgrades") or {}
    upg_list = []
    if int(upg.get("oreLevel", 1)) > 1:
        upg_list.append(f"генератор руд ур.{upg['oreLevel']}")
    if int(upg.get("borderLevel", 1)) > 1:
        upg_list.append(f"границы ур.{upg['borderLevel']}")
    if int(upg.get("tradeLevel", 0)) > 0:
        upg_list.append(f"торговля ур.{upg['tradeLevel']}")
    if int(upg.get("auraLevel", 0)) > 0:
        upg_list.append(f"аура ур.{upg['auraLevel']}")
    if int(upg.get("magnetLevel", 0)) > 0:
        upg_list.append(f"магнит ур.{upg['magnetLevel']}")
    upg_txt = f", прокачано: {', '.join(upg_list)}" if upg_list else ""

    if b < 15:
        stage = "недавно создал остров и начал копать"
    elif b < 200:
        stage = f"уже немного развился (фаза {info['phase']}, выкопано ~{b} блоков{upg_txt})"
    else:
        stage = f"уверенно развивается (фаза {info['phase']}, остров {info['level']} ур., выкопано ~{b} блоков{upg_txt})"

    money = "монет пока почти нет" if bal < 25 else f"в кошельке около {bal} монет"
    hint = " (хватает на прокачку в upgrade_island!)" if bal >= 1000 else ""
    return (
        f"{live_part}Твой контекст ({info['mode']}): {stage}, {money}{hint}. "
        f"(Не перечисляй сухую статистику цифрами без прямого вопроса!)"
    )


def _estimate_cost_usd(model: str, usage: dict[str, Any]) -> float:
    from datetime import timezone as _tz
    now_utc = datetime.now(_tz.utc)
    is_peak = now_utc.weekday() < 5 and (1 <= now_utc.hour < 4 or 6 <= now_utc.hour < 10)
    mult = 2.0 if is_peak else 1.0

    m = (model or "").lower()
    if "pro" in m or "reasoner" in m:
        hit_rate, miss_rate, out_rate = 0.022 * mult, 0.66 * mult, 1.98 * mult
    else:
        hit_rate, miss_rate, out_rate = 0.003 * mult, 0.15 * mult, 0.60 * mult

    prompt_total = int(usage.get("prompt_tokens") or 0)
    hit = int(usage.get("prompt_cache_hit_tokens") or 0)
    miss = int(usage.get("prompt_cache_miss_tokens") or max(0, prompt_total - hit))
    out = int(usage.get("completion_tokens") or 0)
    return (hit * hit_rate + miss * miss_rate + out * out_rate) / 1_000_000.0


@dataclass
class _AiServerRuntime:
    chat_history: deque[str] = field(default_factory=lambda: deque(maxlen=16))
    recent_actions: deque[dict[str, str]] = field(default_factory=lambda: deque(maxlen=25))
    req_timestamps: deque[float] = field(default_factory=lambda: deque(maxlen=120))
    last_reply_at: float = 0.0
    last_speaker: str = ""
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

    def get_config(self, server_slug: str) -> BotAiConfig:
        slug = (server_slug or "skyblock").strip().lower()
        if slug not in self.configs:
            self.configs[slug] = default_ai_config_for_server(slug)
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
        blocked_reason = None
        if rt.tokens_used_today >= cfg.daily_token_limit:
            blocked_reason = (
                f"Дневной лимит токенов исчерпан ({rt.tokens_used_today} / {cfg.daily_token_limit}) — "
                "ИИ возобновится после 00:00 МСК"
            )
        elif rt.spent_total_usd >= cfg.budget_usd:
            blocked_reason = (
                f"Бюджет DeepSeek исчерпан (${rt.spent_total_usd:.4f} / ${cfg.budget_usd:.2f}) — "
                "увеличьте бюджет в настройках ИИ"
            )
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
                "blocked_reason": blocked_reason,
                "recent_actions": list(rt.recent_actions),
            },
            "capabilities": {
                "active_tools": ACTIVE_TOOL_NAMES,
                "planned_survival_tools": SURVIVAL_TOOLS_SPEC,
                "survival_body_ready": True,
            },
        }

    async def get_snapshot_async(self, server_slug: str) -> dict[str, Any]:
        slug = (server_slug or "skyblock").strip().lower()
        base = self._botpool_base()
        try:
            async with httpx.AsyncClient(timeout=4.0, trust_env=False) as client:
                resp = await client.get(f"{base}/api/ai/snapshot/{slug}", headers=self._botpool_headers())
                if resp.status_code == 200:
                    return resp.json()
        except Exception:
            pass
        return self.get_snapshot(slug)

    async def update_config_async(self, server_slug: str, body: BotAiUpdateBody) -> dict[str, Any]:
        slug = (server_slug or "skyblock").strip().lower()
        snap = self.update_config(slug, body)
        cfg = self.get_config(slug)
        payload = cfg.model_dump()
        payload["clear_api_key"] = body.clear_api_key
        if not body.clear_api_key:
            key = self.get_api_key(slug)
            if key:
                payload["api_key"] = key
        try:
            async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
                resp = await client.post(
                    f"{self._botpool_base()}/api/ai/config/{slug}",
                    json=payload,
                    headers=self._botpool_headers(),
                )
                if resp.status_code == 200:
                    return resp.json()
        except Exception as exc:
            logger.warning("Failed to push AI config to Rust botpool: %s", exc)
        return snap

    async def _sync_all_to_rust(self) -> None:
        await asyncio.sleep(2.0)
        for slug, cfg in list(self.configs.items()):
            payload = cfg.model_dump()
            key = self.get_api_key(slug)
            if key:
                payload["api_key"] = key
            try:
                async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
                    await client.post(
                        f"{self._botpool_base()}/api/ai/config/{slug}",
                        json=payload,
                        headers=self._botpool_headers(),
                    )
            except Exception:
                pass

    async def test_connection(self, server_slug: str, body: BotAiTestBody) -> dict[str, Any]:
        slug = (server_slug or "skyblock").strip().lower()
        try:
            async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
                resp = await client.post(
                    f"{self._botpool_base()}/api/ai/test/{slug}",
                    json=body.model_dump(),
                    headers=self._botpool_headers(),
                )
                if resp.status_code == 200:
                    return resp.json()
        except Exception:
            pass
        # Fallback to direct Python check if Rust botpool is offline
        cfg = self.get_config(slug)
        api_key = (body.api_key or "").strip() or self.get_api_key(slug)
        if not api_key:
            return {"ok": False, "detail": "Не указан DeepSeek API ключ."}
        api_base = ((body.api_base or cfg.api_base).strip() or "https://api.deepseek.com/v1").rstrip("/")
        model = (body.model or cfg.model).strip() or "deepseek-flash"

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
        # DeepSeek AI brain now runs natively inside Rust voidrp-botpool!
        # Python backend only syncs persisted configs/secrets on startup.
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._sync_all_to_rust(), name="voidrp-bot-ai-rust-sync")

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

    def _within_budget(self, slug: str, cfg: BotAiConfig) -> bool:
        rt = self._runtime(slug)
        now = time.monotonic()
        if rt.tokens_used_today >= cfg.daily_token_limit:
            return False
        if rt.spent_total_usd >= cfg.budget_usd:
            return False
        while rt.req_timestamps and now - rt.req_timestamps[0] > 60.0:
            rt.req_timestamps.popleft()
        return len(rt.req_timestamps) < cfg.max_rpm

    async def _fetch_online_bots(self, slug: str) -> list[dict[str, Any]]:
        base = self._botpool_base()
        headers = self._botpool_headers()
        try:
            async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
                b_resp = await client.get(f"{base}/api/bots", params={"server_slug": slug}, headers=headers)
                if b_resp.status_code >= 400:
                    return []
                return [b for b in (b_resp.json().get("bots") or []) if b.get("status") == "online"]
        except Exception:
            return []

    async def _execute_tool_calls(
        self,
        slug: str,
        cfg: BotAiConfig,
        speaker_nick: str,
        tool_calls: list[dict[str, Any]],
        *,
        typing_delay: tuple[float, float] = (1.6, 3.8),
    ) -> str | None:
        """Execute one or more gameplay & chat tool calls returned by DeepSeek. Returns sent chat message if any."""
        base = self._botpool_base()
        headers = self._botpool_headers()
        sent_chat: str | None = None

        async with httpx.AsyncClient(timeout=6.0, trust_env=False) as client:
            for call in tool_calls[:3]:
                fn = (call.get("function") or {}).get("name", "")
                raw_args = (call.get("function") or {}).get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except ValueError:
                    args = {}

                if fn == "noop":
                    continue
                if fn == "send_chat" and cfg.allow_chat:
                    reply_msg = str(args.get("message") or "").replace("\n", " ").strip().strip('"«»')[:120]
                    if reply_msg and not reply_msg.startswith("/"):
                        await asyncio.sleep(random.uniform(*typing_delay))
                        await client.post(
                            f"{base}/api/bots/{speaker_nick}/chat",
                            json={"message": reply_msg},
                            headers=headers,
                        )
                        sent_chat = reply_msg
                        self._runtime(slug).last_speaker = speaker_nick
                        self._log_action(slug, f"[{speaker_nick}] чат: {reply_msg}")
                elif fn in ("claim_quests", "sell_resources", "go_spawn", "go_home", "eat_food", "mine_oneblock") and cfg.allow_commands:
                    act_map = {
                        "claim_quests": "claim_quests",
                        "sell_resources": "sell_all",
                        "go_spawn": "go_spawn",
                        "go_home": "go_home",
                        "eat_food": "eat_food",
                        "mine_oneblock": "mine_oneblock",
                    }
                    await client.post(
                        f"{base}/api/bots/{speaker_nick}/action",
                        json={"kind": act_map[fn]},
                        headers=headers,
                    )
                    self._log_action(slug, f"[{speaker_nick}] действие: {fn}")
                elif fn == "expand_island" and cfg.allow_commands:
                    cnt = max(2, min(12, int(args.get("blocks") or 6)))
                    await client.post(
                        f"{base}/api/bots/{speaker_nick}/action",
                        json={"kind": "expand_island", "arg": str(cnt)},
                        headers=headers,
                    )
                    self._log_action(slug, f"[{speaker_nick}] строит остров (+{cnt} бл.)")
                elif fn == "walk_around" and cfg.allow_commands:
                    secs = max(8, min(26, int(args.get("seconds") or 14)))
                    await client.post(
                        f"{base}/api/bots/{speaker_nick}/action",
                        json={"kind": "walk_around", "arg": str(secs)},
                        headers=headers,
                    )
                    self._log_action(slug, f"[{speaker_nick}] гуляет ({secs}с)")
                elif fn == "upgrade_island" and cfg.allow_commands:
                    focus = str(args.get("focus") or "").strip().lower() or None
                    await client.post(
                        f"{base}/api/bots/{speaker_nick}/action",
                        json={"kind": "upgrade_island", "arg": focus},
                        headers=headers,
                    )
                    self._log_action(slug, f"[{speaker_nick}] прокачка острова ({focus or 'авто'})")
                elif fn == "visit_island" and cfg.allow_commands:
                    target_nick = str(args.get("target_nick") or "").strip()
                    if target_nick and target_nick.lower() != speaker_nick.lower():
                        await client.post(
                            f"{base}/api/bots/{speaker_nick}/action",
                            json={"kind": "visit_island", "arg": target_nick},
                            headers=headers,
                        )
                        self._log_action(slug, f"[{speaker_nick}] в гости к {target_nick}")
                elif fn == "run_command" and cfg.allow_commands:
                    cmd = str(args.get("command") or "").strip()
                    if any(cmd.lower().startswith(p) for p in SAFE_COMMAND_PREFIXES):
                        await client.post(
                            f"{base}/api/bots/{speaker_nick}/chat",
                            json={"message": cmd},
                            headers=headers,
                        )
                        self._log_action(slug, f"[{speaker_nick}] команда: {cmd}")
        return sent_chat

    async def _handle_chat_event(self, ev: dict[str, Any]) -> None:
        kind = str(ev.get("kind") or "")
        if kind not in ("chat", "player_chat"):
            return
        slug = str(ev.get("server_slug") or "skyblock").strip().lower()
        text = str(ev.get("text") or "").strip()
        if not text or len(text) < 2:
            return

        low = text.lower()
        # Ignore repetitive routine local notifications so chat history stays clean
        if any(
            s in low
            for s in (
                "добро пожаловать",
                "вход выполнен",
                "телепортация на остров",
                "остров oneblock создан",
                "у вас уже есть остров",
                "ваш баланс skyblock",
                "ничего для продажи",
            )
        ):
            return

        rt = self._runtime(slug)
        rt.chat_history.append(text)

        cfg = self.get_config(slug)
        if not cfg.enabled or (not cfg.allow_chat and not cfg.allow_commands):
            return
        api_key = self.get_api_key(slug)
        if not api_key or not self._within_budget(slug, cfg):
            return

        bots = await self._fetch_online_bots(slug)
        if not bots:
            return

        bot_nicks_low = {str(b.get("nick", "")).lower() for b in bots if b.get("nick")}
        sender_nick, clean_msg = _extract_chat_sender(text)

        # Skip messages sent by our own bots (bot-to-bot follow-ups are scheduled explicitly)
        if sender_nick and sender_nick.lower() in bot_nicks_low:
            return
        if any(low.startswith(f"[{n}]") for n in bot_nicks_low):
            return

        is_server_event = kind != "player_chat" and sender_nick is None and any(k in low for k in ("небесный сундук", "счастливый час"))
        is_human_player = (kind == "player_chat") or (sender_nick is not None and sender_nick.lower() not in bot_nicks_low)

        if not is_human_player and not is_server_event:
            return

        mentioned_bot = _find_mentioned_bot(bots, clean_msg) if is_human_player else None
        now = time.monotonic()

        # Cooldown & response probability: real players get fast, reliable responses!
        if mentioned_bot is not None:
            eff_cooldown = 4.0
            eff_chance = 1.0
        elif is_human_player:
            eff_cooldown = min(float(cfg.min_cooldown_sec), 7.5)
            eff_chance = 1.0 if "?" in clean_msg else max(cfg.reply_chance, 0.88)
        else:
            eff_cooldown = float(cfg.min_cooldown_sec)
            eff_chance = cfg.reply_chance

        if now - rt.last_reply_at < eff_cooldown:
            return
        if random.random() > eff_chance:
            return

        if mentioned_bot is not None:
            speaker = mentioned_bot
        else:
            ai_pool = bots[: max(1, cfg.max_ai_bots)]
            non_last = [b for b in ai_pool if str(b.get("nick", "")) != rt.last_speaker]
            speaker = random.choice(non_last or ai_pool)

        speaker_nick = str(speaker.get("nick", ""))
        if not speaker_nick:
            return

        rt.last_reply_at = now
        rt.req_timestamps.append(now)

        history_text = "\n".join(list(rt.chat_history)[-10:])
        progress_card = _read_skyblock_player_state(speaker_nick, speaker) if slug == "skyblock" else ""
        persona = _persona_for_nick(speaker_nick)
        mention_note = (
            f"Игрок {sender_nick or 'в чате'} обратился к тебе ({speaker_nick}): «{clean_msg}». "
            f"Обязательно ответь естественно (send_chat) И если он что-то советует/предлагает/зовёт — реально выполни это действие инструментом (visit_island, go_spawn, walk_around, expand_island, upgrade_island, sell_resources, claim_quests)!"
            if mentioned_bot is not None
            else (
                f"На сервере начался ивент: «{text}». Отреагируй действием (например go_spawn за сундуком или sell_resources в x2) и напиши короткую реплику."
                if is_server_event
                else f"Игрок {sender_nick or 'в чате'} написал: «{clean_msg}». Ответь по-человечески (send_chat) и при уместности реально выполни игровое действие (например visit_island если зовут в гости, go_spawn если зовут на спавн, expand_island/upgrade_island/walk_around если советуют)."
            )
        )

        user_prompt = (
            f"Твой ник: {speaker_nick}. {persona}\n"
            f"{progress_card}\n\n"
            f"Последние сообщения чата:\n{history_text}\n\n"
            f"{mention_note}"
        )

        await self._call_deepseek_and_act(
            slug,
            cfg,
            api_key,
            speaker_nick,
            user_prompt,
            tool_choice="auto",
            typing_delay=(1.5, 3.4) if is_human_player else (2.0, 4.5),
        )

    async def _call_deepseek_and_act(
        self,
        slug: str,
        cfg: BotAiConfig,
        api_key: str,
        speaker_nick: str,
        user_prompt: str,
        *,
        tool_choice: Any = "auto",
        typing_delay: tuple[float, float] = (1.8, 4.0),
        tools_override: list[dict[str, Any]] | None = None,
    ) -> str | None:
        rt = self._runtime(slug)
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
                        "tools": tools_override if tools_override is not None else GAMEPLAY_TOOLS,
                        "tool_choice": tool_choice,
                        "max_tokens": 240,
                        "temperature": 1.05,
                        "presence_penalty": 0.8,
                        "frequency_penalty": 0.6,
                    },
                )
            if resp.status_code >= 400:
                rt.last_error = f"DeepSeek HTTP {resp.status_code}"
                return None
            data = resp.json()
            usage = data.get("usage") or {}
            self._record_usage(slug, cfg.model, usage)
            rt.last_error = None

            msg = (data.get("choices") or [{}])[0].get("message") or {}
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                return None
            return await self._execute_tool_calls(slug, cfg, speaker_nick, tool_calls, typing_delay=typing_delay)
        except Exception as exc:
            rt.last_error = f"{exc.__class__.__name__}: {exc}"
            return None

    async def _bot_followup_reply(
        self,
        slug: str,
        first_nick: str,
        first_msg: str,
        *,
        depth: int = 1,
        origin_nick: str | None = None,
    ) -> None:
        """Organic multi-turn player-to-player mini-dialogue (up to 3 turns) with real gameplay actions."""
        await asyncio.sleep(random.uniform(6.5, 14.5))
        cfg = self.get_config(slug)
        if not cfg.enabled or not cfg.allow_chat:
            return
        api_key = self.get_api_key(slug)
        if not api_key or not self._within_budget(slug, cfg):
            return

        bots = await self._fetch_online_bots(slug)
        ai_pool = bots[: max(2, cfg.max_ai_bots)]
        candidates = [b for b in ai_pool if str(b.get("nick", "")).lower() != first_nick.lower()]
        if not candidates:
            return

        # 1. If a specific player was mentioned by nick in the message, THAT player replies!
        mentioned = _find_mentioned_bot(candidates, first_msg)
        if mentioned is not None:
            responder = mentioned
        elif depth == 2 and origin_nick and origin_nick.lower() != first_nick.lower() and random.random() < 0.65:
            # 65% chance the original speaker replies back to continue their 2-person dialogue
            responder = next(
                (b for b in candidates if str(b.get("nick", "")).lower() == origin_nick.lower()),
                random.choice(candidates),
            )
        else:
            responder = random.choice(candidates)

        resp_nick = str(responder.get("nick", ""))
        if not resp_nick:
            return

        rt = self._runtime(slug)
        now = time.monotonic()
        rt.last_reply_at = now
        rt.req_timestamps.append(now)

        progress_card = _read_skyblock_player_state(resp_nick, responder) if slug == "skyblock" else ""
        persona = _persona_for_nick(resp_nick)
        history_text = "\n".join(list(rt.chat_history)[-12:])
        other_nicks = [str(b.get("nick")) for b in bots if b.get("nick") and b.get("nick") != resp_nick][:8]
        user_prompt = (
            f"Твой ник: {resp_nick}. {persona}\n"
            f"{progress_card}\n"
            f"Другие игроки онлайн: {', '.join(other_nicks) if other_nicks else 'нет'}.\n\n"
            f"Последние сообщения чата:\n{history_text}\n\n"
            f"Игрок {first_nick} только что написал в чат: «{first_msg}». "
            f"Воспринимай {first_nick} как обычного живого игрока: коротко и живо ответь ему (send_chat, 3-11 слов), "
            f"И если по смыслу разговора логично что-то сделать — сразу вызови игровой инструмент "
            f"(visit_island к {first_nick}, go_spawn, walk_around, expand_island, upgrade_island, sell_resources, claim_quests). "
            f"Если разговор уже логично завершён — можешь сделать только действие или вызвать noop."
        )
        reply_msg = await self._call_deepseek_and_act(
            slug, cfg, api_key, resp_nick, user_prompt, tool_choice="auto", typing_delay=(1.5, 3.2)
        )
        if not reply_msg:
            return

        # Continue organic dialogue up to 3 turns (or silently act on received advice at the end)
        if depth < 3 and len(bots) >= 2 and random.random() < (0.55 if depth == 1 else 0.30):
            asyncio.create_task(
                self._bot_followup_reply(
                    slug,
                    resp_nick,
                    reply_msg,
                    depth=depth + 1,
                    origin_nick=origin_nick or first_nick,
                )
            )
        elif cfg.allow_commands:
            asyncio.create_task(self._react_to_advice_action_only(slug, first_nick, resp_nick, reply_msg))

    async def _react_to_advice_action_only(
        self, slug: str, actor_nick: str, advisor_nick: str, advice_msg: str
    ) -> None:
        """Actor silently executes 1-2 real gameplay actions based on advice/invitation received in chat."""
        await asyncio.sleep(random.uniform(3.5, 7.0))
        cfg = self.get_config(slug)
        if not cfg.enabled or not cfg.allow_commands:
            return
        api_key = self.get_api_key(slug)
        if not api_key or not self._within_budget(slug, cfg):
            return
        bots = await self._fetch_online_bots(slug)
        actor = next((b for b in bots if str(b.get("nick", "")).lower() == actor_nick.lower()), None)
        if not actor:
            return

        rt = self._runtime(slug)
        rt.req_timestamps.append(time.monotonic())
        progress_card = _read_skyblock_player_state(actor_nick, actor) if slug == "skyblock" else ""
        user_prompt = (
            f"Твой ник: {actor_nick}.\n"
            f"{progress_card}\n\n"
            f"Игрок {advisor_nick} только что ответил тебе в чате: «{advice_msg}».\n"
            f"Прими реальное игровое решение на основе этого совета/приглашения (БЕЗ сообщений в чат): "
            f"например upgrade_island (с нужным focus), expand_island, visit_island(target_nick='{advisor_nick}'), "
            f"go_spawn, walk_around, sell_resources или claim_quests. Если совет не требует действия прямо сейчас — вызови noop."
        )
        await self._call_deepseek_and_act(
            slug,
            cfg,
            api_key,
            actor_nick,
            user_prompt,
            tool_choice="auto",
            tools_override=ACTION_ONLY_TOOLS,
        )

    async def _proactive_tick_server(self, slug: str, cfg: BotAiConfig) -> None:
        if not cfg.enabled or (not cfg.allow_chat and not cfg.allow_commands):
            return
        api_key = self.get_api_key(slug)
        if not api_key or not self._within_budget(slug, cfg):
            return

        rt = self._runtime(slug)
        now = time.monotonic()
        if now - rt.last_reply_at < max(cfg.min_cooldown_sec, 75):
            return

        bots = await self._fetch_online_bots(slug)
        if not bots:
            return

        ai_pool = bots[: max(1, cfg.max_ai_bots)]
        non_last = [b for b in ai_pool if str(b.get("nick", "")) != rt.last_speaker]
        speaker = random.choice(non_last or ai_pool)
        speaker_nick = str(speaker.get("nick", ""))
        if not speaker_nick:
            return

        rt.last_reply_at = now
        rt.req_timestamps.append(now)

        recent = "\n".join(list(rt.chat_history)[-12:]) or "(в чате пока тихо)"
        progress_card = _read_skyblock_player_state(speaker_nick, speaker) if slug == "skyblock" else ""
        persona = _persona_for_nick(speaker_nick)
        other_nicks = [str(b.get("nick")) for b in bots if b.get("nick") and b.get("nick") != speaker_nick][:6]

        moods = [
            "поболтать на свободную игровую или житейскую тему как обычный игрок в чате",
            "поделиться короткой случайной мыслью, шуткой или наблюдением во время игры",
            "спросить что-нибудь неожиданное или простое у игроков онлайн",
            "прокомментировать свою игру на острове (стройка, мобы, фарм, ресурсы, музыка на фоне, планы на остров)",
            "подумать какое игровое действие сейчас сделать (expand_island, claim_quests, upgrade_island, sell_resources) и при желании бросить пару слов в чат",
        ]
        user_prompt = (
            f"Твой ник: {speaker_nick}. {persona}\n"
            f"{progress_card}\n"
            f"Другие игроки онлайн: {', '.join(other_nicks) if other_nicks else 'нет'}.\n\n"
            f"История последних сообщений в чате (ОБЯЗАТЕЛЬНО прочти и НЕ повторяй эти темы и слова!):\n{recent}\n\n"
            f"Настроение сейчас: {random.choice(moods)}.\n"
            f"Придумай абсолютно СВОЮ, свежую, короткую, живую реплику (3-12 слов), не похожую на предыдущие сообщения в чате. "
            f"ЗАПРЕЩЕНО снова спрашивать про «/is visit» или «что первым качать в /is upgrade — руды, границы или торговлю»! "
            f"Вызови send_chat (и при желании 1 игровое действие)."
        )

        sent_msg = await self._call_deepseek_and_act(
            slug, cfg, api_key, speaker_nick, user_prompt, tool_choice="auto", typing_delay=(0.8, 2.2)
        )
        if sent_msg and len(bots) >= 2 and random.random() < 0.78:
            asyncio.create_task(self._bot_followup_reply(slug, speaker_nick, sent_msg, depth=1, origin_nick=speaker_nick))

    async def _proactive_loop(self) -> None:
        logger.info("BotAiAgent proactive gameplay & chat loop started")
        await asyncio.sleep(18.0)
        while True:
            for slug, cfg in list(self.configs.items()):
                try:
                    await self._proactive_tick_server(slug, cfg)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("BotAiAgent proactive error (%s): %s", slug, exc)
            await asyncio.sleep(random.uniform(75.0, 165.0))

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
