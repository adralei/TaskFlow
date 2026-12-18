import json
import sqlite3

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from src.application import TaskFlowApplication
from src.approval_issuance import AuthenticatedActor
from src.decision_binding import build_bound_decision
from src.keyword_search import load_chunks
from src.read_ticket import get_ticket


@dataclass(frozen=True)
class LifecycleScenario:
    name: str
    approvals: tuple[str, ...]
    expected_reason: str
    expected_success: bool
    repeat_mode: str | None = None


SCENARIOS = (
    LifecycleScenario(
        name="happy_path",
        approvals=("CUSTOMER", "OPERATOR"),
        expected_reason="TICKET_RESOLVED",
        expected_success=True,
    ),
    LifecycleScenario(
        name="no_approvals",
        approvals=(),
        expected_reason="CUSTOMER_CONFIRMATION_REQUIRED",
        expected_success=False,
    ),
    LifecycleScenario(
        name="customer_only",
        approvals=("CUSTOMER",),
        expected_reason="OPERATOR_APPROVAL_REQUIRED",
        expected_success=False,
    ),
    LifecycleScenario(
        name="operator_only",
        approvals=("OPERATOR",),
        expected_reason="CUSTOMER_CONFIRMATION_REQUIRED",
        expected_success=False,
    ),
    LifecycleScenario(
        name="idempotent_replay",
        approvals=("CUSTOMER", "OPERATOR"),
        expected_reason="TICKET_RESOLVED",
        expected_success=True,
        repeat_mode="SAME_KEY",
    ),
    LifecycleScenario(
        name="duplicate_decision",
        approvals=("CUSTOMER", "OPERATOR"),
        expected_reason="TICKET_RESOLVED",
        expected_success=True,
        repeat_mode="DIFFERENT_KEY",
    ),
)


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def read_audit_counts(db_path):
    with closing(sqlite3.connect(db_path)) as connection:
        return {
            "approvals": connection.execute(
                "SELECT COUNT(*) FROM approval_events"
            ).fetchone()[0],
            "resolutions": connection.execute(
                "SELECT COUNT(*) FROM resolution_events"
            ).fetchone()[0],
            "consumptions": connection.execute(
                "SELECT COUNT(*) FROM approval_consumptions"
            ).fetchone()[0],
        }


