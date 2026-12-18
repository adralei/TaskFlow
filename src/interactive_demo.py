import json
import sqlite3

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from src.application import TaskFlowApplication
from src.approval_issuance import AuthenticatedActor
from src.decision_binding import build_bound_decision
from src.keyword_search import load_chunks
from src.read_ticket import get_ticket


class LifecycleDemo:

    def __init__(self, directory):
        directory = Path(directory)

        self.db_path = directory / "demo.db"
        self.source_path = directory / "tickets.json"

        self.ticket_id = "TCK-001"
        self.tenant_id = "tenant-001"

        self.customer = AuthenticatedActor(
            actor_id="customer-001"
        )

        self.operator = AuthenticatedActor(
            actor_id="operator-001"
        )

        self.source_path.write_text(
            json.dumps(
                [get_ticket(self.ticket_id)],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        self.app = TaskFlowApplication(self.db_path)

        self.app.initialize(
            source_path=self.source_path
        )

        self.packet_id = str(uuid4())
        self.idempotency_key = str(uuid4())

        self.packet = None
        self.event = None
        self.investigation_completed = False

        self.report_text = (
            "Member limit blocks invitations "
            "[invitations:2]."
        )

        self.claim_request = {
            "claim": "Member limit blocks invitations.",
            "evidence_type": "BOTH",
            "account_fields": [
                "member_limit_reached",
            ],
            "document_ids": [
                "invitations:2",
            ],
        }

    @staticmethod
    def rejected(reason):
        return {
            "success": False,
            "reason": reason,
            "ticket_updated": False,
        }

    def investigate(self):
        result = self.app.investigate(
            principal=self.operator,
            session_tenant_id=self.tenant_id,
            ticket_id=self.ticket_id,
        )

        if result["success"]:
            self.investigation_completed = True

        return result

    def prepare(self):
        if not self.investigation_completed:
            return self.rejected(
                "DEMO_INVESTIGATION_REQUIRED"
            )

        if self.packet is not None:
            return self.rejected(
                "DEMO_PACKET_ALREADY_PREPARED"
            )

        hit = next(
            chunk
            for chunk in load_chunks()
            if chunk["chunk_id"] == "invitations:2"
        )

        self.packet = self.app.prepare_resolution(
            principal=self.operator,
            session_tenant_id=self.tenant_id,
            ticket_id=self.ticket_id,
            report_text=self.report_text,
            retrieved_hits=[hit],
        )

        return {
            "success": True,
            "reason": "RESOLUTION_PREPARED",
            "packet_id": self.packet_id,
            "report": self.report_text,
            "claim_request": self.claim_request,
            "document_evidence": hit["content"],
        }

    def review(self, confirmed):
        if self.packet is None:
            return self.rejected(
                "DEMO_PACKET_REQUIRED"
            )

        if self.event is not None:
            return self.rejected(
                "DEMO_DECISION_ALREADY_BOUND"
            )

        if confirmed is not True:
            return self.rejected(
                "DEMO_REVIEW_NOT_CONFIRMED"
            )

        self.event = build_bound_decision(
            self.claim_request,
            self.packet,
            self.packet_id,
            {
                "verdict": "SUPPORTED",
                "reason": (
                    "Manually confirmed synthetic "
                    "review in demo mode."
                ),
            },
            reviewer_id="demo-reviewer",
        )

        return {
            "success": True,
            "reason": "DEMO_DECISION_BOUND",
            "verdict": "SUPPORTED",
            "reviewer_id": "demo-reviewer",
            "ticket_updated": False,
        }

    def context(self):
        return {
            "event": self.event,
            "claim_request": self.claim_request,
            "packet": self.packet,
            "packet_id": self.packet_id,
        }

    def approve(self, approval_type, confirmed):
        if self.event is None:
            return self.rejected(
                "DEMO_REVIEW_REQUIRED"
            )

        if approval_type not in (
            "CUSTOMER",
            "OPERATOR",
        ):
            return self.rejected(
                "DEMO_INVALID_APPROVAL_TYPE"
            )

        principal = (
            self.customer
            if approval_type == "CUSTOMER"
            else self.operator
        )

        return self.app.submit_approval(
            principal=principal,
            session_tenant_id=self.tenant_id,
            approval_type=approval_type,
            confirmed=confirmed,
            **self.context(),
        )

    def resolve(self):
        if self.event is None:
            return self.rejected(
                "DEMO_REVIEW_REQUIRED"
            )

        return self.app.resolve(
            principal=self.operator,
            session_tenant_id=self.tenant_id,
            idempotency_key=self.idempotency_key,
            **self.context(),
        )

    def status(self):
        snapshot = self.app.repository.get_snapshot(
            self.ticket_id,
            self.tenant_id,
        )

        with closing(
            sqlite3.connect(self.db_path)
        ) as connection:

            audit = {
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

        return {
            "ticket_id": self.ticket_id,
            "ticket_status": snapshot["ticket"]["status"],
            "ticket_version": snapshot["version"],
            "investigation_completed": (
                self.investigation_completed
            ),
            "packet_prepared": self.packet is not None,
            "decision_bound": self.event is not None,
            "audit": audit,
        }


def print_result(result):
    print(
        json.dumps(
            result,
            indent=2,
            ensure_ascii=False,
            default=str,
        )
    )


def print_help():
    print(
        """
Available commands:

investigate - Investigate the support ticket
prepare     - Prepare a resolution packet
review      - Review and bind the demo decision
customer    - Simulate customer confirmation
operator    - Simulate operator approval
resolve     - Execute the resolution
status      - Inspect ticket and audit state
help        - Display available commands
exit        - End the demo session
"""
    )


def run_cli(demo):
    print("=== TASKFLOW INTERACTIVE DEMO ===")
    print("Mode: SIMULATED IDENTITIES")
    print("Review: Synthetic demo decision")
    print("Storage: Temporary SQLite database")
    print("Ticket: TCK-001")

    print_help()

    while True:
        try:
            command = input(
                "\nTaskFlow > "
            ).strip().lower()

            if command == "exit":
                break

            elif command == "help":
                print_help()

            elif command == "investigate":
                print_result(demo.investigate())

            elif command == "prepare":
                print_result(demo.prepare())

            elif command == "review":
                if demo.packet is None:
                    print_result(
                        demo.review(confirmed=False)
                    )
                    continue

                print(f"Claim: {demo.claim_request['claim']}")
                print(f"Report: {demo.report_text}")
                print("This is a simulated review.")

                confirmed = input(
                    "Mark claim as SUPPORTED? Type YES: "
                ).strip() == "YES"

                print_result(
                    demo.review(confirmed)
                )

            elif command == "customer":
                if demo.event is None:
                    print_result(
                        demo.approve("CUSTOMER", False)
                    )
                    continue

                print(
                    "Simulated identity: customer-001"
                )

                confirmed = input(
                    "Confirm issue is resolved and "
                    "accept ticket closure? Type YES: "
                ).strip() == "YES"

                print_result(
                    demo.approve(
                        "CUSTOMER",
                        confirmed,
                    )
                )

            elif command == "operator":
                if demo.event is None:
                    print_result(
                        demo.approve("OPERATOR", False)
                    )
                    continue

                print(
                    "Simulated identity: operator-001"
                )

                confirmed = input(
                    "Approve ticket closure? Type YES: "
                ).strip() == "YES"

                print_result(
                    demo.approve(
                        "OPERATOR",
                        confirmed,
                    )
                )

            elif command == "resolve":
                print_result(demo.resolve())

            elif command == "status":
                print_result(demo.status())

            elif command:
                print(
                    "Unknown command. Type 'help'."
                )

        except (EOFError, KeyboardInterrupt):
            break

    print("\nDemo session ended.")


def main():
    with TemporaryDirectory() as directory:
        demo = LifecycleDemo(directory)

        run_cli(demo)


if __name__ == "__main__":
    main()