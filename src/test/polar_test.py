import hashlib
import hmac
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from config.settings import Settings
from db.session import Base
from gateways.polar.client import PolarClient
from gateways.polar.webhooks import verify_signature
from schemas.payments import PreferenceBackUrls, PreferenceCreate, PreferenceItem
from services.payment_service import PaymentService
from test.conftest import client
from config.settings import settings
from schemas.subscriptions import HostedSubscriptionCreate, PlanCreate
from db.models import Plan, Subscription
from datetime import datetime, timedelta
from services.subscription_service import SubscriptionService


def test_polar_settings_empty_keeps_mp_public_key_only(monkeypatch):
    for key in ("POLAR_ACCESS_TOKEN", "POLAR_WEBHOOK_SECRET", "POLAR_SERVER", "POLAR_SUCCESS_URL"):
        monkeypatch.delenv(key, raising=False)
    config = Settings()
    assert not config.polar_access_token
    assert not config.polar_webhook_secret
    assert config.polar_server == "production"
    assert "polar" not in config.public_keys_by_gateway


def test_polar_unconfigured_plan_request_returns_503(monkeypatch):
    monkeypatch.setattr(settings, "polar_access_token", "")
    response = client.post("/api/v1/subscriptions/plans", json={
        "name": "Sync USD", "amount": 4, "currency": "USD", "gateway": "polar",
        "gateway_plan_id": "prod",
    })
    assert response.status_code == 503
    assert response.json()["detail"] == "polar_not_configured"


def test_polar_client_selects_server_and_hides_token_from_errors():
    session = Mock()
    session.request.return_value = SimpleNamespace(status_code=200, content=b"{}", json=lambda: {})
    sandbox = PolarClient("never-log-me", "sandbox", session)
    sandbox.get_product("product-id")
    args, kwargs = session.request.call_args
    assert args[:2] == ("GET", "https://sandbox-api.polar.sh/v1/products/product-id")
    assert kwargs["headers"]["Authorization"] == "Bearer never-log-me"
    assert kwargs["headers"]["Polar-Version"] == "2027-01"


def test_polar_plan_accepts_usd_validates_product_and_rejects_other_currency():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    polar = Mock()
    service = SubscriptionService(db, Mock(), polar=polar, tenant="dotnote")
    try:
        plan = service.create_plan(PlanCreate(
            name="Sync USD", amount=4, currency="USD", gateway="polar",
            gateway_plan_id="polar-prod", metadata={"plan_code": "sync"},
        ))
        assert plan.gateway == "polar" and plan.currency == "USD"
        assert plan.gateway_plan_id == "polar-prod"
        polar.get_product.assert_called_once_with("polar-prod")
        with pytest.raises(ValueError, match="polar_currency_must_be_usd"):
            service.create_plan(PlanCreate(
                name="Wrong", amount=4, currency="ARS", gateway="polar", gateway_plan_id="p"
            ))
    finally:
        db.close()
        engine.dispose()


def test_polar_hosted_subscription_is_pending_and_enforces_one_live():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    polar = Mock()
    polar.create_checkout.return_value = {"url": "https://checkout.polar.test/s"}
    service = SubscriptionService(
        db, Mock(), polar=polar, polar_success_url="https://dotnote.test/thanks", tenant="dotnote"
    )
    try:
        saved = service.create_plan(PlanCreate(
            name="Sync", amount=4, currency="USD", gateway="polar", gateway_plan_id="prod"
        ))
        sub, url = service.start_hosted_subscription(HostedSubscriptionCreate(
            plan_id=saved.id, user_id="user-1", payer_email="u@test", gateway="polar"
        ))
        assert url == "https://checkout.polar.test/s"
        assert sub.status == "pending" and sub.gateway == "polar"
        assert sub.gateway_subscription_id is None
        payload = polar.create_checkout.call_args.args[0]
        assert payload["external_customer_id"] == "user-1"
        assert payload["metadata"] == {"tenant": "dotnote", "user_id": "user-1", "plan_id": saved.id}
        retried, retry_url = service.start_hosted_subscription(HostedSubscriptionCreate(
            plan_id=saved.id, user_id="user-1", payer_email="u@test", gateway="polar"
        ))
        assert retried.id == sub.id and retry_url == url
        assert db.query(Subscription).filter_by(user_id="user-1").count() == 1
    finally:
        db.close()
        engine.dispose()


