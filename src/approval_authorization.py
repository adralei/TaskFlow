
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
)

try:
    from src.read_ticket import get_ticket
    from src.inspect_account import get_account, load_json
except ImportError:  # pragma: no cover
    from read_ticket import get_ticket
    from inspect_account import get_account, load_json


class OperatorAccess(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
    )

    actor_id: str = Field(min_length=1)

    role: Literal[
        "SUPPORT_OPERATOR",
        "SUPPORT_VIEWER",
    ]

    active: bool

    tenant_ids: list[str]


def load_operator_registry() -> dict:
    raw_data = load_json("operators.json")

    operators = TypeAdapter(
        list[OperatorAccess]
    ).validate_python(raw_data)

    registry = {}

    for operator in operators:
        if (
            not operator.actor_id.strip()
            or any(
                not tenant.strip()
                for tenant in operator.tenant_ids
            )
        ):
            raise ValueError("Invalid operator registry.")

        if operator.actor_id in registry:
            raise ValueError("Duplicate operator ID.")

        registry[operator.actor_id] = operator

    return registry


def authorize_approval_pair(
    ticket_id: str,
    customer_actor_id: str,
    operator_actor_id: str,
) -> dict:

    def denied(reason):
        return {
            "authorized": False,
            "reason": reason,
        }

    # Reject invalid identity inputs.
    for value in (
        ticket_id,
        customer_actor_id,
        operator_actor_id,
    ):
        if not isinstance(value, str) or not value.strip():
            return denied("INVALID_AUTHORIZATION_INPUT")

    if customer_actor_id == operator_actor_id:
        return denied("SAME_ACTOR")

    try:
        # Load authoritative ticket context.
        ticket = get_ticket(ticket_id)

        if ticket is None:
            return denied("TICKET_NOT_FOUND")

        tenant_id = ticket["tenant_id"]

        if (
            ticket["ticket_id"] != ticket_id
            or not isinstance(tenant_id, str)
            or not tenant_id.strip()
        ):
            return denied("INVALID_AUTHORIZATION_DATA")

        # Only the ticket owner may confirm resolution.
        if ticket["customer_id"] != customer_actor_id:
            return denied("CUSTOMER_NOT_TICKET_OWNER")

        # Confirm that the customer is still a tenant member.
        account = get_account(tenant_id)

        if account is None:
            return denied("ACCOUNT_NOT_FOUND")

        if account["tenant_id"] != tenant_id:
            return denied("INVALID_AUTHORIZATION_DATA")

        users = account["users"]

        if not isinstance(users, list):
            return denied("INVALID_AUTHORIZATION_DATA")

        if any(not isinstance(user, dict) for user in users):
            return denied("INVALID_AUTHORIZATION_DATA")

        matching_users = [
            user
            for user in users
            if user["user_id"] == customer_actor_id
        ]

        if not matching_users:
            return denied("CUSTOMER_NOT_TENANT_MEMBER")

        if len(matching_users) != 1:
            return denied("INVALID_AUTHORIZATION_DATA")

        # Load operator permissions from the registry.
        registry = load_operator_registry()

        operator = registry.get(operator_actor_id)

        if operator is None:
            return denied("OPERATOR_NOT_FOUND")

        if not operator.active:
            return denied("OPERATOR_INACTIVE")

        if operator.role != "SUPPORT_OPERATOR":
            return denied("OPERATOR_ROLE_NOT_ALLOWED")

        if tenant_id not in operator.tenant_ids:
            return denied("OPERATOR_TENANT_ACCESS_DENIED")

    except OSError:
        return denied("AUTHORIZATION_DATA_UNAVAILABLE")

    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
    ):
        return denied("INVALID_AUTHORIZATION_DATA")

    return {
        "authorized": True,
        "reason": "APPROVAL_ACTORS_AUTHORIZED",
    }
