"""Universal Votifier v1 (RSA-2048) + NuVotifier v2 (HMAC-SHA256) bridge for VoidRP.

Listens on TCP 0.0.0.0:8192, accepts votes from MineCraftRating, HotMC,
PlanetMinecraft, Minecraft-MP, TopG and any Votifier-compatible monitoring list,
records them in `monitoring_votes` (visible on /vote and in /admin/retention),
and queues in-game `RetentionDelivery(kind="vote")` rewards automatically.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import struct
from datetime import datetime
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from apps.api.app.core.retention import MSK, NICK, settings as retention_settings
from apps.api.app.core.security import utc_now
from apps.api.app.db import SessionLocal
from apps.api.app.models.game_server import GameServer
from apps.api.app.models.player_account import PlayerAccount
from apps.api.app.models.retention import MonitoringVote, RetentionDelivery

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [votifier] %(levelname)s %(message)s",
)
log = logging.getLogger("voidrp.votifier")

KEY_DIR = Path(os.environ.get("VOTIFIER_DIR", "/mnt/ssd/velocity/votifier"))
BIND_HOST = os.environ.get("VOTIFIER_HOST", "0.0.0.0")
BIND_PORT = int(os.environ.get("VOTIFIER_PORT", "8192"))
V2_MAGIC = 0x733A

KNOWN_PROVIDERS = [
    ("minecraftrating", "minecraftrating"),
    ("minecraft-statistic", "minecraft-statistic"),
    ("millida", "millida"),
    ("hotmc", "hotmc"),
    ("tmonitoring", "tmonitoring"),
    ("monitoringminecraft", "monitoringminecraft"),
    ("mcrate", "mcrate"),
    ("mctop", "mctop"),
    ("planetminecraft", "planetminecraft"),
    ("minecraft-mp", "minecraft-mp"),
    ("minecraftservers", "minecraftservers"),
    ("topg", "topg"),
]


def ensure_keys() -> tuple[rsa.RSAPrivateKey, str, str]:
    rsa_dir = KEY_DIR / "rsa"
    rsa_dir.mkdir(parents=True, exist_ok=True)
    priv_path = rsa_dir / "private.key"
    pub_path = rsa_dir / "public.key"
    tok_path = KEY_DIR / "token.txt"

    if priv_path.exists():
        priv = serialization.load_pem_private_key(priv_path.read_bytes(), password=None)
    else:
        priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        priv_pem = priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        priv_path.write_bytes(priv_pem)
        os.chmod(priv_path, 0o600)

    pub_der = priv.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    pub_b64 = base64.b64encode(pub_der).decode("ascii")
    pub_path.write_text(pub_b64 + "\n", encoding="utf-8")

    if tok_path.exists():
        token = tok_path.read_text(encoding="utf-8").strip()
    else:
        token = secrets.token_urlsafe(24)
        tok_path.write_text(token + "\n", encoding="utf-8")
        os.chmod(tok_path, 0o600)

    return priv, pub_b64, token


def normalize_provider(service_name: str) -> str:
    low = (service_name or "").strip().lower()
    for needle, key in KNOWN_PROVIDERS:
        if needle in low:
            return key
    slug = re.sub(r"[^a-z0-9_-]+", "", low)[:32]
    return slug if len(slug) >= 2 else "votifier"


def record_vote(service_name: str, username: str, address: str | None) -> int:
    nick = (username or "").strip()[:32]
    if not nick:
        return 0
    provider = normalize_provider(service_name)
    day = datetime.now(MSK).date()
    recorded = 0

    with SessionLocal() as session:
        servers = session.scalars(
            select(GameServer)
            .where(GameServer.is_visible.is_(True), GameServer.staff_only.is_(False))
            .order_by(GameServer.is_default.desc(), GameServer.sort_order.asc())
        ).all()

        account = session.scalar(
            select(PlayerAccount).where(PlayerAccount.minecraft_nickname_normalized == nick.lower())
        )

        for srv in servers:
            res = session.execute(
                pg_insert(MonitoringVote)
                .values(
                    server_id=srv.id,
                    provider=provider,
                    nickname=nick,
                    vote_day=day,
                    ip=(address or "")[:64] or None,
                    user_id=account.user_id if account else None,
                )
                .on_conflict_do_nothing(
                    index_elements=["server_id", "provider", "nickname", "vote_day"]
                )
                .returning(MonitoringVote.id)
            )
            vote_id = res.scalar()
            if vote_id is None:
                continue
            recorded += 1

            cfg = retention_settings(srv)
            vcfg = cfg.get("votes") or {}
            if vcfg.get("enabled") and vcfg.get("commands") and NICK.match(nick):
                session.add(
                    RetentionDelivery(
                        server_id=srv.id,
                        user_id=account.user_id if account else None,
                        nickname=account.minecraft_nickname if account else nick,
                        kind="vote",
                        deliver_after=utc_now(),
                        created_by=f"vote:{provider}",
                    )
                )
                session.execute(
                    MonitoringVote.__table__.update()
                    .where(MonitoringVote.id == vote_id)
                    .values(rewarded=True)
                )
        session.commit()
    return recorded


def parse_v1(priv: rsa.RSAPrivateKey, raw: bytes) -> tuple[str, str, str]:
    plain = priv.decrypt(raw, padding.PKCS1v15()).decode("utf-8", errors="replace")
    lines = plain.split("\n")
    if len(lines) < 4 or lines[0].strip() != "VOTE":
        raise ValueError("Invalid Votifier v1 header")
    service = lines[1].strip()
    username = lines[2].strip()
    address = lines[3].strip()
    return service, username, address


def parse_v2(token: str, challenge: str, raw_json: bytes) -> tuple[str, str, str]:
    outer = json.loads(raw_json.decode("utf-8"))
    payload_str = outer.get("payload")
    sig_b64 = outer.get("signature")
    if not isinstance(payload_str, str) or not isinstance(sig_b64, str):
        raise ValueError("Missing v2 payload/signature")
    want = base64.b64encode(
        hmac.new(token.encode("utf-8"), payload_str.encode("utf-8"), hashlib.sha256).digest()
    ).decode("ascii")
    if not hmac.compare_digest(want, sig_b64):
        raise ValueError("Invalid v2 HMAC signature")
    data = json.loads(payload_str)
    if data.get("challenge") != challenge:
        raise ValueError("Challenge mismatch")
    return (
        str(data.get("serviceName") or ""),
        str(data.get("username") or ""),
        str(data.get("address") or ""),
    )


async def handle_client(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    priv: rsa.RSAPrivateKey,
    token: str,
) -> None:
    peer = writer.get_extra_info("peername")
    peer_ip = peer[0] if peer else None
    challenge = secrets.token_hex(12)
    try:
        writer.write(f"VOTIFIER 2 {challenge}\n".encode("ascii"))
        await writer.drain()

        head = await asyncio.wait_for(reader.readexactly(2), timeout=5.0)
        magic = struct.unpack(">H", head)[0]

        if magic == V2_MAGIC:
            length_bytes = await asyncio.wait_for(reader.readexactly(2), timeout=5.0)
            length = struct.unpack(">H", length_bytes)[0]
            if length <= 0 or length > 8192:
                raise ValueError(f"Bad v2 length: {length}")
            body = await asyncio.wait_for(reader.readexactly(length), timeout=5.0)
            service, username, addr = parse_v2(token, challenge, body)
            count = await asyncio.to_thread(record_vote, service, username, addr or peer_ip)
            log.info("V2 vote OK: service=%r user=%r recorded_servers=%d from=%s", service, username, count, peer_ip)
            writer.write(b'{"status":"ok"}\n')
            await writer.drain()
        else:
            rest = await asyncio.wait_for(reader.readexactly(254), timeout=5.0)
            block = head + rest
            service, username, addr = parse_v1(priv, block)
            count = await asyncio.to_thread(record_vote, service, username, addr or peer_ip)
            log.info("V1 vote OK: service=%r user=%r recorded_servers=%d from=%s", service, username, count, peer_ip)
    except asyncio.IncompleteReadError:
        log.debug("Client disconnected early: %s", peer_ip)
    except Exception as exc:  # noqa: BLE001
        log.warning("Vote rejected from %s: %s", peer_ip, exc)
        try:
            writer.write(json.dumps({"status": "error", "error": str(exc)}).encode("utf-8") + b"\n")
            await writer.drain()
        except Exception:
            pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def main() -> None:
    priv, pub_b64, token = ensure_keys()
    log.info("Votifier bridge ready on %s:%d (public.key saved to %s/rsa/public.key)", BIND_HOST, BIND_PORT, KEY_DIR)
    srv = await asyncio.start_server(
        lambda r, w: handle_client(r, w, priv, token),
        BIND_HOST,
        BIND_PORT,
    )
    async with srv:
        await srv.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
