from unittest.mock import Mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from db.models import Subscription
from db.session import Base
from schemas.subscriptions import HostedSubscriptionCreate, PlanCreate
from services import subscription_service


def test_mock_subscription_is_approved_and_replaces_the_previous_one(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    notified = Mock()
    monkeypatch.setattr(subscription_service, "notify_subscription", notified)
    gateway = Mock()
    service = subscription_service.SubscriptionService(
        db=db, mp_subscription=gateway, tenant="dotnote", back_url="http://panel.test", mock=True
    )
    plan = service.create_plan(PlanCreate(name="Sync", amount=4, currency="USD", metadata={"plan_code": "sync"}))
    data = HostedSubscriptionCreate(plan_id=plan.id, user_id="u1", payer_email="u1@example.com")

    first, url = service.start_hosted_subscription(data)
    second, _ = service.start_hosted_subscription(data)

    assert url == "http://panel.test"
    assert db.query(Subscription).get(first.id).status == "cancelled"
    assert second.status == "authorized"
    assert notified.call_count == 2
    assert gateway.method_calls == []
