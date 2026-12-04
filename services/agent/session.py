"""Authenticated customer session for the first-line CX agent.

The session is resolved server-side (never from the chat text) and is the only
source of truth for which orders a customer may ask about and which country's
return policy and SLA apply to each order.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Country = Literal["US", "ES"]
COUNTRY_NAMES: dict[str, str] = {"US": "United States", "ES": "Spain"}


class SessionOrder(BaseModel):
    order_id: str
    country: Country
    destination_city: str
    carrier: str
    status: str


class CustomerSession(BaseModel):
    session_id: str
    customer_id: str
    customer_type: Literal["B2B", "B2C"]
    country: Country
    orders: dict[str, SessionOrder] = Field(default_factory=dict)

    def owns(self, order_id: str) -> bool:
        return order_id in self.orders


def _orders(*orders: SessionOrder) -> dict[str, SessionOrder]:
    return {order.order_id: order for order in orders}


# Stand-in for the customer portal's session store until real customer auth is
# wired to the agent. Order numbers follow the BRIEFING examples.
DEMO_SESSIONS: dict[str, CustomerSession] = {
    "sess-b2c-us-001": CustomerSession(
        session_id="sess-b2c-us-001",
        customer_id="cust-us-1001",
        customer_type="B2C",
        country="US",
        orders=_orders(
            SessionOrder(
                order_id="10001",
                country="US",
                destination_city="Los Angeles",
                carrier="UPS",
                status="in transit",
            ),
        ),
    ),
    "sess-b2c-es-001": CustomerSession(
        session_id="sess-b2c-es-001",
        customer_id="cust-es-2001",
        customer_type="B2C",
        country="ES",
        orders=_orders(
            SessionOrder(
                order_id="20001",
                country="ES",
                destination_city="Zaragoza",
                carrier="SEUR",
                status="out for delivery",
            ),
        ),
    ),
    "sess-b2b-us-001": CustomerSession(
        session_id="sess-b2b-us-001",
        customer_id="brand-us-301",
        customer_type="B2B",
        country="US",
        orders=_orders(
            SessionOrder(
                order_id="30001",
                country="US",
                destination_city="San Diego",
                carrier="FedEx",
                status="delivered",
            ),
            SessionOrder(
                order_id="30002",
                country="ES",
                destination_city="Madrid",
                carrier="MRW",
                status="delivery failed - address issue",
            ),
        ),
    ),
}


def get_session(session_id: str | None) -> CustomerSession | None:
    if not session_id:
        return None
    return DEMO_SESSIONS.get(session_id)
