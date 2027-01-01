"""Mercado Pago webhook ingestion with signature verification and audit log."""

import hashlib
import hmac
import json
import logging
from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy.exc import IntegrityError

from config.settings import settings
from db.models import BillingCycle, Payment, Plan, Subscription, WebhookEvent
from db.session import SessionLocal
from gateways.mercadopago.payment_service import MercadopagoPaymentService
from gateways.mercadopago.subscriptions_service import MercadopagoSubscriptionService
from gateways.polar.webhooks import verify_signature as verify_polar_signature
from services.payment_service import PaymentService
from services.subscription_service import SubscriptionService
from services.tenant_webhook import notify_payment, notify_subscription

router = APIRouter()
# Uvicorn configures this logger in production; using it makes rejected
# webhook reasons visible in container logs without exposing signatures.
logger = logging.getLogger("uvicorn.error")


def _signature_parts(value: str) -> dict[str, str]:
    # Mercado Pago sends a comma-separated header. Some proxies preserve the
    # optional space after the comma ("ts=..., v1=..."); stripping both sides
    # prevents a valid signature from being read as a missing `v1` field.
    parts: dict[str, str] = {}
    for part in value.split(","):
        if "=" not in part:
            continue
        key, item = part.split("=", 1)
        key, item = key.strip(), item.strip()
        if key and item:
            parts[key] = item
    return parts


def _validate_signature(request: Request, data_id: str) -> tuple[bool, str]:
    secret = settings.mercadopago_webhook_secret
    signature = request.headers.get("x-signature", "")
    request_id = request.headers.get("x-request-id", "")
    if not secret:
        return False, "webhook_secret_missing"
    if not signature:
        return False, "signature_missing"
    if not request_id:
        return False, "request_id_missing"
    if not data_id:
        return False, "resource_id_missing"
    parts = _signature_parts(signature)
    timestamp, received_hash = parts.get("ts"), parts.get("v1")
    if not timestamp or not received_hash:
        return False, "signature_parts_missing"
    manifest = f"id:{data_id.lower()};request-id:{request_id};ts:{timestamp};"
    expected = hmac.new(secret.encode(), manifest.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, received_hash), "signature_mismatch"


def _record_event(db, body: dict, topic: str, resource_id: str) -> WebhookEvent | None:
    event_id = str(body.get("id", ""))
    if not event_id:
        raise HTTPException(status_code=400, detail="missing_webhook_event_id")
    event = WebhookEvent(
        gateway="mercadopago", gateway_event_id=event_id, topic=topic,
        resource_id=resource_id, payload=json.dumps(body, separators=(",", ":")),
    )
    db.add(event)
    try:
        db.commit()
        db.refresh(event)
        return event
    except IntegrityError:
        db.rollback()
        existing = db.query(WebhookEvent).filter(WebhookEvent.gateway_event_id == event_id).first()
        return None if existing and existing.status == "processed" else existing


def _process_event(db, topic: str, resource_id: str) -> None:
    subscriptions = MercadopagoSubscriptionService(access_token=settings.mercadopago_access_token)
    if topic == "payment":
        payments = MercadopagoPaymentService(access_token=settings.mercadopago_access_token)
        result = payments.get_payment(resource_id)
        payment = PaymentService(db=db, mp_payment=payments, tenant=None).record_gateway_payment(result)
        subscription_service = SubscriptionService(db=db, mp_subscription=subscriptions)
        if result.get("preapproval_id"):
            subscription_service.sync_recurring_payment(result)
            sub = (
                db.query(Subscription)
                .filter(Subscription.gateway_subscription_id == str(result["preapproval_id"]))
                .first()
            )
            if sub:
                notify_subscription(sub, "subscription.renewal" if result.get("status") == "approved" else "subscription.payment_status")
        elif payment and payment.status == "approved":
            notify_payment(payment)
    elif topic == "subscription_preapproval":
        result = subscriptions.get_subscription(resource_id)
        sub = SubscriptionService(db=db, mp_subscription=subscriptions).sync_subscription_from_gateway(result)
        if sub:
            notify_subscription(sub, "subscription.updated")
    elif topic == "subscription_authorized_payment":
        result = subscriptions.get_authorized_payment(resource_id)
        subscription_service = SubscriptionService(db=db, mp_subscription=subscriptions)
        cycle = subscription_service.sync_authorized_payment(result)
        if cycle:
            sub = db.query(Subscription).filter(Subscription.id == cycle.subscription_id).first()
            if sub:
                notify_subscription(sub, "subscription.renewal" if result.get("status") == "approved" else "subscription.payment_status")


