from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel
from pydantic.utils import GetterDict


class PlanGetter(GetterDict):
    """Reads the plan's metadata, which the ORM cannot call `metadata`.

    SQLAlchemy's declarative base already owns that attribute name, so the
    column is mapped to `plan_metadata` in Python. Callers should not have to
    know that, so the API keeps the conventional name.
    """

    def get(self, key: str, default: object = None) -> object:
        if key == "metadata":
            return getattr(self._obj, "plan_metadata", None) or {}
        return super().get(key, default)


class PlanCreate(BaseModel):
    name: str
    description: str | None = None
    amount: float
    currency: str = "ARS"
    interval: str = "month"
    interval_count: int = 1
    # Whatever the calling product needs to remember about this plan. Stored
    # and returned untouched; nothing here is ever read by this service.
    metadata: dict[str, Any] = {}
    gateway: str = "mercadopago"
    gateway_plan_id: str | None = None


class PlanUpdate(BaseModel):
    """Every field optional: a caller edits what it names and nothing else."""

    name: str | None = None
    description: str | None = None
    amount: float | None = None
    currency: str | None = None
    metadata: dict[str, Any] | None = None
    active: bool | None = None


class PlanResponse(BaseModel):
    id: int
    name: str
    description: str | None
    amount: float
    currency: str
    gateway: str | None = "mercadopago"
    interval: str
    interval_count: int
    gateway_plan_id: str | None
    metadata: dict[str, Any] = {}
    active: int
    created_at: datetime

    class Config:
        orm_mode = True
        getter_dict = PlanGetter


class SubscriptionCreate(BaseModel):
    plan_id: int
    user_id: str
    payer_email: str
    card_token_id: str
    # Deprecated input retained for API compatibility. The service always uses
    # MP_SUBSCRIPTION_WEBHOOK_URL from trusted configuration.
    notification_url: str | None = None


class PlanChangeCreate(BaseModel):
    """Moving an existing subscription to another plan.

    The card is needed only for the prorated difference; the agreement itself
    keeps charging whatever it already had on file.
    """

    plan_id: int
    user_id: str
    payer_email: str
    # Both optional: somebody paying from their Mercado Pago balance has no
    # card to give, and the agreement already knows how to charge them. Without
    # a card the difference is not taken now — the new price starts at renewal.
    card_token_id: str | None = None
    # Mercado Pago will not take a one-off payment without it, and the token
    # does not carry it — the browser resolves it from the card's first digits.
    payment_method_id: str | None = None


class PlanChangeResponse(BaseModel):
    subscription_id: int
    plan_id: int
    status: str
    # What was taken now for the rest of the current period. Zero when moving
    # down: the cheaper price simply starts at renewal.
    charged: float


class HostedSubscriptionCreate(BaseModel):
    """Subscribing without handing us a card.

    The payer authorises at Mercado Pago, where they can choose their account
    balance, so there is no card token to send.
    """

    plan_id: int
    user_id: str
    payer_email: str
    gateway: str = "mercadopago"


class HostedSubscriptionResponse(BaseModel):
    subscription_id: int
    status: str
    # Where the payer has to be sent. Nothing is charged before they get there.
    init_point: str


class SubscriptionResponse(BaseModel):
    id: int
    plan_id: int
    user_id: str
    gateway_subscription_id: str | None
    status: str
    current_period_start: datetime | None
    current_period_end: datetime | None
    cancel_at_period_end: int
    next_payment_at: datetime | None = None
    created_at: datetime

    class Config:
        orm_mode = True


class BillingCycleCreate(BaseModel):
    period_start: datetime
    period_end: datetime
    quantity: int
    unit_amount: Decimal
    minimum_amount: Decimal = Decimal("0")


class BillingCycleResponse(BaseModel):
    id: int
    subscription_id: int
    period_start: datetime
    period_end: datetime
    quantity: int
    unit_amount: Decimal
    minimum_amount: Decimal
    amount: Decimal
    currency: str
    status: str
    gateway_authorized_payment_id: str | None
    gateway_payment_id: str | None
    created_at: datetime

    class Config:
        orm_mode = True


class AdminBillingCycleSummary(BaseModel):
    status: str
    amount: Decimal
    currency: str
    period_start: datetime
    period_end: datetime
    gateway_payment_id: str | None


class AdminSubscriptionResponse(BaseModel):
    id: int
    user_id: str
    payer_email: str | None
    plan_id: int
    plan_name: str
    status: str
    current_period_end: datetime | None
    next_payment_at: datetime | None
    created_at: datetime
    last_cycle: AdminBillingCycleSummary | None


class EntitlementResponse(BaseModel):
    user_id: str
    active: bool
    subscription_id: int | None = None
    plan_id: int | None = None
    access_until: datetime | None = None
    # The agreement's own status, which `active` no longer implies. Somebody
    # paused or cancelled keeps the access they paid for until access_until, so
    # a product has to be able to tell that apart from a running subscription —
    # otherwise it would show them nothing to resume.
    status: str | None = None
    # The plan's metadata, so one call answers both questions a product has:
    # is this user paid up, and what does their plan allow. Empty when there
    # is no active subscription.
    metadata: dict[str, Any] = {}
