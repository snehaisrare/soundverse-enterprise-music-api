import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.models import WebhookEndpoint, WebhookDelivery
from app.security import validate_webhook_url

RETRY_DELAYS_SEC = [5, 15, 60, 300, 900]

def sign_webhook_payload(secret: str, timestamp: int, raw_body: str) -> str:
    signed_content = f"{timestamp}.{raw_body}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), signed_content, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"

def verify_webhook_signature(secret: str, header_sig: str, raw_body: str, tolerance_sec: int = 300) -> bool:
    try:
        parts = dict(item.split("=", 1) for item in header_sig.split(","))
        ts = int(parts["t"])
        sig = parts["v1"]
    except Exception:
        return False
    if abs(int(time.time()) - ts) > tolerance_sec:
        return False
    expected_full = sign_webhook_payload(secret, ts, raw_body)
    expected_sig = expected_full.split("v1=", 1)[1]
    return hmac.compare_digest(expected_sig, sig)

async def enqueue_webhook_event(db: AsyncSession, account_id: str, event_type: str, data: dict) -> None:
    res = await db.execute(select(WebhookEndpoint).where(WebhookEndpoint.account_id == account_id))
    endpoints = res.scalars().all()
    for ep in endpoints:
        if event_type in (ep.events or []):
            delivery = WebhookDelivery(
                endpoint_id=ep.id,
                account_id=account_id,
                event_type=event_type,
                payload={
                    "type": event_type,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "data": data,
                },
                status="pending",
                attempts=0,
                next_attempt_at=datetime.now(timezone.utc),
            )
            db.add(delivery)
    await db.commit()

async def process_pending_webhooks(db: AsyncSession, allow_local_in_tests: bool = False) -> None:
    now = datetime.now(timezone.utc)
    res = await db.execute(
        select(WebhookDelivery).where(
            WebhookDelivery.status == "pending",
            WebhookDelivery.next_attempt_at <= now,
        ).limit(20)
    )
    deliveries = res.scalars().all()
    if not deliveries:
        return

    async with httpx.AsyncClient(timeout=10.0) as client:
        for delivery in deliveries:
            ep_res = await db.execute(select(WebhookEndpoint).where(WebhookEndpoint.id == delivery.endpoint_id))
            ep = ep_res.scalar_one_or_none()
            if not ep:
                delivery.status = "failed"
                delivery.last_error = "Endpoint deleted"
                continue

            try:
                if not allow_local_in_tests:
                    validate_webhook_url(ep.url)
                raw_body = json.dumps(delivery.payload)
                ts = int(time.time())
                sig_header = sign_webhook_payload(ep.secret, ts, raw_body)

                resp = await client.post(
                    ep.url,
                    content=raw_body,
                    headers={
                        "Content-Type": "application/json",
                        "X-Soundverse-Event": delivery.event_type,
                        "X-Soundverse-Delivery": delivery.id,
                        "X-Soundverse-Signature": sig_header,
                    },
                )
                if 200 <= resp.status_code < 300:
                    delivery.status = "delivered"
                    delivery.attempts += 1
                    delivery.last_error = None
                else:
                    raise RuntimeError(f"HTTP {resp.status_code}")
            except Exception as exc:
                delivery.attempts += 1
                delivery.last_error = str(exc)
                if delivery.attempts >= len(RETRY_DELAYS_SEC):
                    delivery.status = "failed"
                else:
                    delay = RETRY_DELAYS_SEC[delivery.attempts - 1]
                    delivery.next_attempt_at = now + timedelta(seconds=delay)
    await db.commit()