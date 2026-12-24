from __future__ import annotations

import hashlib
import hmac
import logging
import time

import httpx

from apps.api.app.config import Settings, get_settings

logger = logging.getLogger(__name__)

_BASE = "https://easydonate.ru/api/v3"
_HEADERS = {"User-Agent": "VoidRP/1.0"}

# Simple process-level cache: key → (value, expires_at)
_cache: dict[str, tuple[object, float]] = {}


def _cache_get(key: str) -> object | None:
    entry = _cache.get(key)
    if entry and time.monotonic() < entry[1]:
        return entry[0]
    _cache.pop(key, None)
    return None


def _cache_set(key: str, value: object, ttl: int) -> None:
    _cache[key] = (value, time.monotonic() + ttl)


class EasyDonateError(Exception):
    def __init__(self, code: int, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


class EasyDonateService:
    def __init__(self, settings: Settings | None = None, server_id: int | None = None,
                 shop_key: str | None = None, use_global: bool = True) -> None:
        s = settings or get_settings()
        # A server's own shop key (game_servers.easydonate_shop_key) wins over the global one.
        # The global key is the main server's shop: other servers without a key of their
        # own have no shop at all (use_global=False) rather than showing the main one.
        self._key = shop_key or (s.easydonate_shop_key if use_global else None)
        # Caches are per shop: two shops must never see each other's payments.
        self._shop = hashlib.sha256((self._key or "").encode()).hexdigest()[:10]
        # Per-server override (from game_servers.easydonate_server_id) falls back
        # to the global default so single-server setups keep working.
        self._server_id = server_id if server_id is not None else (s.easydonate_server_id if use_global else None)
        self._headers = {**_HEADERS, "Shop-Key": self._key}

    @property
    def configured(self) -> bool:
        return bool(self._key)

    @classmethod
    def for_server(cls, server, settings: Settings | None = None) -> "EasyDonateService":
        # the .env shop is the main server's (PRIMARY_SERVER_SLUG), not whichever server the
        # site shows by default — switching the default must not move the shop
        s = settings or get_settings()
        return cls(settings=settings, server_id=server.easydonate_server_id,
                   shop_key=server.easydonate_shop_key, use_global=server.slug == s.primary_server_slug)

    def _ck(self, key: str) -> str:
        return f"{self._shop}:{key}"

    def _get(self, path: str, params: dict | None = None) -> dict:
        if not self._key:
            raise EasyDonateError(404, "Donations are not set up for this server")
        url = f"{_BASE}{path}"
        try:
            with httpx.Client(timeout=10) as client:
                r = client.get(url, headers=self._headers, params=params)
        except httpx.HTTPError as exc:
            logger.warning("EasyDonate unreachable path=%s: %s", path, exc)
            raise EasyDonateError(0, "EasyDonate не отвечает — попробуйте через минуту")
        if r.status_code == 429:
            raise EasyDonateError(429, "EasyDonate: слишком много запросов (rate limit). Попробуйте позже.")
        try:
            data = r.json()
        except ValueError:
            raise EasyDonateError(r.status_code, f"EasyDonate ответил не JSON (HTTP {r.status_code})")
        if not data.get("success"):
            msg = data.get("response") if isinstance(data.get("response"), str) else str(data)
            code = data.get("error_code", 0)
            logger.error("EasyDonate error path=%s code=%s msg=%s", path, code, msg)
            raise EasyDonateError(code, msg)
        return data["response"]

    def _post(self, path: str, payload: dict) -> dict:
        url = f"{_BASE}{path}"
        with httpx.Client(timeout=10) as client:
            r = client.post(url, headers=self._headers, data=payload)
            r.raise_for_status()
            data = r.json()
        if not data.get("success"):
            err = data.get("error", {})
            raise EasyDonateError(err.get("code", 0), err.get("message", "unknown error"))
        return data["response"]

    def get_products(self) -> list:
        key = f"products:{self._server_id}"
        cached = _cache_get(self._ck(key))
        if cached is not None:
            return cached  # type: ignore[return-value]
        result = self._get("/shop/products", params={"server_id": self._server_id})
        _cache_set(self._ck(key), result, ttl=300)
        return result

    def get_product(self, product_id: int) -> dict:
        key = f"product:{product_id}"
        cached = _cache_get(self._ck(key))
        if cached is not None:
            return cached  # type: ignore[return-value]
        result = self._get(f"/shop/product/{product_id}")
        _cache_set(self._ck(key), result, ttl=300)
        return result

    def get_servers(self) -> list:
        cached = _cache_get(self._ck("servers"))
        if cached is not None:
            return cached  # type: ignore[return-value]
        result = self._get("/shop/servers")
        _cache_set(self._ck("servers"), result, ttl=300)
        return result

    def create_payment(
        self,
        customer: str,
        products: dict[int, int],
        email: str | None = None,
        coupon: str | None = None,
        success_url: str | None = None,
    ) -> dict:
        if not self._key:
            raise EasyDonateError(404, "Donations are not set up for this server")
        if self._server_id is None:
            raise EasyDonateError(400, "Server ID is not configured for EasyDonate")
        if not email:
            raise EasyDonateError(400, "Для оплаты требуется email в профиле аккаунта")
        body: dict = {
            "username": customer,
            "server_id": int(self._server_id),
            "products": [{"id": int(pid), "quantity": int(qty)} for pid, qty in products.items()],
            "email": email,
            "lang": "ru",
        }
        if coupon:
            body["promocode"] = coupon
        if success_url:
            body["return_url"] = success_url
        headers = {**_HEADERS, "X-Shop-Key": self._key, "Content-Type": "application/json"}
        try:
            with httpx.Client(timeout=10) as client:
                r = client.post("https://api.easydonate.ru/v0/payments/create", headers=headers, json=body)
        except httpx.HTTPError as exc:
            logger.warning("EasyDonate v0 payment create unreachable: %s", exc)
            raise EasyDonateError(0, "EasyDonate не отвечает — попробуйте через минуту")
        if r.status_code == 429:
            raise EasyDonateError(429, "EasyDonate: слишком много запросов. Попробуйте позже.")
        try:
            data = r.json()
        except ValueError:
            raise EasyDonateError(r.status_code, f"EasyDonate ответил не JSON (HTTP {r.status_code})")
        if not data.get("success"):
            err = data.get("error") if isinstance(data.get("error"), dict) else {}
            msg = err.get("message") or data.get("message") or str(data)
            code = err.get("code") or r.status_code
            logger.error("EasyDonate v0 payment error code=%s msg=%s", code, msg)
            raise EasyDonateError(r.status_code, str(msg))
        return data.get("data") or {}

    @staticmethod
    def _strip_payment_pii(payments: list) -> list:
        """Drop buyer PII / internal fields from public payment views. This is a
        public endpoint, so it must not leak emails or the executed commands."""
        safe = []
        for p in payments:
            if not isinstance(p, dict):
                continue
            safe.append({k: v for k, v in p.items()
                         if k not in ("email", "sent_commands", "additional_fields", "ip")})
        return safe

    def get_last_payments(self) -> list:
        cached = _cache_get(self._ck("last_payments"))
        if cached is not None:
            return cached  # type: ignore[return-value]
        result = self._get("/shop/payments", params={"paginate": 10, "page": 1})
        data = result.get("data", result) if isinstance(result, dict) else result
        data = self._strip_payment_pii(data if isinstance(data, list) else [])
        _cache_set(self._ck("last_payments"), data, ttl=60)
        return data

    def get_top_donors(self, limit: int = 8) -> list:
        """Aggregate recent paid payments into a PII-free top-donors board:
        [{nickname, total, count}] sorted by total spend. Cached 5 min."""
        cached = _cache_get(self._ck(f"top_donors:{limit}"))
        if cached is not None:
            return cached  # type: ignore[return-value]
        result = self._get("/shop/payments", params={"paginate": 100, "page": 1})
        data = result.get("data", []) if isinstance(result, dict) else (result or [])
        agg: dict[str, dict] = {}
        for p in data:
            if not isinstance(p, dict) or p.get("status") != 2:
                continue
            nick = p.get("customer")
            if not nick:
                continue
            amount = float(p.get("cost") or p.get("enrolled") or 0)
            row = agg.setdefault(nick, {"nickname": nick, "total": 0.0, "count": 0})
            row["total"] += amount
            row["count"] += 1
        top = sorted(agg.values(), key=lambda r: r["total"], reverse=True)[:limit]
        for r in top:
            r["total"] = round(r["total"])
        _cache_set(self._ck(f"top_donors:{limit}"), top, ttl=300)
        return top

    def get_payments_paginated(self, page: int = 1, per_page: int = 20) -> dict:
        result = self._get("/shop/payments", params={"paginate": per_page, "page": page})
        return result if isinstance(result, dict) else {"data": result, "total": len(result), "current_page": 1, "last_page": 1, "per_page": per_page}

    def get_admin_overview(self) -> dict:
        """Single call that returns stats + first-page payments + products. Cached 5 min."""
        cached = _cache_get(self._ck("admin_overview"))
        if cached is not None:
            return cached  # type: ignore[return-value]
        from datetime import datetime

        # One payments request + one products request
        pay_result = self._get("/shop/payments", params={"paginate": 50, "page": 1})
        products = self.get_products()  # has its own cache

        data = pay_result.get("data", []) if isinstance(pay_result, dict) else pay_result
        total_count = pay_result.get("total", len(data)) if isinstance(pay_result, dict) else len(data)

        total_revenue = sum(float(p.get("cost", 0)) for p in data)
        unique_buyers = len({p.get("customer", "") for p in data if p.get("customer")})
        now = datetime.utcnow()
        month_prefix = f"{now.year}-{now.month:02d}"
        month_data = [p for p in data if str(p.get("created_at", "")).startswith(month_prefix)]
        month_revenue = sum(float(p.get("cost", 0)) for p in month_data)

        overview = {
            "stats": {
                "total_payments": total_count,
                "total_revenue": round(total_revenue, 2),
                "unique_buyers": unique_buyers,
                "month_payments": len(month_data),
                "month_revenue": round(month_revenue, 2),
                "products_count": len(products),
            },
            "payments": pay_result if isinstance(pay_result, dict) else {
                "data": data, "total": total_count, "current_page": 1, "last_page": 1, "per_page": 50,
            },
            "products": products,
            "chart_payments": data,  # all fetched payments for charts
        }
        _cache_set(self._ck("admin_overview"), overview, ttl=300)
        return overview

    def verify_callback_signature(self, payment_id: int, cost, customer: str, signature: str) -> bool:
        """EasyDonate signs the callback as HMAC-SHA256("{payment_id}@{cost}@{customer}",
        shop_key). The cost's string form is ambiguous after JSON parsing (400 vs 400.0
        vs 400.00), so we accept any of the common representations."""
        if not signature or not self._key:
            return False
        for cost_str in self._cost_variants(cost):
            message = f"{payment_id}@{cost_str}@{customer}"
            expected = hmac.new(self._key.encode(), message.encode(), hashlib.sha256).hexdigest()
            if hmac.compare_digest(expected, str(signature)):
                return True
        return False

    @staticmethod
    def _cost_variants(cost) -> set[str]:
        variants = {str(cost)}
        try:
            f = float(cost)
        except (TypeError, ValueError):
            return variants
        variants.add(str(f))            # 400.0
        variants.add(f"{f:.2f}")        # 400.00
        if f.is_integer():
            variants.add(str(int(f)))   # 400
        return variants

    def invalidate_payment_caches(self) -> None:
        """Drop cached payment views so a fresh purchase shows up right away
        (donor wall, shop payments feed, admin overview)."""
        for name in ("last_payments", "top_donors", "admin_overview"):
            prefix = self._ck(name)
            for key in [k for k in _cache if k == prefix or k.startswith(prefix + ":")]:
                _cache.pop(key, None)
