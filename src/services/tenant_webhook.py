"""Signed notifications to the calling product after gateway state changes."""
import hashlib
import hmac
import json
import logging
import time
from datetime import datetime, timezone

import requests

from config.settings import settings
from db.models import Payment, Subscription

logger = logging.getLogger(__name__)


def tenant_webhook_url(tenant: str) -> str | None:
    for entry in settings.tenant_webhooks.split(","):
        name, separator, url = entry.strip().partition(":")
        if separator and name.strip() == tenant and url.strip().startswith(("http://", "https://")):
            return url.strip()
    return None


def _deliver(tenant: str, payload: dict) -> bool:
    url, secret = tenant_webhook_url(tenant), settings.tenant_webhook_secret
    if not url:
        return True
    if not secret:
        logger.warning("tenant payment notification disabled: secret missing tenant=%s", tenant)
        return False
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    for attempt in range(3):
        try:
            response = requests.post(
                url, data=body, headers={"Content-Type": "application/json", "X-Payments-Signature": signature}, timeout=5
            )
            if 200 <= response.status_code < 300:
                return True
        except requests.RequestException:
            pass
        if attempt < 2:
            time.sleep(0.1 * (2 ** attempt))
    logger.warning("tenant payment notification failed tenant=%s", tenant)
    return False


def _utc_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat().replace("+00:00", "Z")


def notify_subscription(sub: Subscription, event: str) -> None:
    plan = sub.plan
    delivered = _deliver(sub.tenant, {
        "event": event, "tenant": sub.tenant, "user_id": sub.user_id,
        "gateway": sub.gateway, "subscription_id": sub.id, "plan_id": sub.plan_id,
        "status": "cancelled" if getattr(sub, "cancel_at_period_end", 0) else sub.status,
        "access_until": _utc_iso(sub.current_period_end),
        "current_period_start": _utc_iso(sub.current_period_start),
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "external_reference": str(sub.id), "metadata": plan.plan_metadata or {},
    })
    if not delivered:
        raise RuntimeError("tenant_notification_failed")


def notify_payment(payment: Payment) -> None:
    if payment.status != "approved":
        return
    delivered = _deliver(payment.tenant, {
        "event": "payment.approved", "tenant": payment.tenant, "user_id": payment.user_id,
        "gateway": payment.gateway, "payment_id": payment.id, "plan_id": None,
        "status": payment.status, "access_until": None, "current_period_start": None,
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "external_reference": payment.external_reference, "metadata": {},
    })
    if not delivered:
        raise RuntimeError("tenant_notification_failed")