@router.post("/polar")
async def polar_webhook(request: Request):
    raw = await request.body()
    event_id = request.headers.get("webhook-id", "")
    timestamp = request.headers.get("webhook-timestamp", "")
    signature = request.headers.get("webhook-signature", "")
    if not verify_polar_signature(settings.polar_webhook_secret, event_id, timestamp, signature, raw):
        raise HTTPException(status_code=401, detail="invalid_webhook_signature")
    try:
        body = json.loads(raw)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="invalid_json")
    topic = body.get("type", "unknown")
    data = body.get("data") or {}
    db = SessionLocal()
    try:
        event = WebhookEvent(
            gateway="polar", gateway_event_id=event_id, topic=topic,
            resource_id=str(data.get("id", "")), payload=raw.decode("utf-8"),
        )
        db.add(event)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            prior = db.query(WebhookEvent).filter(WebhookEvent.gateway_event_id == event_id).first()
            if prior and prior.status == "processed":
                return {"ok": True, "duplicate": True}
            if not prior:
                raise
            event = prior
        try:
            metadata = data.get("metadata") or {}
            if topic.startswith("subscription."):
                polar_id = str(data.get("id", ""))
                sub = db.query(Subscription).filter(
                    Subscription.gateway == "polar",
                    Subscription.gateway_subscription_id == polar_id,
                ).first() if polar_id else None
                # Metadata is only an association mechanism before the first event
                # binds the provider ID. Never let a later event rebind another row.
                if sub is None and topic in ("subscription.created", "subscription.active"):
                    sub = db.query(Subscription).filter(
                        Subscription.tenant == metadata.get("tenant"),
                        Subscription.gateway == "polar",
                        Subscription.user_id == str(metadata.get("user_id", "")),
                        Subscription.plan_id == int(metadata.get("plan_id", 0) or 0),
                        Subscription.status == "pending",
                        Subscription.gateway_subscription_id.is_(None),
                    ).order_by(Subscription.created_at.desc()).first()
                if sub:
                    sub.gateway_subscription_id = str(data.get("id", sub.gateway_subscription_id or ""))
                    state = topic.rsplit(".", 1)[-1]
                    product_id = data.get("product_id") or (data.get("product") or {}).get("id")
                    if product_id:
                        updated_plan = db.query(Plan).filter(
                            Plan.tenant == sub.tenant, Plan.gateway == "polar",
                            Plan.gateway_plan_id == str(product_id),
                        ).first()
                        if updated_plan:
                            sub.plan_id = updated_plan.id
                    if state == "revoked":
                        sub.status = "cancelled"
                    elif state in ("created", "active", "cycled", "uncanceled", "resumed"):
                        sub.status = "authorized"
                    elif state == "past_due":
                        sub.status = "past_due"
                    sub.current_period_start = _parse_provider_datetime(data.get("current_period_start")) or sub.current_period_start
                    sub.current_period_end = _parse_provider_datetime(data.get("current_period_end")) or sub.current_period_end
                    sub.cancel_at_period_end = int(bool(data.get("cancel_at_period_end", sub.cancel_at_period_end)))
                    if state == "canceled":
                        sub.cancel_at_period_end = 1
                    if state == "uncanceled":
                        sub.cancel_at_period_end = 0
                    if state == "revoked":
                        sub.current_period_end = datetime.utcnow()
                    db.commit()
                    notify_subscription(sub, topic)
            elif topic == "order.paid":
                if data.get("billing_reason") == "purchase":
                    reference = (data.get("metadata") or {}).get("external_reference")
                    payment = db.query(Payment).filter(Payment.external_reference == reference, Payment.tenant == metadata.get("tenant")).first()
                    if payment:
                        payment.status = "approved"
                        payment.gateway_payment_id = str(data.get("id", ""))
                        db.commit()
                        notify_payment(payment)
                elif data.get("billing_reason") in ("subscription_create", "subscription_cycle"):
                    provider_sub_id = str(data.get("subscription_id") or (data.get("subscription") or {}).get("id") or "")
                    sub = db.query(Subscription).filter(
                        Subscription.gateway == "polar",
                        Subscription.gateway_subscription_id == provider_sub_id,
                    ).first() if provider_sub_id else None
                    if sub is None and metadata.get("user_id"):
                        sub = db.query(Subscription).filter(
                            Subscription.tenant == metadata.get("tenant"),
                            Subscription.gateway == "polar",
                            Subscription.user_id == str(metadata.get("user_id")),
                            Subscription.plan_id == int(metadata.get("plan_id", 0) or 0),
                            Subscription.status.in_(("pending", "authorized", "active")),
                        ).order_by(Subscription.created_at.desc()).first()
                    if sub:
                        if provider_sub_id and not sub.gateway_subscription_id:
                            sub.gateway_subscription_id = provider_sub_id
                        if sub.status == "pending":
                            sub.status = "authorized"
                        cycle = db.query(BillingCycle).filter(
                            BillingCycle.subscription_id == sub.id,
                            BillingCycle.status.in_(("pending", "scheduled")),
                        ).order_by(BillingCycle.period_start.asc()).first()
                        if cycle:
                            cycle.status = "approved"
                            cycle.gateway_payment_id = str(data.get("id", ""))
                            db.commit()
                        elif sub.current_period_start and sub.current_period_end:
                            cycle = db.query(BillingCycle).filter(
                                BillingCycle.subscription_id == sub.id,
                                BillingCycle.period_start == sub.current_period_start,
                            ).first()
                            charged = Decimal(str(data.get("amount", "0"))) / Decimal("100")
                            if cycle:
                                cycle.status = "approved"
                                cycle.gateway_payment_id = str(data.get("id", ""))
                                cycle.amount = charged
                                cycle.unit_amount = charged
                            else:
                                cycle = BillingCycle(
                                    subscription_id=sub.id,
                                    period_start=sub.current_period_start,
                                    period_end=sub.current_period_end,
                                    quantity=1,
                                    unit_amount=charged,
                                    minimum_amount=Decimal("0"),
                                    amount=charged,
                                    currency=str(data.get("currency", sub.plan.currency or "USD")).upper(),
                                    status="approved",
                                    gateway_payment_id=str(data.get("id", "")),
                                )
                            db.add(cycle)
                            db.commit()
                        notify_subscription(sub, "subscription.renewal")
            event.status = "processed"
            event.processed_at = datetime.utcnow()
            db.commit()
            return {"ok": True}
        except Exception:
            db.rollback()
            raise HTTPException(status_code=503, detail="webhook_processing_failed")
    finally:
        db.close()


