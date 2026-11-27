
from dataclasses import dataclass

try:
    from src.approval_authorization import (
        authorize_approval_actor,
    )
    from src.approval_records import (
        create_approval_record,
    )
    from src.decision_binding import (
        get_ticket_id,
        packet_fingerprint,
        verify_bound_decision,
    )
except ImportError:  # pragma: no cover
    from approval_authorization import (
        authorize_approval_actor,
    )
    from approval_records import (
        create_approval_record,
    )
    from decision_binding import (
        get_ticket_id,
        packet_fingerprint,
        verify_bound_decision,
    )


@dataclass(frozen=True)
class AuthenticatedActor:
    """
    Identity context supplied by the application.

    This object does not perform authentication.
    It must be constructed by a trusted application
    layer after identity verification.
    """

    actor_id: str


def issue_approval(
    *,
    principal: AuthenticatedActor,
    approval_type: str,
    confirmed: bool,
    event: dict,
    claim_request: dict,
    packet: dict,
    packet_id: str,
) -> dict:

    def rejected(reason: str) -> dict:
        return {
            "success": False,
            "reason": reason,
            "record": None,
            "ticket_updated": False,
        }

    # Require an application-provided identity context.
    if (
        not isinstance(principal, AuthenticatedActor)
        or not isinstance(principal.actor_id, str)
        or not principal.actor_id.strip()
    ):
        return rejected("INVALID_IDENTITY_CONTEXT")

    # Require explicit human consent.
    if confirmed is not True:
        return rejected("EXPLICIT_CONFIRMATION_REQUIRED")

    if approval_type not in ("CUSTOMER", "OPERATOR"):
        return rejected("INVALID_APPROVAL_TYPE")

    # Verify the review decision against its context.
    verification = verify_bound_decision(
        event,
        claim_request,
        packet,
        packet_id,
    )

    if not verification["matches"]:
        return rejected("DECISION_VERIFICATION_FAILED")

    if event.get("verdict") != "SUPPORTED":
        return rejected("REVIEW_NOT_SUPPORTED")

    # Derive the ticket and hash from the verified packet.
    try:
        ticket_id = get_ticket_id(packet)
        packet_sha256 = packet_fingerprint(packet)
        ticket_status = packet["account_evidence"]["status"]

    except (KeyError, TypeError, ValueError, OverflowError):
        return rejected("INVALID_APPROVAL_CONTEXT")

    if ticket_status != "open":
        return rejected("TICKET_NOT_OPEN")

    # Authorize only the actor issuing this approval.
    authorization = authorize_approval_actor(
        ticket_id=ticket_id,
        actor_id=principal.actor_id,
        approval_type=approval_type,
    )

    if not authorization["authorized"]:
        return rejected(authorization["reason"])

    # Create the record only after all checks pass.
    record = create_approval_record(
        approval_type=approval_type,
        actor_id=principal.actor_id,
        ticket_id=ticket_id,
        packet_id=packet_id,
        packet_sha256=packet_sha256,
    )

    return {
        "success": True,
        "reason": "APPROVAL_ISSUED",
        "record": record,
        "ticket_updated": False,
    }
