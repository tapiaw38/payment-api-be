import hashlib
import hmac
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

from services import tenant_webhook


def test_signed_notification_and_retry(monkeypatch):
    monkeypatch.setattr(tenant_webhook.settings, "tenant_webhooks", "dotnote:https://core.test/payment")
    monkeypatch.setattr(tenant_webhook.settings, "tenant_webhook_secret", "test-secret")
    post = Mock(side_effect=[SimpleNamespace(status_code=500), SimpleNamespace(status_code=204)])
    monkeypatch.setattr(tenant_webhook.requests, "post", post)
    monkeypatch.setattr(tenant_webhook.time, "sleep", lambda _: None)

    plan = SimpleNamespace(plan_metadata={"plan_code": "cloud"})
    sub = SimpleNamespace(
        tenant="dotnote", user_id="u-1", gateway="mercadopago", id=12, plan_id=7,
        status="authorized", current_period_end=datetime(2026, 4, 1),
        current_period_start=datetime(2026, 3, 1), plan=plan,
    )
    tenant_webhook.notify_subscription(sub, "subscription.updated")

    call = post.call_args
    body = call.kwargs["data"]
    expected = hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()
    assert call.kwargs["headers"]["X-Payments-Signature"] == expected
    payload = json.loads(body)
    assert payload["tenant"] == "dotnote"
    assert payload["subscription_id"] == 12
    assert payload["current_period_start"] == "2026-03-01T00:00:00Z"
    assert payload["access_until"] == "2026-04-01T00:00:00Z"
    assert payload["occurred_at"]
    assert payload["metadata"] == {"plan_code": "cloud"}
    assert post.call_count == 2


def test_cancel_at_period_end_notice_uses_cancelled_status(monkeypatch):
    monkeypatch.setattr(tenant_webhook.settings, "tenant_webhooks", "dotnote:https://core.test/payment")
    monkeypatch.setattr(tenant_webhook.settings, "tenant_webhook_secret", "test-secret")
    post = Mock(return_value=SimpleNamespace(status_code=204))
    monkeypatch.setattr(tenant_webhook.requests, "post", post)
    sub = SimpleNamespace(
        tenant="dotnote", user_id="u-1", gateway="polar", id=3, plan_id=2,
        status="authorized", cancel_at_period_end=1, current_period_end=datetime(2027, 4, 1),
        current_period_start=datetime(2027, 3, 1), plan=SimpleNamespace(plan_metadata={}),
    )
    tenant_webhook.notify_subscription(sub, "subscription.canceled")
    payload = json.loads(post.call_args.kwargs["data"])
    assert payload["status"] == "cancelled"


def test_url_without_secret_logs_warning(monkeypatch, caplog):
    monkeypatch.setattr(tenant_webhook.settings, "tenant_webhooks", "dotnote:https://core.test/payment")
    monkeypatch.setattr(tenant_webhook.settings, "tenant_webhook_secret", "")
    assert not tenant_webhook._deliver("dotnote", {"tenant": "dotnote"})
    assert "secret missing" in caplog.text


def test_unapproved_payment_is_not_notified(monkeypatch):
    post = Mock()
    monkeypatch.setattr(tenant_webhook.requests, "post", post)
    tenant_webhook.notify_payment(SimpleNamespace(status="pending"))
    post.assert_not_called()
