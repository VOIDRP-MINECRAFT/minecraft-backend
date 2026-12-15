"""Smart Telegram alerts for platform admins (cron every 2 minutes).

Monitors and sends instant, deduplicated HTML alerts with inline admin links:
1. Game servers down / recovered (systemd unit state, skipping maintenance servers).
2. Host disks low (< 15% free or < 15 GB) and critical RAM (> 92% for 2 ticks).
3. New player feedback tickets (`player_feedback`).
4. New launcher crash reports (`launcher_crash_reports`).
5. New failed server backups (`server_backups`).

State is persisted in `/home/mironoouv/logs/admin-alerts-state.json` so alerts
never spam on repeated cron runs. Run with `--test` to send a live health digest.
"""
from __future__ import annotations

import argparse
import fcntl
import html
import json
import logging
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from apps.api.app.core import integration_notices as notices
from apps.api.app.core import integration_reach, server_ops
from apps.api.app.db import SessionLocal
from apps.api.app.models.game_server import GameServer
from apps.api.app.models.server_status_sample import ServerStatusSample
from apps.api.app.models.user import User

log = logging.getLogger("admin-alerts")

LOCK_PATH = "/tmp/voidrp-admin-alerts.lock"
STATE_PATH = Path(os.environ.get("VOIDRP_ALERTS_STATE", "/home/mironoouv/logs/admin-alerts-state.json"))

DISK_WARN_PCT = 15.0
DISK_WARN_GB = 15.0
DISK_COOLDOWN_SEC = 6 * 3600
RAM_WARN_PCT = 92.0
RAM_COOLDOWN_SEC = 2 * 3600
BACKUP_COOLDOWN_SEC = 3600


def _now_ts() -> float:
    return time.time()


def _site() -> str:
    return notices._site()


def _load_state() -> dict:
    if STATE_PATH.is_file():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    return {}


def _save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)


def _admin_chat_ids(session: Session) -> list[int]:
    rows = session.scalars(
        select(User.telegram_user_id).where(
            User.is_admin.is_(True),
            User.is_active.is_(True),
            User.telegram_user_id.is_not(None),
        )
    ).all()
    return [int(cid) for cid in rows if cid]


def _notify_admins(chat_ids: list[int], msg: str, buttons: list[tuple[str, str]] | None = None) -> None:
    for cid in chat_ids:
        try:
            ok = notices._send(cid, msg[:4000], buttons=buttons)
            if not ok:
                log.warning("Failed to send Telegram alert to %s", cid)
        except Exception as exc:  # noqa: BLE001
            log.warning("Telegram send error for %s: %s", cid, exc)


def _unit_running(unit: str) -> bool:
    props = server_ops._systemctl_props(unit, ("ActiveState", "MainPID"))
    return props.get("ActiveState") == "active" and int(props.get("MainPID") or 0) > 0


def _ram_usage() -> tuple[float, float, float]:
    """Returns (used_pct, used_gb, total_gb) from /proc/meminfo."""
    info: dict[str, int] = {}
    with open("/proc/meminfo", encoding="utf-8") as f:
        for line in f:
            parts = line.split()
            if len(parts) >= 2 and parts[0].endswith(":"):
                info[parts[0][:-1]] = int(parts[1])
    total_kb = info.get("MemTotal", 0)
    avail_kb = info.get("MemAvailable", info.get("MemFree", 0))
    if not total_kb:
        return 0.0, 0.0, 0.0
    used_kb = max(0, total_kb - avail_kb)
    return (used_kb / total_kb) * 100.0, used_kb / (1024**2), total_kb / (1024**2)


def _disks_info() -> list[dict]:
    seen_devs: set[int] = set()
    out = []
    for mount in ("/", "/mnt/ssd", "/home"):
        if not os.path.exists(mount):
            continue
        try:
            dev = os.stat(mount).st_dev
            if dev in seen_devs:
                continue
            seen_devs.add(dev)
            u = shutil.disk_usage(mount)
            free_pct = (u.free / u.total * 100.0) if u.total else 100.0
            out.append({
                "mount": mount,
                "free_gb": u.free / (1024**3),
                "total_gb": u.total / (1024**3),
                "free_pct": free_pct,
            })
        except OSError:
            continue
    return out


