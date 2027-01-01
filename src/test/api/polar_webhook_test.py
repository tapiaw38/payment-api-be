import base64
import hashlib
import hmac
import json
import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from config.settings import settings
from db.models import Payment
from db.session import Base
from services import tenant_webhook
from test.conftest import client


def test_signed_polar_purchase_approves_payment_and_notifies_product(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr("api.v1.routers.webhooks.SessionLocal", factory)
    db = factory()
    payment = Payment(tenant="dotnote", gateway="polar", amount=Decimal("5"), currency="USD",
                      status="pending", user_id="u1", external_reference="topup:abc:5")
    db.add(payment)
    db.commit()
    payment_id = payment.id
    db.close()
    monkeypatch.setattr(settings, "polar_webhook_secret", "polar-test-secret")
    monkeypatch.setattr(settings, "tenant_webhooks", "dotnote:https://core.test/payment")
    monkeypatch.setattr(settings, "tenant_webhook_secret", "tenant-test-secret")
    outgoing = Mock(return_value=SimpleNamespace(status_code=204))
    monkeypatch.setattr(tenant_webhook.requests, "post", outgoing)

    event_id, timestamp = "polar-event-1", str(int(time.time()))
    body = json.dumps({"type": "order.paid", "data": {
        "id": "order-1", "billing_reason": "purchase",
        "metadata": {"tenant": "dotnote", "external_reference": "topup:abc:5"},
    }}, separators=(",", ":")).encode()
    signature = base64.b64encode(hmac.new(
        b"polar-test-secret", f"{event_id}.{timestamp}.".encode() + body, hashlib.sha256
    ).digest()).decode()
    response = client.post("/api/v1/webhooks/polar", content=body, headers={
        "webhook-id": event_id, "webhook-timestamp": timestamp,
        "webhook-signature": f"v1,{signature}",
    })
    try:
        assert response.status_code == 200, response.text
        replay = client.post("/api/v1/webhooks/polar", content=body, headers={
            "webhook-id": event_id, "webhook-timestamp": timestamp,
            "webhook-signature": f"v1,{signature}",
        })
        assert replay.status_code == 200 and replay.json().get("duplicate") is True
        assert outgoing.call_count == 1
        notice = json.loads(outgoing.call_args.kwargs["data"])
        assert notice["payment_id"] == payment_id and notice["status"] == "approved"
        verify_db = factory()
        try:
            assert verify_db.query(Payment).filter_by(id=payment_id).one().status == "approved"
        finally:
            verify_db.close()
    finally:
        engine.dispose()
