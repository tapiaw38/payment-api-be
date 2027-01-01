import hashlib
import hmac
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from config.settings import settings
from db.session import Base
from services import tenant_webhook
from test.conftest import client


def test_signed_mercadopago_webhook_delivers_signed_tenant_notice_with_retry(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    db_factory = sessionmaker(bind=engine)
    monkeypatch.setattr("api.v1.routers.webhooks.SessionLocal", db_factory)
    monkeypatch.setattr(settings, "mercadopago_webhook_secret", "mp-test-secret")
    monkeypatch.setattr(settings, "tenant_webhooks", "dotnote:https://core.test/payment")
    monkeypatch.setattr(settings, "tenant_webhook_secret", "tenant-test-secret")
    monkeypatch.setattr(
        "api.v1.routers.webhooks._process_event",
        lambda db, topic, resource_id: tenant_webhook.notify_subscription(
            SimpleNamespace(
                tenant="dotnote", user_id="user-1", gateway="mercadopago", id=9,
                plan_id=3, status="authorized", current_period_end=datetime(2026, 4, 1),
                current_period_start=datetime(2026, 3, 1),
                plan=SimpleNamespace(plan_metadata={"plan_code": "cloud"}),
            ),
            "subscription.updated",
        ),
    )
    outgoing = Mock(side_effect=[SimpleNamespace(status_code=500), SimpleNamespace(status_code=204)])
    monkeypatch.setattr(tenant_webhook.requests, "post", outgoing)
    monkeypatch.setattr(tenant_webhook.time, "sleep", lambda _: None)

    data_id, request_id, timestamp = "sub-9", "request-9", "1704908010"
    manifest = f"id:{data_id};request-id:{request_id};ts:{timestamp};"
    digest = hmac.new(b"mp-test-secret", manifest.encode(), hashlib.sha256).hexdigest()
    response = client.post(
        "/api/v1/webhooks/mercadopago?data.id=sub-9",
        json={"id": "mp-event-9", "type": "subscription_preapproval", "data": {"id": data_id}},
        headers={"x-request-id": request_id, "x-signature": f"ts={timestamp},v1={digest}"},
    )
    try:
        assert response.status_code == 200, response.text
        assert outgoing.call_count == 2
        notice_call = outgoing.call_args
        body = notice_call.kwargs["data"]
        expected = hmac.new(b"tenant-test-secret", body, hashlib.sha256).hexdigest()
        assert notice_call.kwargs["headers"]["X-Payments-Signature"] == expected
        notice = json.loads(body)
        assert notice["tenant"] == "dotnote"
        assert notice["current_period_start"] == "2026-03-01T00:00:00Z"
    finally:
        engine.dispose()