def record_status_samples(session: Session) -> None:
    """Record 5-minute uptime & online snapshots for our own systemd-managed servers."""
    now_dt = datetime.now(timezone.utc)
    servers = session.scalars(select(GameServer).where(GameServer.systemd_unit.is_not(None))).all()
    wrote = 0
    for srv in servers:
        last_at = session.scalar(
            select(ServerStatusSample.at)
            .where(ServerStatusSample.server_id == srv.id)
            .order_by(ServerStatusSample.at.desc())
            .limit(1)
        )
        if last_at is not None and (now_dt - last_at).total_seconds() < 240:
            continue
        ping = integration_reach.check(srv)
        is_up = bool(ping.get("ok"))
        # During planned maintenance, skip writing red 'down' samples so uptime isn't ruined
        if srv.maintenance and not is_up:
            continue
        sample = ServerStatusSample(
            server_id=srv.id,
            at=now_dt,
            up=is_up,
            online=ping.get("players") if is_up else 0,
            max_players=ping.get("max") or srv.max_players,
        )
        session.add(sample)
        wrote += 1
    if wrote:
        session.commit()
        log.info("Recorded %d server status sample(s)", wrote)


def check_servers(session: Session, state: dict, chat_ids: list[int], first_run: bool) -> None:
    srv_state: dict[str, dict] = state.setdefault("servers", {})
    now = _now_ts()
    servers = session.scalars(select(GameServer).order_by(GameServer.sort_order)).all()
    for srv in servers:
        if not srv.systemd_unit:
            continue
        is_up = _unit_running(srv.systemd_unit)
        prev = srv_state.get(srv.slug)

        # Skip alerting on maintenance servers, just track state
        if srv.maintenance:
            srv_state[srv.slug] = {"up": is_up, "since": now}
            continue

        if prev is None or first_run:
            srv_state[srv.slug] = {"up": is_up, "since": now}
            continue

        was_up = bool(prev.get("up"))
        if was_up and not is_up:
            srv_state[srv.slug] = {"up": False, "since": now}
            msg = (
                f"🔴 <b>Сервер упал: {html.escape(srv.name)}</b>\n"
                f"Юнит <code>{html.escape(srv.systemd_unit)}</code> не активен."
            )
            _notify_admins(chat_ids, msg, [("Открыть мониторинг", f"{_site()}/admin/monitoring")])
        elif not was_up and is_up:
            down_min = max(1, int((now - float(prev.get("since", now))) / 60))
            srv_state[srv.slug] = {"up": True, "since": now}
            msg = (
                f"🟢 <b>Сервер снова онлайн: {html.escape(srv.name)}</b>\n"
                f"Время простоя: ~{down_min} мин."
            )
            _notify_admins(chat_ids, msg, [("Открыть мониторинг", f"{_site()}/admin/monitoring")])


