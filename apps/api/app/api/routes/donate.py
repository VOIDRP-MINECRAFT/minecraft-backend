from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session

from apps.api.app.config import get_settings
from apps.api.app.core.legal_documents import DISTRIBUTION_PURCHASES
from apps.api.app.db import get_db_session
from apps.api.app.dependencies.auth import get_current_user
from apps.api.app.dependencies.server_context import resolve_server
from apps.api.app.models.game_server import GameServer
from apps.api.app.models.user import User
from apps.api.app.services.consent_service import ConsentService
from apps.api.app.services.easydonate_service import EasyDonateError, EasyDonateService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/donate", tags=["donate"])


def get_donate_service(
    server: Annotated[GameServer, Depends(resolve_server)],
) -> EasyDonateService:
    # Scope products/payment to the active server's EasyDonate shop so commands
    # are delivered to that server; falls back to the global default when unset.
    # Only the default server falls back to the global shop key.
    return EasyDonateService.for_server(server, get_settings())


class PaymentCreateRequest(BaseModel):
    products: dict[int, int]
    coupon: str | None = None


class DonateCallbackPayload(BaseModel):
    payment_id: int
    shop_id: int
    customer: str
    email: str | None = None
    ip: str | None = None
    server: object | None = None
    cost: float
    income: float | None = None
    payment_type: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    products: list = []
    signature: str


# EasyDonate returns shop internals (console commands that deliver a product, server IPs, shop ids).
# The public endpoints pass on only what a buyer needs to see.
_PUBLIC_PRODUCT_FIELDS = ("id", "name", "price", "old_price", "type", "number", "description", "image", "category_id", "sort_index")


def _public_product(product: dict) -> dict:
    return {key: product.get(key) for key in _PUBLIC_PRODUCT_FIELDS}


def _public_payment(payment: dict) -> dict:
    return {
        "id": payment.get("id"),
        "customer": payment.get("customer"),
        "cost": payment.get("cost"),
        "payment_type": payment.get("payment_type"),
        "created_at": payment.get("created_at"),
        "products": [
            {"id": item.get("id"), "name": item.get("name"), "amount": item.get("amount")}
            for item in (payment.get("products") or [])
            if isinstance(item, dict)
        ],
    }


@router.get("/products")
def list_products(service: Annotated[EasyDonateService, Depends(get_donate_service)]):
    if not service.configured:
        return []
    try:
        products = service.get_products()
    except EasyDonateError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=exc.message)
    return [
        _public_product(p)
        for p in sorted((p for p in products if isinstance(p, dict) and not p.get("is_hidden")), key=lambda p: p.get("sort_index") or 0)
    ]


@router.get("/products/{product_id}")
def get_product(
    product_id: int,
    service: Annotated[EasyDonateService, Depends(get_donate_service)],
):
    try:
        product = service.get_product(product_id)
    except EasyDonateError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.message)
    return _public_product(product) if isinstance(product, dict) else product


@router.get("/servers")
def list_servers(service: Annotated[EasyDonateService, Depends(get_donate_service)]):
    if not service.configured:
        return []
    try:
        return service.get_servers()
    except EasyDonateError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=exc.message)


def _visible_buyers(db: Session) -> set[str]:
    # A buyer's nickname is public only with their consent to distribution (152-FZ art. 10.1).
    return ConsentService(db).nicknames_allowing(DISTRIBUTION_PURCHASES)


@router.get("/payments/last")
def last_payments(
    service: Annotated[EasyDonateService, Depends(get_donate_service)],
    db: Annotated[Session, Depends(get_db_session)],
):
    if not service.configured:
        return []
    try:
        payments = service.get_last_payments()
    except EasyDonateError as exc:
        logger.warning("EasyDonate last_payments degraded: %s", exc.message)
        return []
    if not isinstance(payments, list):
        return payments
    visible = _visible_buyers(db)
    out = []
    for p in payments:
        if not isinstance(p, dict):
            continue
        row = _public_payment(p)
        if str(row.get("customer") or "").lower() not in visible:
            row["customer"] = None
        out.append(row)
    return out


@router.get("/top-donors")
def top_donors(
    service: Annotated[EasyDonateService, Depends(get_donate_service)],
    db: Annotated[Session, Depends(get_db_session)],
):
    """Leaderboard of top supporters: only buyers who allowed their nickname to be shown."""
    if not service.configured:
        return []
    try:
        top = service.get_top_donors(limit=50)
    except EasyDonateError as exc:
        logger.warning("EasyDonate top_donors degraded: %s", exc.message)
        return []
    visible = _visible_buyers(db)
    return [row for row in top if str(row.get("nickname") or "").lower() in visible][:8]


@router.post("/payment")
def create_payment(
    payload: PaymentCreateRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[EasyDonateService, Depends(get_donate_service)],
):
    if not service.configured:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Donations are not set up for this server")
    if not current_user.player_account or not current_user.player_account.minecraft_nickname:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Minecraft nickname not linked to account",
        )
    nickname = current_user.player_account.minecraft_nickname
    settings = get_settings()
    success_url = f"{settings.website_base_url}/shop?returned=1"
    try:
        result = service.create_payment(
            customer=nickname,
            products=payload.products,
            email=current_user.email,
            coupon=payload.coupon,
            success_url=success_url,
        )
        return {"url": result.get("url") or result.get("payment_url") or result}
    except EasyDonateError as exc:
        logger.error("EasyDonate payment error code=%s message=%s", exc.code, exc.message)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=exc.message)


def _callback_services(db: Session) -> list[EasyDonateService]:
    """A service per shop there is: each server's own key, and the global one. EasyDonate
    calls one URL for every shop, so the payment is checked against each until one signs."""
    keys = {k for (k,) in db.query(GameServer.easydonate_shop_key).filter(GameServer.easydonate_shop_key.isnot(None)).all() if k}
    services = [EasyDonateService(settings=get_settings(), shop_key=k) for k in keys]
    services.append(EasyDonateService(settings=get_settings()))
    return services


@router.post("/callback", status_code=status.HTTP_200_OK)
async def callback(request: Request, db: Annotated[Session, Depends(get_db_session)]):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON")

    if not isinstance(body, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload")
    try:
        payload = DonateCallbackPayload(**body)
    except ValidationError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload")

    service = next((svc for svc in _callback_services(db) if svc.verify_callback_signature(
        payment_id=payload.payment_id,
        cost=payload.cost,
        customer=payload.customer,
        signature=payload.signature,
    )), None)
    if service is None:
        logger.warning("EasyDonate callback: invalid signature for payment_id=%s", payload.payment_id)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid signature")

    product_names = [
        (p.get("name") if isinstance(p, dict) else None) or str(p.get("id", "?") if isinstance(p, dict) else p)
        for p in payload.products
    ]
    logger.info(
        "DONATE | payment_id=%s customer=%s cost=%.2f type=%s products=%s",
        payload.payment_id,
        payload.customer,
        payload.cost,
        payload.payment_type,
        product_names,
    )

    # Fresh purchase → refresh the public donor wall / payments feed on next read.
    service.invalidate_payment_caches()

    return {"ok": True}