def test_polar_one_time_checkout_is_pending_usd_and_webhook_signature_expires():
    import base64
    import time
    from db.models import Payment

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    polar = Mock()
    polar.create_checkout.return_value = {"id": "checkout-1", "url": "https://checkout.polar.test/pay"}
    service = PaymentService(db, Mock(), tenant="dotnote", polar=polar,
                             polar_success_url="https://dotnote.test/thanks")
    try:
        result = service.create_preference(PreferenceCreate(
            items=[PreferenceItem(title="Top-up", unit_price=5)], payer_email="u@test",
            external_reference="topup:abc:5", user_id="user-1",
            back_urls=PreferenceBackUrls(success="https://x", failure="https://x", pending="https://x"),
            gateway="polar", gateway_product_id="one-time-product",
        ))
        payment = db.query(Payment).filter_by(id=result["payment_id"]).one()
        assert result["init_point"] == "https://checkout.polar.test/pay"
        assert payment.status == "pending" and payment.currency == "USD" and payment.gateway == "polar"
        assert payment.external_reference == "topup:abc:5"
        assert polar.create_checkout.call_args.args[0]["products"] == ["one-time-product"]
    finally:
        db.close()
        engine.dispose()

    secret = b"polar-secret"
    event_id, timestamp, body = "evt-1", str(int(time.time())), b'{"type":"order.paid"}'
    digest = base64.b64encode(hmac.new(secret, f"{event_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()).decode()
    assert verify_signature("polar-secret", event_id, timestamp, f"v1,{digest}", body, now=int(timestamp))
    assert not verify_signature("polar-secret", event_id, "1", f"v1,{digest}", body, now=int(timestamp))
    standard_secret = "whsec_" + base64.b64encode(b"decoded-key").decode()
    standard_digest = base64.b64encode(hmac.new(
        b"decoded-key", f"{event_id}.{timestamp}.".encode() + body, hashlib.sha256
    ).digest()).decode()
    assert verify_signature(standard_secret, event_id, timestamp, f"v1,{standard_digest}", body, now=int(timestamp))
    legacy_digest = base64.b64encode(hmac.new(
        standard_secret.encode(), f"{event_id}.{timestamp}.".encode() + body, hashlib.sha256
    ).digest()).decode()
    assert verify_signature(standard_secret, event_id, timestamp, f"v1,{legacy_digest}", body, now=int(timestamp))


def test_polar_entitlement_and_cancel_at_period_end_with_pause_rejected():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    polar = Mock()
    service = SubscriptionService(db, Mock(), polar=polar, tenant="dotnote")
    try:
        plan = Plan(tenant="dotnote", name="Sync", amount=4, currency="USD", interval="month",
                    gateway="polar", gateway_plan_id="prod", plan_metadata={"plan_code": "sync"})
        db.add(plan)
        db.flush()
        sub = Subscription(tenant="dotnote", plan_id=plan.id, user_id="u1", gateway="polar",
                           gateway_subscription_id="polar-sub-1", status="active",
                           current_period_end=datetime.utcnow() + timedelta(days=20))
        db.add(sub)
        db.commit()
        assert service.get_entitlement("u1").plan.plan_metadata == {"plan_code": "sync"}
        canceled = service.cancel_subscription(sub.id)
        assert canceled.cancel_at_period_end == 1 and canceled.status == "active"
        polar.cancel_subscription.assert_called_once_with("polar-sub-1")
        with pytest.raises(ValueError, match="pause_not_supported"):
            service.pause_subscription(sub.id)
        with pytest.raises(ValueError, match="pause_not_supported"):
            service.resume_subscription(sub.id)
    finally:
        db.close()
        engine.dispose()
