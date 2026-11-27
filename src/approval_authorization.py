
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


def _denied(reason: str) -> dict:
    return {
        "authorized": False,
        "reason": reason,
    }


def _valid_identity(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _authorize_actors(
    ticket_id: str,
    customer_actor_id: str | None = None,
    operator_actor_id: str | None = None,
) -> dict:

    try:
        ticket = get_ticket(ticket_id)

        if ticket is None:
            return _denied("TICKET_NOT_FOUND")

        tenant_id = ticket["tenant_id"]

        if (
            ticket["ticket_id"] != ticket_id
            or not _valid_identity(tenant_id)
        ):
            return _denied("INVALID_AUTHORIZATION_DATA")

        # Customer authorization.
        if customer_actor_id is not None:

            if ticket["customer_id"] != customer_actor_id:
                return _denied("CUSTOMER_NOT_TICKET_OWNER")

            account = get_account(tenant_id)

            if account is None:
                return _denied("ACCOUNT_NOT_FOUND")

            if account["tenant_id"] != tenant_id:
                return _denied("INVALID_AUTHORIZATION_DATA")

            users = account["users"]

            if not isinstance(users, list):
                return _denied("INVALID_AUTHORIZATION_DATA")

            if any(
                not isinstance(user, dict)
                for user in users
            ):
                return _denied("INVALID_AUTHORIZATION_DATA")

            matching_users = [
                user
                for user in users
                if user["user_id"] == customer_actor_id
            ]

            if not matching_users:
                return _denied("CUSTOMER_NOT_TENANT_MEMBER")

            if len(matching_users) != 1:
                return _denied("INVALID_AUTHORIZATION_DATA")

        # Operator authorization.
        if operator_actor_id is not None:

            registry = load_operator_registry()
            operator = registry.get(operator_actor_id)

            if operator is None:
                return _denied("OPERATOR_NOT_FOUND")

            if not operator.active:
                return _denied("OPERATOR_INACTIVE")

            if operator.role != "SUPPORT_OPERATOR":
                return _denied("OPERATOR_ROLE_NOT_ALLOWED")

            if tenant_id not in operator.tenant_ids:
                return _denied("OPERATOR_TENANT_ACCESS_DENIED")

    except OSError:
        return _denied("AUTHORIZATION_DATA_UNAVAILABLE")

    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
    ):
        return _denied("INVALID_AUTHORIZATION_DATA")

    return {
        "authorized": True,
        "reason": "APPROVAL_ACTORS_AUTHORIZED",
    }


def authorize_approval_actor(
    ticket_id: str,
    actor_id: str,
    approval_type: str,
) -> dict:

    if (
        not _valid_identity(ticket_id)
        or not _valid_identity(actor_id)
        or approval_type not in ("CUSTOMER", "OPERATOR")
    ):
        return _denied("INVALID_AUTHORIZATION_INPUT")

    if approval_type == "CUSTOMER":
        result = _authorize_actors(
            ticket_id=ticket_id,
            customer_actor_id=actor_id,
        )

    else:
        result = _authorize_actors(
            ticket_id=ticket_id,
            operator_actor_id=actor_id,
        )

    if not result["authorized"]:
        return result

    return {
        "authorized": True,
        "reason": "APPROVAL_ACTOR_AUTHORIZED",
    }


def authorize_approval_pair(
    ticket_id: str,
    customer_actor_id: str,
    operator_actor_id: str,
) -> dict:

    if not all(
        _valid_identity(value)
        for value in (
            ticket_id,
            customer_actor_id,
            operator_actor_id,
        )
    ):
        return _denied("INVALID_AUTHORIZATION_INPUT")

    if customer_actor_id == operator_actor_id:
        return _denied("SAME_ACTOR")

    return _authorize_actors(
        ticket_id=ticket_id,
        customer_actor_id=customer_actor_id,
        operator_actor_id=operator_actor_id,
    )