def check_host_resources(state: dict, chat_ids: list[int]) -> None:
    now = _now_ts()
    # 1. Disks
    disk_cd: dict[str, float] = state.setdefault("disk_cooldown", {})
    for d in _disks_info():
        if d["free_pct"] < DISK_WARN_PCT or d["free_gb"] < DISK_WARN_GB:
            last = float(disk_cd.get(d["mount"], 0))
            if now - last >= DISK_COOLDOWN_SEC:
                disk_cd[d["mount"]] = now
                msg = (
                    f"⚠️ <b>Заканчивается место на диске {html.escape(d['mount'])}</b>\n"
                    f"Свободно: <b>{d['free_gb']:.1f} ГБ</b> из {d['total_gb']:.1f} ГБ ({d['free_pct']:.1f}%)."
                )
                _notify_admins(chat_ids, msg, [("Мониторинг", f"{_site()}/admin/monitoring")])

    # 2. RAM (require 2 consecutive high ticks)
    ram_pct, ram_used, ram_total = _ram_usage()
    if ram_pct >= RAM_WARN_PCT:
        streak = int(state.get("ram_high_streak", 0)) + 1
        state["ram_high_streak"] = streak
        last_ram = float(state.get("ram_cooldown", 0))
        if streak >= 2 and now - last_ram >= RAM_COOLDOWN_SEC:
            state["ram_cooldown"] = now
            msg = (
                f"⚠️ <b>Критическая загрузка RAM на хосте</b>\n"
                f"Занято: <b>{ram_pct:.1f}%</b> ({ram_used:.1f} / {ram_total:.1f} ГБ)."
            )
            _notify_admins(chat_ids, msg, [("Мониторинг", f"{_site()}/admin/monitoring")])
    else:
        state["ram_high_streak"] = 0


def check_feedback(session: Session, state: dict, chat_ids: list[int], first_run: bool) -> None:
    last_ts = state.get("last_feedback_at")
    if first_run or not last_ts:
        latest = session.execute(text("SELECT MAX(created_at) FROM player_feedback")).scalar()
        state["last_feedback_at"] = latest.isoformat() if latest else datetime.now(timezone.utc).isoformat()
        return

    rows = session.execute(
        text(
            "SELECT f.id, f.type, f.title, f.body, f.created_at, u.site_login "
            "FROM player_feedback f LEFT JOIN users u ON u.id = f.user_id "
            "WHERE f.created_at > :since ORDER BY f.created_at ASC LIMIT 5"
        ),
        {"since": last_ts},
    ).fetchall()
    if not rows:
        return

    for r in rows:
        who = html.escape(r.site_login or "Игрок")
        title = html.escape((r.title or "Без темы")[:120])
        body = html.escape((r.body or "").strip()[:280])
        ftype = html.escape(r.type or "feedback")
        msg = (
            f"📩 <b>Новое обращение ({ftype})</b>\n"
            f"От: <code>{who}</code>\n"
            f"<b>{title}</b>\n"
            f"{body}"
        )
        _notify_admins(chat_ids, msg, [("Открыть обращения", f"{_site()}/admin/feedback")])
        state["last_feedback_at"] = r.created_at.isoformat()


def check_crashes(session: Session, state: dict, chat_ids: list[int], first_run: bool) -> None:
    last_ts = state.get("last_crash_at")
    if first_run or not last_ts:
        latest = session.execute(text("SELECT MAX(created_at) FROM launcher_crash_reports")).scalar()
        state["last_crash_at"] = latest.isoformat() if latest else datetime.now(timezone.utc).isoformat()
        return

    rows = session.execute(
        text(
            "SELECT id, player_nickname, server_slug, exit_code, launcher_version, created_at "
            "FROM launcher_crash_reports WHERE created_at > :since ORDER BY created_at ASC LIMIT 5"
        ),
        {"since": last_ts},
    ).fetchall()
    if not rows:
        return

    for r in rows:
        nick = html.escape(r.player_nickname or "Неизвестный")
        srv = html.escape(r.server_slug or "—")
        code = html.escape(str(r.exit_code)) if r.exit_code is not None else "—"
        ver = html.escape(r.launcher_version or "—")
        msg = (
            f"💥 <b>Новый краш-репорт лаунчера</b>\n"
            f"Игрок: <code>{nick}</code> · Сервер: <b>{srv}</b>\n"
            f"Код выхода: <code>{code}</code> · Лаунчер: <code>{ver}</code>"
        )
        _notify_admins(chat_ids, msg, [("Открыть краш-репорты", f"{_site()}/admin/crash-reports")])
        state["last_crash_at"] = r.created_at.isoformat()


