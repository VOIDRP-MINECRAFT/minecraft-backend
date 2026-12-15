"""Daily Yandex Metrika OAuth token auto-renewal worker (cron 06:15).

Checks ``expires_at`` in the Metrika token state file; if fewer than 14 days remain
(or ``--force`` is passed), exchanges ``refresh_token`` for a fresh token pair.
If refresh fails, notifies platform admins in Telegram with an authorization link.

Also supports ``--code <CODE>`` to exchange a one-time OAuth code and save both
``access_token`` and ``refresh_token`` into state + ``.env``.
"""
from __future__ import annotations

import argparse
import html
import logging
import sys
import time

import httpx
from sqlalchemy import select

from apps.api.app.core import integration_notices as notices
from apps.api.app.db import SessionLocal
from apps.api.app.models.user import User
from apps.api.app.services import metrika as metrika_svc

log = logging.getLogger("metrika-refresh")

RENEW_BEFORE_SECONDS = 14 * 86400


def _notify_admins_error(detail: str) -> None:
    _, _, client_id, _, _ = metrika_svc.get_credentials()
    auth_url = (
        f"https://oauth.yandex.ru/authorize?response_type=code&client_id={client_id}"
        if client_id
        else "https://oauth.yandex.ru/"
    )
    msg = (
        "⚠️ <b>Не удалось продлить токен Яндекс.Метрики</b>\n"
        f"Причина: <code>{html.escape(detail[:300])}</code>\n\n"
        "Открой ссылку, нажми «Разрешить» и обнови токен."
    )
    session = SessionLocal()
    try:
        chat_ids = session.scalars(
            select(User.telegram_user_id).where(
                User.is_admin.is_(True),
                User.is_active.is_(True),
                User.telegram_user_id.is_not(None),
            )
        ).all()
        for cid in chat_ids:
            if cid:
                notices._send(int(cid), msg, buttons=[("Авторизовать Яндекс", auth_url)])
    finally:
        session.close()


def exchange_code(code: str) -> int:
    _, _, client_id, client_secret, _ = metrika_svc.get_credentials()
    if not client_id or not client_secret:
        log.error("YANDEX_METRIKA_CLIENT_ID / CLIENT_SECRET not configured")
        return 1
    resp = httpx.post(
        metrika_svc.OAUTH_TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "code": code.strip(),
            "client_id": client_id,
            "client_secret": client_secret,
        },
        timeout=15,
    )
    if resp.status_code != 200:
        log.error("OAuth code exchange failed (%s): %s", resp.status_code, resp.text)
        return 1
    payload = resp.json()
    metrika_svc.save_token_state(
        payload["access_token"],
        payload.get("refresh_token", ""),
        payload.get("expires_in"),
    )
    log.info("Exchanged OAuth code and saved access_token + refresh_token")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true", help="Force refresh even if token is still fresh")
    parser.add_argument("--code", type=str, default="", help="Exchange one-time OAuth code for tokens")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.code:
        return exchange_code(args.code)

    state = metrika_svc.load_token_state()
    _, refresh, _, _, _ = metrika_svc.get_credentials()
    if not refresh:
        log.info("No refresh_token configured yet — skipping auto-refresh")
        return 0

    expires_at = float(state.get("expires_at") or 0)
    remaining = expires_at - time.time()
    if not args.force and expires_at > 0 and remaining > RENEW_BEFORE_SECONDS:
        log.info("Metrika token valid for %.1f more days — no refresh needed", remaining / 86400)
        return 0

    ok, detail = metrika_svc.refresh_access_token_sync()
    if ok:
        log.info("Metrika token refreshed proactively")
        return 0

    log.error("Metrika token refresh failed: %s", detail)
    _notify_admins_error(detail)
    return 1


if __name__ == "__main__":
    sys.exit(main())
