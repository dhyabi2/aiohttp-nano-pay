"""aiohttp.web middleware that charges requests in Nano (XNO)."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
from typing import Awaitable, Callable, Sequence

from aiohttp import web

from .claims import ClaimStore
from .nano import ASSET, BINDING, NETWORK, SCHEME, canonical_account, raw_from_xno
from .verify import NodeUnavailable, Payment, PaymentRefused, Verifier

#: request key under which the checked :class:`Payment` is stored
PAYMENT_KEY = web.RequestKey("nano_payment", Payment) if hasattr(web, "RequestKey") else "nano_payment"


def encode_payment(order_id: str, block_hash: str) -> str:
    """The X-PAYMENT header value for a sent, bound block."""
    body = {"x402Version": 1, "scheme": SCHEME, "network": NETWORK,
            "payload": {"orderId": order_id, "block": block_hash.upper()}}
    return base64.b64encode(json.dumps(body, separators=(",", ":")).encode()).decode()


def _decode_payment(header: str) -> dict | None:
    text = header.strip()
    try:
        raw = base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_" if ("-" in text or "_" in text) else None)
        data = json.loads(raw)
    except (binascii.Error, ValueError):
        return None
    if not isinstance(data, dict) or data.get("scheme") != SCHEME or data.get("network") != NETWORK:
        return None
    payload = data.get("payload")
    return payload if isinstance(payload, dict) else None


def payment(request: web.Request) -> Payment | None:
    """The payment nano_pay_middleware checked for this request, if any."""
    return request.get(PAYMENT_KEY)


def nano_pay_middleware(*, pay_to: str, price: str | Callable[[web.Request], str], verifier: Verifier,
                        claims: ClaimStore, paths: Sequence[str] = ("/",), description: str = ""):
    """Charge each request under ``paths`` in XNO.

    Without ``X-PAYMENT`` the response is 402 with x402-style requirements. With one,
    the send block is checked against your node and claimed once before the handler
    runs; ``payment(request)`` returns it. An unreachable node is a 503 and consumes nothing.
    """
    canonical = canonical_account(pay_to)
    if not canonical:
        raise ValueError("pay_to is not a valid Nano account")
    if not isinstance(verifier, Verifier):
        raise TypeError("verifier must be an aiohttp_nano_pay.Verifier")
    if claims is None:
        raise ValueError("a claim store is required")
    if not callable(price):
        raw_from_xno(price)
    prefixes = tuple(paths)

    def charged(path: str) -> bool:
        return any(path == p.rstrip("/") or path.startswith(p if p.endswith("/") else p + "/") for p in prefixes)

    @web.middleware
    async def middleware(request: web.Request,
                         handler: Callable[[web.Request], Awaitable[web.StreamResponse]]) -> web.StreamResponse:
        if not charged(request.path):
            return await handler(request)
        price_raw = raw_from_xno(price(request) if callable(price) else price)
        requirements = {
            "scheme": SCHEME, "network": NETWORK, "maxAmountRequired": str(price_raw),
            "resource": request.path, "description": description, "mimeType": "application/json",
            "payTo": canonical, "asset": ASSET, "maxTimeoutSeconds": 60, "extra": {"binding": BINDING},
        }

        def refuse(reason: str) -> web.Response:
            return web.json_response({"x402Version": 1, "accepts": [requirements], "error": reason}, status=402)

        header = request.headers.get("X-PAYMENT") or request.headers.get("PAYMENT-SIGNATURE")
        if not header:
            return refuse("payment required")
        payload = _decode_payment(header)
        if payload is None:
            return refuse("payment is not a nano:mainnet exact payment")
        try:
            paid = await verifier.check(payload.get("orderId"), payload.get("block"), canonical, price_raw)
        except PaymentRefused as exc:
            return refuse(str(exc))
        except NodeUnavailable:
            return web.json_response({"error": "payment check unavailable, retry with the same payment"}, status=503)
        if not await asyncio.to_thread(claims.claim, paid.block_hash, paid.order_id):
            return refuse("payment already used")
        request[PAYMENT_KEY] = paid
        response = await handler(request)
        if not response.prepared:
            response.headers["X-PAYMENT-RESPONSE"] = paid.block_hash
        return response

    return middleware