def check_failed_backups(session: Session, state: dict, chat_ids: list[int], first_run: bool) -> None:
    last_ts = state.get("last_failed_backup_at")
    if first_run or not last_ts:
        latest = session.execute(
            text("SELECT MAX(created_at) FROM server_backups WHERE status IN ('failed', 'error')")
        ).scalar()
        state["last_failed_backup_at"] = latest.isoformat() if latest else datetime.now(timezone.utc).isoformat()
        return

    rows = session.execute(
        text(
            "SELECT b.id, b.error, b.created_at, s.name AS server_name, s.slug AS server_slug "
            "FROM server_backups b JOIN game_servers s ON s.id = b.server_id "
            "WHERE b.status IN ('failed', 'error') AND b.created_at > :since "
            "ORDER BY b.created_at ASC LIMIT 5"
        ),
        {"since": last_ts},
    ).fetchall()
    if not rows:
        return

    cd: dict[str, float] = state.setdefault("backup_cooldown", {})
    now = _now_ts()
    for r in rows:
        state["last_failed_backup_at"] = r.created_at.isoformat()
        last_sent = float(cd.get(r.server_slug, 0))
        if now - last_sent < BACKUP_COOLDOWN_SEC:
            continue
        cd[r.server_slug] = now
        err = html.escape((r.error or "Неизвестная ошибка")[:240])
        msg = (
            f"⚠️ <b>Ошибка бэкапа: {html.escape(r.server_name)}</b>\n"
            f"<code>{err}</code>"
        )
        _notify_admins(chat_ids, msg, [("Открыть бэкапы", f"{_site()}/admin/backups")])


def send_test_digest(session: Session, chat_ids: list[int]) -> None:
    servers = session.scalars(select(GameServer).order_by(GameServer.sort_order)).all()
    srv_lines = []
    for srv in servers:
        if not srv.systemd_unit:
            continue
        up = _unit_running(srv.systemd_unit)
        icon = "🟡" if srv.maintenance else ("🟢" if up else "🔴")
        st = "техработы" if srv.maintenance else ("онлайн" if up else "офлайн")
        srv_lines.append(f"{icon} <b>{html.escape(srv.name)}</b> — {st}")

    ram_pct, ram_used, ram_total = _ram_usage()
    disk_lines = [
        f"💾 <code>{html.escape(d['mount'])}</code>: свободно {d['free_gb']:.1f} / {d['total_gb']:.1f} ГБ ({d['free_pct']:.0f}%)"
        for d in _disks_info()
    ]

    msg = (
        "✅ <b>Умные алерты VoidRP подключены!</b>\n\n"
        "<b>Серверы:</b>\n" + ("\n".join(srv_lines) or "—") + "\n\n"
        f"<b>Ресурсы хоста:</b>\n"
        f"🧠 RAM: <b>{ram_pct:.1f}%</b> ({ram_used:.1f} / {ram_total:.1f} ГБ)\n"
        + "\n".join(disk_lines)
        + "\n\n<i>Теперь буду мгновенно писать сюда при падении сервера, новых обращениях, крашах, ошибках бэкапов и нехватке места/RAM.</i>"
    )
    _notify_admins(chat_ids, msg, [("Открыть админку", f"{_site()}/admin")])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--test", action="store_true", help="Send a live test digest to admins")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    lock = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0

    session = SessionLocal()
    try:
        chat_ids = _admin_chat_ids(session)
        if not chat_ids:
            log.info("No admin users with linked Telegram found")
            return 0

        state = _load_state()
        first_run = not bool(state.get("initialized"))

        record_status_samples(session)
        check_servers(session, state, chat_ids, first_run)
        check_host_resources(state, chat_ids)
        check_feedback(session, state, chat_ids, first_run)
        check_crashes(session, state, chat_ids, first_run)
        check_failed_backups(session, state, chat_ids, first_run)

        state["initialized"] = True
        state["last_run_at"] = datetime.now(timezone.utc).isoformat()
        _save_state(state)

        if args.test:
            send_test_digest(session, chat_ids)
            log.info("Test alert digest sent to %d admin(s)", len(chat_ids))
    finally:
        session.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
