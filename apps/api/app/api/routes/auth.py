from __future__ import annotations

from html import escape
from typing import Annotated

from apps.api.app.api.routes.account import staff_user_read
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from apps.api.app.config import get_settings
from apps.api.app.core.audit import client_ip
from apps.api.app.core.legal_documents import DOC_DISTRIBUTION, DOC_OFFER, DOC_PERSONAL_DATA
from apps.api.app.core.user_messages import translate_user_message
from apps.api.app.db import get_db_session
from apps.api.app.schemas.auth import (
    EmailActionResponse,
    LoginRequest,
    LoginResponse,
    LogoutRequest,
    RefreshRequest,
    RefreshResponse,
    RegisterRequest,
    RegisterResponse,
    RequestPasswordResetRequest,
    ResendVerificationRequest,
    ResetPasswordRequest,
    VerifyEmailRequest,
)
from apps.api.app.services.consent_service import ConsentService
from apps.api.app.services.auth_service import (
    AuthService,
    AuthenticationError,
    ConflictError,
    TokenValidationError,
)
from apps.api.app.services.email_service import LoggingEmailService, ResendEmailService

router = APIRouter(prefix="/auth", tags=["auth"])


def get_email_service():
    settings = get_settings()
    if settings.email_backend == "resend":
        return ResendEmailService(settings=settings)
    return LoggingEmailService()


def get_auth_service(
    session: Annotated[Session, Depends(get_db_session)],
) -> AuthService:
    return AuthService(session=session, email_service=get_email_service())


def _clean_source(value: str | None) -> str | None:
    """«TikTok», «utm:vk», «ref:yandex.ru» → a short lowercase label, or None."""
    import re as _re

    v = _re.sub(r"[^a-z0-9_.:\-]+", "", (value or "").strip().lower())[:64]
    return v or None


@router.post("/register", response_model=RegisterResponse, status_code=status.HTTP_201_CREATED)
def register(
    payload: RegisterRequest,
    request: Request,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> RegisterResponse:
    if not (payload.accept_offer and payload.accept_personal_data):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Чтобы создать аккаунт, примите условия договора оферты и дайте согласие на обработку персональных данных.",
        )
    try:
        user, player_account = auth_service.register_user(
            site_login=payload.site_login,
            minecraft_nickname=payload.minecraft_nickname,
            email=payload.email,
            password=payload.password,
            referral_code=payload.referral_code,
        )
    except ConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=translate_user_message(str(exc)),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=translate_user_message(str(exc)),
        ) from exc

    src = _clean_source(payload.source)
    if src or payload.landing:
        user.signup_source = src
        user.signup_landing = (payload.landing or "")[:200] or None
        auth_service.session.commit()

    consents = ConsentService(auth_service.session)
    meta = {"source": "register", "ip": client_ip(request), "user_agent": request.headers.get("user-agent")}
    consents.record(user.id, DOC_OFFER, granted=True, **meta)
    consents.record(user.id, DOC_PERSONAL_DATA, granted=True, **meta)
    consents.record(
        user.id,
        DOC_DISTRIBUTION,
        granted=True,
        options={"profile": payload.distribution_profile, "map": payload.distribution_map, "purchases": payload.distribution_purchases},
        **meta,
    )
    auth_service.session.commit()

    return RegisterResponse(
        message="Аккаунт создан. Мы отправили письмо для подтверждения почты.",
        user=user,
        player_account=player_account,
        verification_requested=True,
    )