def _parse_provider_datetime(value):
    if not value:
        return None
    from datetime import datetime
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)


@router.post("/mercadopago")
async def mercadopago_webhook(request: Request):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid_json")
    topic = body.get("type") or body.get("topic")
    data = body.get("data") or {}
    resource_id = str(request.query_params.get("data.id") or (data.get("id") if isinstance(data, dict) else "") or "")
    if not topic or not resource_id:
        raise HTTPException(status_code=400, detail="missing_webhook_resource")
    valid_signature, rejection_reason = _validate_signature(request, resource_id)
    if not valid_signature:
        # Keep enough context to diagnose configuration/header formatting
        # without logging signature material, tokens or the full payload.
        logger.warning(
            "Mercado Pago webhook signature rejected topic=%s resource=%s reason=%s",
            topic,
            resource_id,
            rejection_reason,
        )
        raise HTTPException(status_code=401, detail="invalid_webhook_signature")

    db = SessionLocal()
    try:
        event = _record_event(db, body, topic, resource_id)
        if event is None:
            return {"ok": True, "duplicate": True}
        try:
            _process_event(db, topic, resource_id)
        except Exception:
            # Mercado Pago retries a 503 for days, so a failure that leaves no
            # trace is a loop nobody can diagnose. The traceback carries no
            # signature material, tokens or card data.
            logger.exception(
                "Mercado Pago webhook processing failed topic=%s resource=%s",
                topic,
                resource_id,
            )
            event.status = "failed"
            db.commit()
            raise HTTPException(status_code=503, detail="webhook_processing_failed")
        event.status = "processed"
        event.processed_at = datetime.utcnow()
        db.commit()
        return {"ok": True}
    finally:
        db.close()
