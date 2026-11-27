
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
    from src.keyword_search import load_chunks
    from src.report_review import EVIDENCE_FIELDS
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
    from keyword_search import load_chunks
    from report_review import EVIDENCE_FIELDS
    from tool_runner import safe_run_investigation


def _blocked(reason: str) -> dict:
    return {
        "eligible": False,
        "reason": reason,
        "ticket_updated": False,
    }


def _check_account_freshness(
    packet: dict,
    live_data: dict,
) -> str | None:

    try:
        saved = packet["account_evidence"]

        if not isinstance(saved, dict):
            return "INVALID_ACCOUNT_EVIDENCE"

        # Require a complete production-style snapshot.
        if set(saved) != set(EVIDENCE_FIELDS):
            return "INVALID_ACCOUNT_EVIDENCE"

        current = {
            field: live_data[field]
            for field in EVIDENCE_FIELDS
        }

        # Compare canonical representations.
        if (
            packet_fingerprint(saved)
            != packet_fingerprint(current)
        ):
            return "ACCOUNT_EVIDENCE_STALE"

    except (
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
    ):
        return "INVALID_ACCOUNT_EVIDENCE"

    return None


def _check_document_freshness(
    packet: dict,
) -> str | None:

    try:
        chunks = load_chunks()

        trusted = {}

        for chunk in chunks:
            chunk_id = chunk["chunk_id"]

            if chunk_id in trusted:
                return "INVALID_DOCUMENT_REGISTRY"

            trusted[chunk_id] = chunk

    except OSError:
        return "DOCUMENT_DATA_UNAVAILABLE"

    except (KeyError, TypeError, ValueError):
        return "INVALID_DOCUMENT_REGISTRY"

    try:
        lines = packet["cited_lines_for_review"]

        if not isinstance(lines, list) or not lines:
            return "INVALID_DOCUMENT_EVIDENCE"

        for line in lines:

            citations = line["citations"]

            if (
                not isinstance(citations, list)
                or not citations
            ):
                return "INVALID_DOCUMENT_EVIDENCE"

            for citation in citations:

                chunk_id = citation["chunk_id"]

                current = trusted.get(chunk_id)

                if current is None:
                    return "DOCUMENT_EVIDENCE_MISSING"

                if (
                    citation["source"] != current["source"]
                    or citation["content"] != current["content"]
                ):
                    return "DOCUMENT_EVIDENCE_STALE"

    except (KeyError, TypeError, ValueError):
        return "INVALID_DOCUMENT_EVIDENCE"

    return None


def run_resolution_preflight(
    *,
    store: ApprovalStore,
    principal: AuthenticatedActor,
    session_tenant_id: str,
    event: dict,
    claim_request: dict,
    packet: dict,
    packet_id: str,
) -> dict:

    # 1. Validate the application identity context.
    if (
        not isinstance(principal, AuthenticatedActor)
        or not isinstance(principal.actor_id, str)
        or not principal.actor_id.strip()
    ):
        return _blocked("INVALID_IDENTITY_CONTEXT")

    if (
        not isinstance(session_tenant_id, str)
        or not session_tenant_id.strip()
    ):
        return _blocked("INVALID_TENANT_CONTEXT")

    # 2. Derive the ticket ID from the packet.
    try:
        ticket_id = get_ticket_id(packet)

    except (KeyError, TypeError, ValueError):
        return _blocked("INVALID_PREFLIGHT_CONTEXT")

    # 3. Authorize the operator initiating resolution.
    authorization = authorize_approval_actor(
        ticket_id=ticket_id,
        actor_id=principal.actor_id,
        approval_type="OPERATOR",
    )

    if not authorization["authorized"]:
        return _blocked(authorization["reason"])

    # 4. Retrieve current ticket and account data.
    live_result = safe_run_investigation(
        request_data={"ticket_id": ticket_id},
        session_tenant_id=session_tenant_id,
    )

    if not live_result.success:

        if live_result.error == "ACCESS_DENIED":
            return _blocked("ACCESS_DENIED")

        return _blocked("LIVE_INVESTIGATION_FAILED")

    live_data = live_result.data

    if not isinstance(live_data, dict):
        return _blocked("INVALID_LIVE_DATA")

    if live_data.get("ticket_id") != ticket_id:
        return _blocked("INVALID_LIVE_DATA")

    if live_data.get("status") != "open":
        return _blocked("LIVE_TICKET_NOT_OPEN")

    # 5. Verify persisted approvals and review decision.
    eligibility = store.evaluate(
        event=event,
        claim_request=claim_request,
        packet=packet,
        packet_id=packet_id,
    )

    if not eligibility["eligible"]:
        return _blocked(eligibility["reason"])

    # 6. Compare reviewed account data with live data.
    account_error = _check_account_freshness(
        packet,
        live_data,
    )

    if account_error is not None:
        return _blocked(account_error)

    # 7. Compare cited documents with current sources.
    document_error = _check_document_freshness(packet)

    if document_error is not None:
        return _blocked(document_error)

    # 8. Preflight is read-only.
    return {
        "eligible": True,
        "reason": "PREFLIGHT_PASSED",
        "ticket_updated": False,
    }
