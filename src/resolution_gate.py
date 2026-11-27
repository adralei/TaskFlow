try:
    from src.approval_authorization import authorize_approval_pair
    from src.approval_records import validate_approval_pair
    from src.decision_binding import (
        get_ticket_id,
        packet_fingerprint,
        verify_bound_decision,
    )
except ImportError:  # pragma: no cover
    from approval_authorization import authorize_approval_pair
    from approval_records import validate_approval_pair
    from decision_binding import (
        get_ticket_id,
        packet_fingerprint,
        verify_bound_decision,
    )


def evaluate_resolution_eligibility(
    event: dict,
    claim_request: dict,
    packet: dict,
    packet_id: str,
    customer_record: dict | None = None,
    operator_record: dict | None = None,
) -> dict:

    def blocked(reason):
        return {
            "eligible": False,
            "reason": reason,
            "ticket_updated": False,
        }

    # Reject primitive or malformed approval inputs.
    for record in (customer_record, operator_record):
        if record is not None and not isinstance(record, dict):
            return blocked("INVALID_APPROVAL_INPUT")

    # Verify the decision against its original context.
    verification = verify_bound_decision(
        event,
        claim_request,
        packet,
        packet_id,
    )

    if not verification["matches"]:
        return blocked("DECISION_VERIFICATION_FAILED")

    # Evidence support is necessary but not sufficient.
    if event.get("verdict") != "SUPPORTED":
        return blocked("REVIEW_NOT_SUPPORTED")

    try:
        ticket_status = packet["account_evidence"]["status"]
    except (KeyError, TypeError):
        return blocked("INVALID_TICKET_STATUS")

    if ticket_status != "open":
        return blocked("TICKET_NOT_OPEN")

    # Both structured approvals are mandatory.
    if customer_record is None:
        return blocked("CUSTOMER_CONFIRMATION_REQUIRED")

    if operator_record is None:
        return blocked("OPERATOR_APPROVAL_REQUIRED")

    # Derive the expected context from the verified packet.
    ticket_id = get_ticket_id(packet)
    packet_sha256 = packet_fingerprint(packet)

    # Approval records must match the same ticket and packet.
    approval_validation = validate_approval_pair(
        customer_record=customer_record,
        operator_record=operator_record,
        ticket_id=ticket_id,
        packet_id=packet_id,
        packet_sha256=packet_sha256,
    )

    if not approval_validation["valid"]:
        return blocked(approval_validation["reason"])

        # Verify actor permissions against trusted data.
    authorization = authorize_approval_pair(
        ticket_id=ticket_id,
        customer_actor_id=customer_record["actor_id"],
        operator_actor_id=operator_record["actor_id"],
    )

    if not authorization["authorized"]:
        return blocked(authorization["reason"])

    # Eligibility check only. No state mutation.
    return {
        "eligible": True,
        "reason": "PRECONDITIONS_MET",
        "ticket_updated": False,
    }