@router.post("/login", response_model=LoginResponse)
def login(
    payload: LoginRequest,
    request: Request,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> LoginResponse:
    try:
        result = auth_service.login(
            login=payload.login,
            password=payload.password,
            device_name=payload.device_name,
            ip=client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except AuthenticationError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=translate_user_message(str(exc)),
        ) from exc

    return LoginResponse(
        access_token=result.access_token,
        refresh_token=result.refresh_token,
        access_expires_in=result.access_expires_in,
        refresh_expires_in=result.refresh_expires_in,
        user=staff_user_read(auth_service.session, result.user),
        player_account=result.player_account,
    )


@router.post("/refresh", response_model=RefreshResponse)
def refresh(
    payload: RefreshRequest,
    request: Request,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> RefreshResponse:
    try:
        result = auth_service.refresh(
            raw_refresh_token=payload.refresh_token,
            device_name=payload.device_name,
            ip=client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except AuthenticationError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=translate_user_message(str(exc)),
        ) from exc

    return RefreshResponse(
        access_token=result.access_token,
        refresh_token=result.refresh_token,
        access_expires_in=result.access_expires_in,
        refresh_expires_in=result.refresh_expires_in,
        user=staff_user_read(auth_service.session, result.user),
        player_account=result.player_account,
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    payload: LogoutRequest,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> None:
    auth_service.logout(raw_refresh_token=payload.refresh_token)


@router.post("/verify-email", response_model=EmailActionResponse)
def verify_email(
    payload: VerifyEmailRequest,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> EmailActionResponse:
    try:
        auth_service.verify_email(raw_token=payload.token)
    except TokenValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=translate_user_message(str(exc)),
        ) from exc

    return EmailActionResponse(message="Почта успешно подтверждена.")



def _render_email_confirmation_page(
    *,
    success: bool,
    title: str,
    message: str,
    website_url: str,
) -> HTMLResponse:
    safe_title = escape(title)
    safe_message = escape(message)
    safe_website_url = escape(website_url)

    banner_color = "#16a34a" if success else "#dc2626"
    banner_title = "Успешно" if success else "Ошибка"

    html = f"""<!DOCTYPE html>
<html lang=\"ru\">
  <head>
    <meta charset=\"UTF-8\" />
    <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\" />
    <title>{safe_title}</title>
  </head>
  <body style=\"margin:0;padding:0;background:#0f1115;font-family:Arial,Helvetica,sans-serif;color:#e8ecf1;\">
    <div style=\"max-width:720px;margin:0 auto;padding:32px 16px;\">
      <div style=\"background:#171b22;border:1px solid #2b3442;border-radius:20px;overflow:hidden;\">
        <div style=\"padding:16px 24px;background:{banner_color};font-size:14px;font-weight:700;\">
          {banner_title}
        </div>
        <div style=\"padding:32px;\">
          <div style=\"font-size:28px;font-weight:700;line-height:1.2;margin-bottom:12px;color:#ffffff;\">
            {safe_title}
          </div>
          <div style=\"font-size:16px;line-height:1.7;color:#c7d0db;margin-bottom:24px;\">
            {safe_message}
          </div>
          <a href=\"{safe_website_url}\" style=\"display:inline-block;padding:14px 22px;border-radius:12px;background:#5865f2;color:#ffffff;text-decoration:none;font-size:16px;font-weight:700;\">
            Перейти на сайт
          </a>
        </div>
      </div>
    </div>
  </body>
</html>"""
    return HTMLResponse(content=html)


@router.get("/verify-email/confirm", response_class=HTMLResponse)
def verify_email_confirm(
    token: str = Query(min_length=16, max_length=512),
    auth_service: Annotated[AuthService, Depends(get_auth_service)] = None,
):
    settings = get_settings()

    try:
        auth_service.verify_email(raw_token=token)
    except TokenValidationError as exc:
        return _render_email_confirmation_page(
            success=False,
            title="Подтверждение не выполнено",
            message=f"Не удалось подтвердить почту: {translate_user_message(str(exc))}",
            website_url=settings.website_base_url,
        )

    return _render_email_confirmation_page(
        success=True,
        title="Почта подтверждена",
        message="Адрес электронной почты успешно подтверждён. Теперь можно вернуться на сайт VoidRP.",
        website_url=settings.website_base_url,
    )


@router.post("/resend-verification", response_model=EmailActionResponse)
def resend_verification(
    payload: ResendVerificationRequest,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> EmailActionResponse:
    auth_service.resend_verification_email(email=payload.email)
    return EmailActionResponse(
        message="Если аккаунт существует и почта ещё не подтверждена, мы отправили новое письмо для подтверждения."
    )


@router.post("/request-password-reset", response_model=EmailActionResponse)
def request_password_reset(
    payload: RequestPasswordResetRequest,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> EmailActionResponse:
    auth_service.request_password_reset(email=payload.email)
    return EmailActionResponse(
        message="Если аккаунт существует, мы отправили письмо для сброса пароля."
    )


@router.post("/reset-password", response_model=EmailActionResponse)
def reset_password(
    payload: ResetPasswordRequest,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> EmailActionResponse:
    try:
        auth_service.reset_password(raw_token=payload.token, new_password=payload.new_password)
    except TokenValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=translate_user_message(str(exc)),
        ) from exc

    return EmailActionResponse(message="Пароль успешно изменён.")


# ── Two-way SSO bridge with VoidTop (monitoring.void-rp.ru) ─────────────────

_ALLOWED_RF_EMAIL_DOMAINS = frozenset({
    "mail.ru", "bk.ru", "inbox.ru", "list.ru", "internet.ru", "mail.ua",
    "yandex.ru", "ya.ru", "yandex.com", "yandex.by", "yandex.kz", "yandex.ua",
    "rambler.ru", "lenta.ru", "autorambler.ru", "myrambler.ru", "ro.ru", "rambler.ua",
    "vk.com", "xmail.ru",
})


def _sso_b64u_encode(raw: bytes) -> str:
    import base64
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _sso_b64u_decode(val: str) -> bytes:
    import base64
    pad = "=" * (-len(val) % 4)
    return base64.urlsafe_b64decode(val + pad)


def _sign_sso_ticket(secret: str, payload: dict) -> str:
    import hashlib
    import hmac
    import json
    body = _sso_b64u_encode(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    sig = _sso_b64u_encode(hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{sig}"


def _verify_sso_ticket(secret: str, ticket: str, expected_iss: str, expected_aud: str) -> dict:
    import hashlib
    import hmac
    import json
    import time

    parts = (ticket or "").strip().split(".")
    if len(parts) != 2:
        raise HTTPException(status_code=400, detail="Некорректный формат SSO-тикета")
    body, sig = parts
    expected_sig = _sso_b64u_encode(hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected_sig):
        raise HTTPException(status_code=401, detail="Подпись SSO-тикета недействительна")
    try:
        data = json.loads(_sso_b64u_decode(body).decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Повреждённый SSO-тикет") from exc
    if data.get("iss") != expected_iss or data.get("aud") != expected_aud:
        raise HTTPException(status_code=401, detail="Неверная область действия SSO-тикета")
    if int(data.get("exp", 0)) < int(time.time()):
        raise HTTPException(status_code=401, detail="Срок действия SSO-тикета истёк, попробуйте ещё раз")
    return data


def _is_allowed_rf_email(email: str) -> bool:
    e = (email or "").strip().lower()
    if "@" not in e:
        return False
    return e.rsplit("@", 1)[1] in _ALLOWED_RF_EMAIL_DOMAINS


from pydantic import BaseModel, Field as _Field
from apps.api.app.dependencies.auth import get_current_user as _get_current_user
from apps.api.app.models.user import User as _UserModel


class _SsoTicketExchangeRequest(BaseModel):
    ticket: str = _Field(min_length=16, max_length=2048)


@router.post("/sso/voidtop-ticket")
def issue_voidtop_sso_ticket(
    current_user: Annotated[_UserModel, Depends(_get_current_user)],
) -> dict:
    import time

    settings = get_settings()
    secret = (settings.void_sso_secret or "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="SSO-связка с VoidTop не настроена на сервере")

    now = int(time.time())
    mc_nick = ""
    if current_user.player_account and current_user.player_account.minecraft_nickname:
        mc_nick = current_user.player_account.minecraft_nickname

    ticket = _sign_sso_ticket(
        secret,
        {
            "iss": "voidrp",
            "aud": "voidtop",
            "sub": str(current_user.id),
            "email": current_user.email,
            "username": current_user.site_login,
            "mc_nickname": mc_nick,
            "is_admin": bool(current_user.is_admin),
            "iat": now,
            "exp": now + 90,
        },
    )
    return {"ticket": ticket, "expires_in": 90}


@router.post("/sso/voidtop-exchange")
def exchange_voidtop_sso_ticket(
    payload: _SsoTicketExchangeRequest,
    session: Annotated[Session, Depends(get_db_session)],
) -> dict:
    from sqlalchemy import or_, select

    settings = get_settings()
    secret = (settings.void_sso_secret or "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="SSO-связка с VoidTop не настроена на сервере")

    data = _verify_sso_ticket(secret, payload.ticket, expected_iss="voidtop", expected_aud="voidrp")
    email = str(data.get("email") or "").strip().lower()
    username = str(data.get("username") or "").strip()
    mc_nickname = str(data.get("mc_nickname") or "").strip()

    existing_user = None
    conds = []
    if email:
        conds.append(_UserModel.email_normalized == email)
    if username:
        conds.append(_UserModel.site_login_normalized == username.lower())
    if conds:
        existing_user = session.scalar(select(_UserModel).where(or_(*conds)))

    return {
        "exists": existing_user is not None,
        "existing_login": existing_user.site_login if existing_user else None,
        "username": username,
        "mc_nickname": mc_nickname or username,
        "email": email,
        "email_allowed_rf": _is_allowed_rf_email(email),
    }
