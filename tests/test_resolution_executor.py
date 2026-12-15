
import json
import sqlite3
import unittest

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from src.approval_issuance import AuthenticatedActor
from src.approval_store import ApprovalStore
from src.decision_binding import build_bound_decision
from src.execution_packet import (
    build_transactional_resolution_packet,
)
from src.keyword_search import load_chunks
from src.read_ticket import get_ticket
from src.resolution_executor import (
    ResolutionExecutor,
    ResolutionExecutionError,
)
from src.ticket_repository import TicketRepository


class TestResolutionExecutor(unittest.TestCase):

    def setUp(self):

        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

        self.base_path = Path(self.temp_dir.name)

        self.db_path = (
            self.base_path / "taskflow.sqlite3"
        )

        source_path = (
            self.base_path / "tickets.json"
        )

        source_path.write_text(
            json.dumps(
                [get_ticket("TCK-001")],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        self.repository = TicketRepository(
            self.db_path
        )
        self.repository.initialize()

        self.repository.migrate_from_json(
            source_path
        )

        self.store = ApprovalStore(
            self.db_path
        )
        self.store.initialize()

        self.executor = ResolutionExecutor(
            self.repository,
            self.store,
        )
        self.executor.initialize()

        self.customer = AuthenticatedActor(
            actor_id="customer-001"
        )

        self.operator = AuthenticatedActor(
            actor_id="operator-001"
        )

        self.packet_id = "packet-001"

        hit = next(
            chunk
            for chunk in load_chunks()
            if chunk["chunk_id"] == "invitations:2"
        )

        self.packet = (
            build_transactional_resolution_packet(
                repository=self.repository,
                principal=self.operator,
                session_tenant_id="tenant-001",
                ticket_id="TCK-001",
                report_text=(
                    "Member limit blocks invitations "
                    "[invitations:2]."
                ),
                retrieved_hits=[hit],
            )
        )

        self.claim_request = {
            "claim": "Member limit blocks invitations.",
            "evidence_type": "BOTH",
            "account_fields": [
                "member_limit_reached"
            ],
            "document_ids": [
                "invitations:2"
            ],
        }

        self.event = self.build_event()

    def build_event(self):

        return build_bound_decision(
            self.claim_request,
            self.packet,
            self.packet_id,
            {
                "verdict": "SUPPORTED",
                "reason": "Synthetic review for testing.",
            },
            reviewer_id="test-reviewer",
        )

    def context(self):

        return {
            "event": self.event,
            "claim_request": self.claim_request,
            "packet": self.packet,
            "packet_id": self.packet_id,
        }

    def issue_pair(self):

        records = []

        for principal, approval_type in (
            (self.customer, "CUSTOMER"),
            (self.operator, "OPERATOR"),
        ):

            result = self.store.issue(
                **self.context(),
                principal=principal,
                approval_type=approval_type,
                confirmed=True,
            )

            self.assertTrue(
                result["success"],
                result["reason"],
            )

            records.append(result["record"])

        return records

    def execute(self, **overrides):

        arguments = {
            **self.context(),
            "principal": self.operator,
            "session_tenant_id": "tenant-001",
            "idempotency_key": "request-001",
        }

        arguments.update(overrides)

        return self.executor.execute(
            **arguments
        )

    def snapshot(self):

        return self.repository.get_snapshot(
            "TCK-001",
            "tenant-001",
        )

    def count_rows(self, table):

        if table not in (
            "resolution_events",
            "approval_consumptions",
            "approval_events",
        ):
            raise ValueError("Invalid test table.")

        with closing(
            sqlite3.connect(self.db_path)
        ) as connection:

            return connection.execute(
                f"SELECT COUNT(*) FROM {table}"
            ).fetchone()[0]

    def assert_rejected(self, result, reason):

        self.assertFalse(result["success"])

        self.assertEqual(
            result["reason"],
            reason,
        )

        self.assertFalse(
            result["ticket_updated"]
        )

        self.assertIsNone(
            result["resolution_id"]
        )

    def assert_no_execution(self):

        self.assertEqual(
            self.snapshot()["ticket"]["status"],
            "open",
        )

        self.assertEqual(
            self.snapshot()["version"],
            1,
        )

        self.assertEqual(
            self.count_rows("resolution_events"),
            0,
        )

        self.assertEqual(
            self.count_rows("approval_consumptions"),
            0,
        )

    def test_successful_atomic_resolution(self):

        records = self.issue_pair()

        before = self.snapshot()

        result = self.execute()

        self.assertTrue(
            result["success"],
            result["reason"],
        )

        self.assertEqual(
            result["reason"],
            "TICKET_RESOLVED",
        )

        self.assertTrue(
            result["ticket_updated"]
        )

        self.assertFalse(
            result["idempotent_replay"]
        )

        after = self.snapshot()

        self.assertEqual(
            after["ticket"]["status"],
            "resolved",
        )

        self.assertEqual(
            after["version"],
            before["version"] + 1,
        )

        self.assertEqual(
            self.count_rows("resolution_events"),
            1,
        )

        self.assertEqual(
            self.count_rows("approval_consumptions"),
            2,
        )

        self.assertEqual(
            self.count_rows("approval_events"),
            2,
        )

        with closing(
            sqlite3.connect(self.db_path)
        ) as connection:

            row = connection.execute(
                """
                SELECT audit_json
                FROM resolution_events
                """
            ).fetchone()

            audit = json.loads(row[0])

        self.assertEqual(
            audit["before"],
            before,
        )

        self.assertEqual(
            audit["after"],
            after,
        )

        self.assertEqual(
            audit["actor_id"],
            "operator-001",
        )

        self.assertEqual(
            audit["decision_id"],
            self.event["event_id"],
        )

        self.assertEqual(
            set(audit["approval_event_ids"]),
            {
                record["event_id"]
                for record in records
            },
        )

    def test_idempotent_retry(self):

        self.issue_pair()

        first = self.execute()
        second = self.execute()

        self.assertTrue(first["success"])
        self.assertTrue(second["success"])

        self.assertEqual(
            second["reason"],
            "RESOLUTION_ALREADY_EXECUTED",
        )

        self.assertEqual(
            first["resolution_id"],
            second["resolution_id"],
        )

        self.assertTrue(
            second["idempotent_replay"]
        )

        self.assertFalse(
            second["ticket_updated"]
        )

        self.assertEqual(
            self.snapshot()["version"],
            2,
        )

        self.assertEqual(
            self.count_rows("resolution_events"),
            1,
        )

    def test_idempotency_survives_reopen(self):

        self.issue_pair()

        first = self.execute()

        self.assertTrue(first["success"])

        self.executor = ResolutionExecutor(
            TicketRepository(self.db_path),
            ApprovalStore(self.db_path),
        )

        second = self.execute()

        self.assertTrue(second["success"])

        self.assertTrue(
            second["idempotent_replay"]
        )

        self.assertEqual(
            first["resolution_id"],
            second["resolution_id"],
        )

    def test_same_key_different_payload_rejected(self):

        self.issue_pair()

        self.assertTrue(
            self.execute()["success"]
        )

        changed = deepcopy(self.packet)

        changed["execution_ticket_version"] = 99

        result = self.execute(
            packet=changed
        )

        self.assert_rejected(
            result,
            "IDEMPOTENCY_KEY_CONFLICT",
        )

        self.assertEqual(
            self.count_rows("resolution_events"),
            1,
        )

    def test_new_key_cannot_reexecute_decision(self):

        self.issue_pair()

        self.assertTrue(
            self.execute()["success"]
        )

        result = self.execute(
            idempotency_key="request-002"
        )

        self.assert_rejected(
            result,
            "DECISION_ALREADY_EXECUTED",
        )

        self.assertEqual(
            self.snapshot()["version"],
            2,
        )

        self.assertEqual(
            self.count_rows("approval_consumptions"),
            2,
        )

    def test_missing_approvals_blocks_execution(self):

        result = self.execute()

        self.assert_rejected(
            result,
            "CUSTOMER_CONFIRMATION_REQUIRED",
        )

        self.assert_no_execution()

    def test_unauthorized_executor_blocked(self):

        self.issue_pair()

        result = self.execute(
            principal=AuthenticatedActor(
                actor_id="operator-002"
            )
        )

        self.assert_rejected(
            result,
            "OPERATOR_TENANT_ACCESS_DENIED",
        )

        self.assert_no_execution()

    def test_cross_tenant_execution_blocked(self):

        self.issue_pair()

        result = self.execute(
            session_tenant_id="tenant-002"
        )

        self.assert_rejected(
            result,
            "TICKET_NOT_FOUND_OR_ACCESS_DENIED",
        )

        self.assert_no_execution()

    def test_invalid_idempotency_key_rejected(self):

        self.issue_pair()

        for key in (
            None,
            "",
            " ",
            " request-001 ",
            "a" * 129,
            True,
        ):

            with self.subTest(key=key):

                result = self.execute(
                    idempotency_key=key
                )

                self.assert_rejected(
                    result,
                    "INVALID_IDEMPOTENCY_KEY",
                )

        self.assert_no_execution()

    def test_changed_packet_blocks_execution(self):

        self.issue_pair()

        changed = deepcopy(self.packet)

        changed["resolution_context"]["action"] = (
            "REFUND_CUSTOMER"
        )

        result = self.execute(
            packet=changed
        )

        self.assert_rejected(
            result,
            "DECISION_VERIFICATION_FAILED",
        )

        self.assert_no_execution()

    def test_stale_ticket_version_blocks_execution(self):

        self.issue_pair()

        with self.repository.transaction() as connection:

            connection.execute(
                """
                UPDATE tickets
                SET version = version + 1
                WHERE ticket_id = ?
                """,
                ("TCK-001",),
            )

        result = self.execute()

        self.assert_rejected(
            result,
            "TICKET_VERSION_CONFLICT",
        )

        self.assertEqual(
            self.snapshot()["ticket"]["status"],
            "open",
        )

        self.assertEqual(
            self.count_rows("resolution_events"),
            0,
        )

        self.assertEqual(
            self.count_rows("approval_consumptions"),
            0,
        )

    def test_audit_failure_rolls_back_ticket(self):

        self.issue_pair()

        before = self.snapshot()

        with patch.object(
            self.executor,
            "_write_resolution_event",
            side_effect=sqlite3.OperationalError(
                "Simulated audit write failure."
            ),
        ):

            result = self.execute()

        self.assert_rejected(
            result,
            "RESOLUTION_STORAGE_FAILURE",
        )

        self.assertEqual(
            self.snapshot(),
            before,
        )

        self.assert_no_execution()

    def test_consumption_failure_rolls_back_all_writes(self):

        self.issue_pair()

        def partial_write_then_fail(
            connection,
            approval_ids,
            resolution_id,
        ):

            connection.execute(
                """
                INSERT INTO approval_consumptions (
                    approval_event_id,
                    resolution_id
                )
                VALUES (?, ?)
                """,
                (
                    approval_ids[0],
                    resolution_id,
                ),
            )

            raise sqlite3.OperationalError(
                "Simulated partial consumption failure."
            )

        with patch.object(
            self.executor,
            "_consume_approvals",
            side_effect=partial_write_then_fail,
        ):

            result = self.execute()

        self.assert_rejected(
            result,
            "RESOLUTION_STORAGE_FAILURE",
        )

        self.assert_no_execution()

        self.assertEqual(
            self.count_rows("approval_events"),
            2,
        )

    def test_failed_transaction_can_be_retried(self):

        self.issue_pair()

        with patch.object(
            self.executor,
            "_write_resolution_event",
            side_effect=sqlite3.OperationalError(
                "Temporary failure."
            ),
        ):

            first = self.execute()

        self.assertFalse(
            first["success"]
        )

        self.assert_no_execution()

        second = self.execute()

        self.assertTrue(
            second["success"],
            second["reason"],
        )

        self.assertEqual(
            second["reason"],
            "TICKET_RESOLVED",
        )

        self.assertEqual(
            self.count_rows("resolution_events"),
            1,
        )

    def test_audit_and_consumption_are_immutable(self):

        self.issue_pair()

        self.assertTrue(
            self.execute()["success"]
        )

        queries = [
            """
            UPDATE resolution_events
            SET audit_json = '{}'
            """,
            "DELETE FROM resolution_events",
            """
            UPDATE approval_consumptions
            SET resolution_id = 'changed'
            """,
            "DELETE FROM approval_consumptions",
        ]

        for query in queries:

            with self.subTest(query=query):

                with closing(
                    sqlite3.connect(self.db_path)
                ) as connection:

                    with self.assertRaises(
                        sqlite3.IntegrityError
                    ):

                        with connection:
                            connection.execute(query)

        self.assertEqual(
            self.count_rows("resolution_events"),
            1,
        )

        self.assertEqual(
            self.count_rows("approval_consumptions"),
            2,
        )

    def test_corrupted_audit_blocks_replay(self):

        self.issue_pair()

        self.assertTrue(
            self.execute()["success"]
        )

        # Simulate privileged database tampering.
        with self.repository.transaction() as connection:

            connection.execute(
                """
                DROP TRIGGER
                prevent_resolution_events_update
                """
            )

            connection.execute(
                """
                UPDATE resolution_events
                SET audit_sha256 = ?
                """,
                ("0" * 64,),
            )

        result = self.execute()

        self.assert_rejected(
            result,
            "RESOLUTION_AUDIT_INTEGRITY_FAILED",
        )

        self.assertEqual(
            self.snapshot()["version"],
            2,
        )

    def test_unauthorized_actor_cannot_replay_result(self):

        self.issue_pair()

        self.assertTrue(
            self.execute()["success"]
        )

        result = self.execute(
            principal=AuthenticatedActor(
                actor_id="operator-002"
            )
        )

        self.assert_rejected(
            result,
            "OPERATOR_TENANT_ACCESS_DENIED",
        )

    def test_different_approval_database_rejected(self):

        another_store = ApprovalStore(
            self.base_path / "another.sqlite3"
        )

        another_store.initialize()

        with self.assertRaisesRegex(
            ResolutionExecutionError,
            "DATABASE_CONTEXT_MISMATCH",
        ):

            ResolutionExecutor(
                self.repository,
                another_store,
            )

    def test_concurrent_identical_requests(self):

        self.issue_pair()

        barrier = Barrier(2)

        def worker():

            barrier.wait(timeout=5)

            return self.execute()

        with ThreadPoolExecutor(
            max_workers=2
        ) as pool:

            futures = [
                pool.submit(worker)
                for _ in range(2)
            ]

            results = [
                future.result(timeout=15)
                for future in futures
            ]

        self.assertTrue(
            all(
                result["success"]
                for result in results
            ),
            results,
        )

        self.assertEqual(
            sum(
                result["ticket_updated"]
                for result in results
            ),
            1,
        )

        self.assertEqual(
            sum(
                result["idempotent_replay"]
                for result in results
            ),
            1,
        )

        self.assertEqual(
            results[0]["resolution_id"],
            results[1]["resolution_id"],
        )

        self.assertEqual(
            self.count_rows("resolution_events"),
            1,
        )

        self.assertEqual(
            self.count_rows("approval_consumptions"),
            2,
        )

        self.assertEqual(
            self.snapshot()["version"],
            2,
        )

    def test_concurrent_different_keys_same_decision(self):

        self.issue_pair()

        barrier = Barrier(2)

        def worker(key):

            barrier.wait(timeout=5)

            return self.execute(
                idempotency_key=key
            )

        with ThreadPoolExecutor(
            max_workers=2
        ) as pool:

            first = pool.submit(
                worker,
                "request-A",
            )

            second = pool.submit(
                worker,
                "request-B",
            )

            results = [
                first.result(timeout=15),
                second.result(timeout=15),
            ]

        self.assertEqual(
            sum(
                result["success"]
                for result in results
            ),
            1,
        )

        self.assertEqual(
            {
                result["reason"]
                for result in results
            },
            {
                "TICKET_RESOLVED",
                "DECISION_ALREADY_EXECUTED",
            },
        )

        self.assertEqual(
            self.count_rows("resolution_events"),
            1,
        )

        self.assertEqual(
            self.count_rows("approval_consumptions"),
            2,
        )

        self.assertEqual(
            self.snapshot()["version"],
            2,
        )


if __name__ == "__main__":
    unittest.main()
