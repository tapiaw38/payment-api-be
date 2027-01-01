import base64
import hashlib
import hmac
import json
import time
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from config.settings import settings
from db.models import BillingCycle, Plan, Subscription
from db.session import Base
from services import tenant_webhook
from test.conftest import client


@pytest.mark.parametrize("topic,expected_status,expected_cancel", [
    ("subscription.created", "authorized", 0),
    ("subscription.active", "authorized", 0),
    ("subscription.updated", "authorized", 1),
    ("subscription.canceled", "authorized", 1),
    ("subscription.uncanceled", "authorized", 0),
    ("subscription.revoked", "cancelled", 0),
])
def test_signed_polar_subscription_events_are_applied_once(
    monkeypatch, topic, expected_status, expected_cancel
):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr("api.v1.routers.webhooks.SessionLocal", factory)
    monkeypatch.setattr(settings, "polar_webhook_secret", "whsec_" + base64.b64encode(b"polar-key").decode())
    db = factory()
    old_plan = Plan(tenant="dotnote", name="Old", amount=4, currency="USD", interval="month",
                    gateway="polar", gateway_plan_id="prod-old", plan_metadata={"plan_code": "old"})
    new_plan = Plan(tenant="dotnote", name="New", amount=7, currency="USD", interval="month",
                    gateway="polar", gateway_plan_id="prod-new", plan_metadata={"plan_code": "new"})
    db.add_all([old_plan, new_plan])
    db.flush()
    provider_id = "polar-sub-1"
    sub = Subscription(tenant="dotnote", plan_id=old_plan.id, user_id="u1", gateway="polar",
                       gateway_subscription_id=None if topic == "subscription.created" else provider_id,
                       status=("pending" if topic in ("subscription.created", "subscription.active") else
                               "cancelled" if topic == "subscription.revoked" else "authorized"),
                       current_period_start=datetime(2027, 1, 1), current_period_end=datetime(2027, 2, 1))
    db.add(sub)
    db.flush()
    newer = None
    if topic == "subscription.revoked":
        newer = Subscription(tenant="dotnote", plan_id=old_plan.id, user_id="u1", gateway="polar",
                             gateway_subscription_id="polar-sub-new", status="pending",
                             current_period_start=datetime(2027, 1, 1), current_period_end=datetime(2027, 4, 1))
        db.add(newer)
        db.flush()
    db.commit()
    sub_id, newer_id, old_plan_id, new_plan_id = sub.id, newer.id if newer else None, old_plan.id, new_plan.id
    db.close()
    data = {
        "id": provider_id,
        "metadata": {"tenant": "dotnote", "user_id": "u1", "plan_id": old_plan_id},
        "current_period_start": "2027-02-01T00:00:00Z",
        "current_period_end": "2027-03-01T00:00:00Z",
    }
    if topic == "subscription.updated":
        data["product_id"] = "prod-new"
        data["cancel_at_period_end"] = True
    event_id, timestamp = f"event-{topic}", str(int(time.time()))
    raw = json.dumps({"type": topic, "data": data}, separators=(",", ":")).encode()
    secret = base64.b64decode(settings.polar_webhook_secret.removeprefix("whsec_"))
    digest = base64.b64encode(hmac.new(secret, f"{event_id}.{timestamp}.".encode() + raw, hashlib.sha256).digest()).decode()
    headers = {"webhook-id": event_id, "webhook-timestamp": timestamp, "webhook-signature": f"v1,{digest}"}
    try:
        response = client.post("/api/v1/webhooks/polar", content=raw, headers=headers)
        assert response.status_code == 200, response.text
        duplicate = client.post("/api/v1/webhooks/polar", content=raw, headers=headers)
        assert duplicate.status_code == 200 and duplicate.json().get("duplicate")
        verify = factory()
        try:
            saved = verify.query(Subscription).filter_by(id=sub_id).one()
            assert saved.gateway_subscription_id == provider_id
            assert saved.status == expected_status
            assert saved.cancel_at_period_end == expected_cancel
            if topic == "subscription.updated":
                assert saved.plan_id == new_plan_id
                assert saved.current_period_start == datetime(2027, 2, 1)
            if topic == "subscription.revoked":
                assert saved.current_period_end <= datetime.utcnow()
            if newer_id:
                newer_saved = verify.query(Subscription).filter_by(id=newer_id).one()
                assert newer_saved.status == "pending"
        finally:
            verify.close()
    finally:
        engine.dispose()


def test_signed_order_paid_subscription_records_period_charge(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr("api.v1.routers.webhooks.SessionLocal", factory)
    monkeypatch.setattr(settings, "polar_webhook_secret", "polar-secret")
    monkeypatch.setattr(settings, "tenant_webhooks", "")
    monkeypatch.setattr(tenant_webhook.requests, "post", Mock())
    db = factory()
    start, end = datetime(2027, 2, 1), datetime(2027, 3, 1)
    plan = Plan(tenant="dotnote", name="Plan", amount=5, currency="USD", interval="month",
                gateway="polar", gateway_plan_id="prod", plan_metadata={"plan_code": "sync"})
    db.add(plan)
    db.flush()
    sub = Subscription(tenant="dotnote", plan_id=plan.id, user_id="u1", gateway="polar",
                       gateway_subscription_id="polar-sub", status="authorized",
                       current_period_start=start, current_period_end=end)
    db.add(sub)
    db.flush()
    cycle = BillingCycle(subscription_id=sub.id, period_start=start, period_end=end, quantity=1,
                         unit_amount=Decimal("5"), minimum_amount=Decimal("0"), amount=Decimal("5"),
                         currency="USD", status="pending")
    db.add(cycle)
    db.flush()
    cycle_id = cycle.id
    db.commit()
    db.close()
    event_id, timestamp = "order-subscription", str(int(time.time()))
    body = json.dumps({"type": "order.paid", "data": {
        "id": "order-renewal", "billing_reason": "subscription_cycle", "subscription_id": "polar-sub",
        "amount": 500, "currency": "usd",
    }}, separators=(",", ":")).encode()
    digest = base64.b64encode(hmac.new(
        b"polar-secret", f"{event_id}.{timestamp}.".encode() + body, hashlib.sha256
    ).digest()).decode()
    try:
        response = client.post("/api/v1/webhooks/polar", content=body, headers={
            "webhook-id": event_id, "webhook-timestamp": timestamp, "webhook-signature": f"v1,{digest}",
        })
        assert response.status_code == 200, response.text
        verify = factory()
        try:
            saved = verify.query(BillingCycle).filter_by(id=cycle_id).one()
            assert saved.status == "approved" and saved.gateway_payment_id == "order-renewal"
        finally:
            verify.close()
    finally:
        engine.dispose()


def test_polar_invalid_signature_is_401(monkeypatch):
    monkeypatch.setattr(settings, "polar_webhook_secret", "polar-secret")
    response = client.post("/api/v1/webhooks/polar", content=b'{"type":"unknown","data":{}}', headers={
        "webhook-id": "bad", "webhook-timestamp": str(int(time.time())), "webhook-signature": "v1,invalid",
    })
    assert response.status_code == 401
