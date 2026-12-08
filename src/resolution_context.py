
try:
    from src.approval_authorization import (
        authorize_approval_actor,
    )
    from src.approval_issuance import AuthenticatedActor
    from src.approval_store import ApprovalStore
    from src.decision_binding import (
        get_ticket_id,
        packet_fingerprint,
    )
    from src.read_ticket import get_ticket
    from src.report_review import build_review_packet
    from src.resolution_preflight import (
        run_resolution_preflight,
    )
    from src.tool_runner import safe_run_investigation

except ImportError:  # pragma: no cover
    from approval_authorization import (
        authorize_approval_actor,
    )
    from approval_issuance import AuthenticatedActor
    from approval_store import ApprovalStore
    from decision_binding import (
        get_ticket_id,
        packet_fingerprint,
    )
    from read_ticket import get_ticket
    from report_review import build_review_packet
    from resolution_preflight import (
        run_resolution_preflight,
    )
    from tool_runner import safe_run_investigation


RESOLUTION_ACTION = "CLOSE_TICKET_AS_CUSTOMER_ACCEPTED"

CONTEXT_VERSION = 1


def _valid_identifier(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _blocked(reason: str) -> dict:
    return {
        "eligible": False,
        "reason": reason,
        "ticket_updated": False,
    }


def _read_ticket_context(
    ticket_id: str,
    session_tenant_id: str,
) -> dict:

    ticket = get_ticket(ticket_id)

    if ticket is None:
        raise ValueError("TICKET_NOT_FOUND")

    if not isinstance(ticket, dict):
        raise ValueError("INVALID_TICKET_CONTEXT")

    if ticket.get("ticket_id") != ticket_id:
        raise ValueError("INVALID_TICKET_CONTEXT")

    tenant_id = ticket.get("tenant_id")
    customer_id = ticket.get("customer_id")

    if (
        not _valid_identifier(tenant_id)
        or not _valid_identifier(customer_id)
    ):
        raise ValueError("INVALID_TICKET_CONTEXT")

    if tenant_id != session_tenant_id:
        raise ValueError("ACCESS_DENIED")

    if ticket.get("status") != "open":
        raise ValueError("LIVE_TICKET_NOT_OPEN")

    return {
        "version": CONTEXT_VERSION,
        "action": RESOLUTION_ACTION,
        "ticket_id": ticket_id,
        "tenant_id": tenant_id,
        "customer_id": customer_id,
        "ticket_sha256": packet_fingerprint(ticket),
    }


def build_resolution_packet(
    *,
    principal: AuthenticatedActor,
    session_tenant_id: str,
    ticket_id: str,
    report_text: str,
    retrieved_hits: list[dict],
) -> dict:

    # 1. Validate the trusted application context.
    if (
        not isinstance(principal, AuthenticatedActor)
        or not _valid_identifier(principal.actor_id)
    ):
        raise ValueError("INVALID_IDENTITY_CONTEXT")

    if not _valid_identifier(session_tenant_id):
        raise ValueError("INVALID_TENANT_CONTEXT")

    if not _valid_identifier(ticket_id):
        raise ValueError("INVALID_TICKET_CONTEXT")

    # 2. Authorize the operator.
    authorization = authorize_approval_actor(
        ticket_id=ticket_id,
        actor_id=principal.actor_id,
        approval_type="OPERATOR",
    )

    if not authorization["authorized"]:
        raise ValueError(authorization["reason"])

    # 3. Capture the current ticket context.
    before = _read_ticket_context(
        ticket_id,
        session_tenant_id,
    )

    # 4. Retrieve authoritative investigation data.
    investigation = safe_run_investigation(
        request_data={"ticket_id": ticket_id},
        session_tenant_id=session_tenant_id,
    )

    if not investigation.success:
        raise ValueError(
            investigation.error
            or "LIVE_INVESTIGATION_FAILED"
        )

    if investigation.data.get("ticket_id") != ticket_id:
        raise ValueError("INVALID_LIVE_DATA")

    if investigation.data.get("status") != "open":
        raise ValueError("LIVE_TICKET_NOT_OPEN")

    # 5. Recheck the ticket after investigation.
    after = _read_ticket_context(
        ticket_id,
        session_tenant_id,
    )

    if before != after:
        raise ValueError(
            "TICKET_CHANGED_DURING_CAPTURE"
        )

    # 6. Reuse the existing review packet builder.
    packet = build_review_packet(
        report_text=report_text,
        retrieved_hits=retrieved_hits,
        investigation_data=investigation.data,
    )

    # 7. Bind the intended operation and ticket context.
    packet["resolution_context"] = after

    return packet


def run_execution_preflight(
    *,
    store: ApprovalStore,
    principal: AuthenticatedActor,
    session_tenant_id: str,
    event: dict,
    claim_request: dict,
    packet: dict,
    packet_id: str,
) -> dict:

    # 1. Reuse all previous preflight checks.
    result = run_resolution_preflight(
        store=store,
        principal=principal,
        session_tenant_id=session_tenant_id,
        event=event,
        claim_request=claim_request,
        packet=packet,
        packet_id=packet_id,
    )

    if not result["eligible"]:
        return result

    # 2. Require a resolution-specific packet.
    saved_context = packet.get("resolution_context")

    if saved_context is None:
        return _blocked(
            "RESOLUTION_CONTEXT_REQUIRED"
        )

    if not isinstance(saved_context, dict):
        return _blocked(
            "INVALID_RESOLUTION_CONTEXT"
        )

    if (
        type(saved_context.get("version")) is not int
        or saved_context["version"] != CONTEXT_VERSION
    ):
        return _blocked(
            "UNSUPPORTED_CONTEXT_VERSION"
        )

    # 3. Reject unsupported operations.
    if saved_context.get("action") != RESOLUTION_ACTION:
        return _blocked(
            "INVALID_RESOLUTION_ACTION"
        )

    # 4. Compare the historical and current context.
    try:
        ticket_id = get_ticket_id(packet)

        current_context = _read_ticket_context(
            ticket_id,
            session_tenant_id,
        )

        if (
            packet_fingerprint(saved_context)
            != packet_fingerprint(current_context)
        ):
            return _blocked(
                "RESOLUTION_CONTEXT_STALE"
            )

    except OSError:
        return _blocked(
            "TICKET_CONTEXT_UNAVAILABLE"
        )

    except (
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
    ):
        return _blocked(
            "INVALID_CURRENT_TICKET_CONTEXT"
        )

    # 5. Execution readiness only.
    # No state mutation occurs here.
    return {
        "eligible": True,
        "reason": "EXECUTION_PREFLIGHT_PASSED",
        "ticket_updated": False,
    }