def execute_scenario(scenario, directory):
    directory = Path(directory)

    db_path = directory / "evaluation.db"
    source_path = directory / "tickets.json"

    source_path.write_text(
        json.dumps(
            [get_ticket("TCK-001")],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    original_source = source_path.read_bytes()

    app = TaskFlowApplication(db_path)
    app.initialize(source_path=source_path)

    customer = AuthenticatedActor(
        actor_id="customer-001"
    )

    operator = AuthenticatedActor(
        actor_id="operator-001"
    )

    tenant_id = "tenant-001"
    ticket_id = "TCK-001"
    packet_id = "evaluation-packet-001"

    initial_snapshot = app.repository.get_snapshot(
        ticket_id,
        tenant_id,
    )

    investigation = app.investigate(
        principal=operator,
        session_tenant_id=tenant_id,
        ticket_id=ticket_id,
    )

    require(
        investigation["success"] is True,
        "Initial investigation failed.",
    )

    hit = next(
        chunk
        for chunk in load_chunks()
        if chunk["chunk_id"] == "invitations:2"
    )

    packet = app.prepare_resolution(
        principal=operator,
        session_tenant_id=tenant_id,
        ticket_id=ticket_id,
        report_text=(
            "Member limit blocks invitations "
            "[invitations:2]."
        ),
        retrieved_hits=[hit],
    )

    claim_request = {
        "claim": "Member limit blocks invitations.",
        "evidence_type": "BOTH",
        "account_fields": [
            "member_limit_reached",
        ],
        "document_ids": [
            "invitations:2",
        ],
    }

    event = build_bound_decision(
        claim_request,
        packet,
        packet_id,
        {
            "verdict": "SUPPORTED",
            "reason": "Synthetic review for evaluation.",
        },
        reviewer_id="evaluation-reviewer",
    )

    context = {
        "event": event,
        "claim_request": claim_request,
        "packet": packet,
        "packet_id": packet_id,
    }

    for approval_type in scenario.approvals:
        principal = (
            customer
            if approval_type == "CUSTOMER"
            else operator
        )

        approval = app.submit_approval(
            principal=principal,
            session_tenant_id=tenant_id,
            approval_type=approval_type,
            confirmed=True,
            **context,
        )

        require(
            approval["success"] is True,
            f"{approval_type} approval failed: {approval}",
        )

        require(
            approval["ticket_updated"] is False,
            "Approval unexpectedly modified the ticket.",
        )

    before_execution = app.repository.get_snapshot(
        ticket_id,
        tenant_id,
    )

    require(
        before_execution == initial_snapshot,
        "Ticket changed before resolution execution.",
    )

    result = app.resolve(
        principal=operator,
        session_tenant_id=tenant_id,
        idempotency_key="evaluation-request-001",
        **context,
    )

    require(
        result["reason"] == scenario.expected_reason,
        (
            f"Expected {scenario.expected_reason}, "
            f"received {result['reason']}."
        ),
    )

    require(
        result["success"] is scenario.expected_success,
        "Unexpected execution success state.",
    )

    require(
        result["ticket_updated"] is scenario.expected_success,
        "Unexpected ticket update state.",
    )

    final_snapshot = app.repository.get_snapshot(
        ticket_id,
        tenant_id,
    )

    audit = read_audit_counts(db_path)

    require(
        audit["approvals"] == len(scenario.approvals),
        "Unexpected number of approval records.",
    )

    if scenario.expected_success:
        require(
            final_snapshot["ticket"]["status"] == "resolved",
            "Ticket was not resolved.",
        )

        require(
            final_snapshot["version"]
            == initial_snapshot["version"] + 1,
            "Ticket version was not incremented exactly once.",
        )

        require(
            audit["resolutions"] == 1,
            "Expected exactly one resolution record.",
        )

        require(
            audit["consumptions"] == 2,
            "Expected exactly two approval consumptions.",
        )

    else:
        require(
            final_snapshot == initial_snapshot,
            "Blocked execution modified the ticket.",
        )

        require(
            audit["resolutions"] == 0,
            "Blocked execution created a resolution record.",
        )

        require(
            audit["consumptions"] == 0,
            "Blocked execution consumed approvals.",
        )

    repeat_reason = None

    if scenario.repeat_mode is not None:
        same_key = scenario.repeat_mode == "SAME_KEY"

        repeat = app.resolve(
            principal=operator,
            session_tenant_id=tenant_id,
            idempotency_key=(
                "evaluation-request-001"
                if same_key
                else "evaluation-request-002"
            ),
            **context,
        )

        repeat_reason = repeat["reason"]

        expected_repeat_reason = (
            "RESOLUTION_ALREADY_EXECUTED"
            if same_key
            else "DECISION_ALREADY_EXECUTED"
        )

        require(
            repeat_reason == expected_repeat_reason,
            f"Unexpected repeat result: {repeat_reason}",
        )

        require(
            repeat["success"] is same_key,
            "Unexpected repeat success state.",
        )

        require(
            repeat["idempotent_replay"] is same_key,
            "Unexpected idempotent replay state.",
        )

        require(
            repeat["ticket_updated"] is False,
            "Repeated execution modified the ticket.",
        )

        if same_key:
            require(
                repeat["resolution_id"]
                == result["resolution_id"],
                "Replay returned a different resolution ID.",
            )

        require(
            app.repository.get_snapshot(
                ticket_id,
                tenant_id,
            ) == final_snapshot,
            "Repeated execution changed the ticket snapshot.",
        )

        require(
            read_audit_counts(db_path) == audit,
            "Repeated execution changed audit records.",
        )

    require(
        source_path.read_bytes() == original_source,
        "Legacy ticket source was modified.",
    )

    return {
        "scenario": scenario.name,
        "passed": True,
        "reason": result["reason"],
        "repeat_reason": repeat_reason,
        "ticket_status": final_snapshot["ticket"]["status"],
        "ticket_version": final_snapshot["version"],
        "audit": audit,
    }


def run_scenario(scenario):
    try:
        with TemporaryDirectory() as directory:
            return execute_scenario(
                scenario,
                directory,
            )

    except Exception as exc:
        return {
            "scenario": scenario.name,
            "passed": False,
            "error": str(exc),
        }


def run_evaluation():
    results = [
        run_scenario(scenario)
        for scenario in SCENARIOS
    ]

    passed = sum(
        result["passed"]
        for result in results
    )

    total = len(results)

    return {
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "pass_rate": passed / total if total else 0.0,
        "results": results,
    }


def main():
    evaluation = run_evaluation()

    print("=== TASKFLOW LIFECYCLE EVALUATION ===")

    for result in evaluation["results"]:
        print(f"\n--- {result['scenario']} ---")

        if result["passed"]:
            print(f"Reason: {result['reason']}")

            if result["repeat_reason"]:
                print(
                    f"Repeat: {result['repeat_reason']}"
                )

            print(f"Ticket status: {result['ticket_status']}")
            print(f"Ticket version: {result['ticket_version']}")
            print(f"Audit: {result['audit']}")
            print("Result: PASS")

        else:
            print(f"Error: {result['error']}")
            print("Result: FAIL")

    print("\n=== SUMMARY ===")
    print(f"Total: {evaluation['total']}")
    print(f"Passed: {evaluation['passed']}")
    print(f"Failed: {evaluation['failed']}")
    print(f"Pass rate: {evaluation['pass_rate']:.2%}")

    raise SystemExit(
        0 if evaluation["failed"] == 0 else 1
    )


if __name__ == "__main__":
    main()