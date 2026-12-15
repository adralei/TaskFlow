
import sqlite3

from copy import deepcopy
from pathlib import Path

from src.approval_authorization import (
    authorize_approval_actor,
)
from src.approval_issuance import AuthenticatedActor
from src.approval_store import ApprovalStore
from src.decision_binding import (
    get_ticket_id,
    packet_fingerprint,
)
from src.execution_packet import (
    build_transactional_resolution_packet,
)
from src.resolution_context import (
    CONTEXT_VERSION,
    RESOLUTION_ACTION,
)
from src.resolution_executor import ResolutionExecutor
from src.resolution_preflight import (
    _check_account_freshness,
    _check_document_freshness,
)
from src.ticket_repository import (
    DEFAULT_TICKET_FILE,
    TicketRepository,
    TicketRepositoryError,
)
from src.tool_runner import safe_run_investigation


class ApplicationWorkflowError(Exception):
    pass


class TaskFlowApplication:

    def __init__(
        self,
        db_path: str | Path,
    ):

        self.repository = TicketRepository(
            db_path
        )

        self.approval_store = ApprovalStore(
            db_path
        )

        self.executor = ResolutionExecutor(
            self.repository,
            self.approval_store,
        )

    def initialize(
        self,
        source_path: str | Path = DEFAULT_TICKET_FILE,
    ) -> dict:

        self.repository.initialize()

        self.approval_store.initialize()

        self.executor.initialize()

        return self.repository.migrate_from_json(
            source_path
        )

    @staticmethod
    def _validate_identity(
        principal,
        session_tenant_id,
    ):

        if (
            not isinstance(
                principal,
                AuthenticatedActor,
            )
            or not isinstance(
                principal.actor_id,
                str,
            )
            or not principal.actor_id.strip()
        ):
            raise ApplicationWorkflowError(
                "INVALID_IDENTITY_CONTEXT"
            )

        if (
            not isinstance(session_tenant_id, str)
            or not session_tenant_id.strip()
        ):
            raise ApplicationWorkflowError(
                "INVALID_TENANT_CONTEXT"
            )

    @staticmethod
    def _authorize(
        ticket_id,
        principal,
        approval_type,
    ):

        result = authorize_approval_actor(
            ticket_id=ticket_id,
            actor_id=principal.actor_id,
            approval_type=approval_type,
        )

        if not result["authorized"]:
            raise ApplicationWorkflowError(
                result["reason"]
            )

    def investigate(
        self,
        *,
        principal: AuthenticatedActor,
        session_tenant_id: str,
        ticket_id: str,
    ) -> dict:

        def rejected(reason):

            return {
                "success": False,
                "reason": reason,
                "data": None,
            }

        try:

            self._validate_identity(
                principal,
                session_tenant_id,
            )

            with self.repository.transaction() as connection:

                with self.repository.bind_reader(
                    connection=connection
                ):

                    snapshot = (
                        self.repository._read_snapshot(
                            connection,
                            ticket_id,
                            session_tenant_id,
                        )
                    )

                    if snapshot is None:
                        return rejected(
                            "TICKET_NOT_FOUND_OR_ACCESS_DENIED"
                        )

                    self._authorize(
                        ticket_id,
                        principal,
                        "OPERATOR",
                    )

                    result = safe_run_investigation(
                        request_data={
                            "ticket_id": ticket_id,
                        },
                        session_tenant_id=session_tenant_id,
                    )

                    if not result.success:
                        return rejected(
                            result.error
                            or "INVESTIGATION_FAILED"
                        )

                    return {
                        "success": True,
                        "reason": (
                            "INVESTIGATION_COMPLETED"
                        ),
                        "data": result.data,
                    }

        except (
            ApplicationWorkflowError,
            TicketRepositoryError,
        ) as exc:

            return rejected(str(exc))

        except (sqlite3.Error, OSError):

            return rejected(
                "APPLICATION_STORAGE_FAILURE"
            )

        except (
            ValueError,
            TypeError,
            KeyError,
        ):

            return rejected(
                "INVALID_INVESTIGATION_CONTEXT"
            )

    def prepare_resolution(
        self,
        *,
        principal: AuthenticatedActor,
        session_tenant_id: str,
        ticket_id: str,
        report_text: str,
        retrieved_hits: list[dict],
    ) -> dict:

        return build_transactional_resolution_packet(
            repository=self.repository,
            principal=principal,
            session_tenant_id=session_tenant_id,
            ticket_id=ticket_id,
            report_text=report_text,
            retrieved_hits=retrieved_hits,
        )

    def _validate_approval_context(
        self,
        *,
        connection,
        packet,
        ticket_id,
        session_tenant_id,
    ):

        snapshot = self.repository._read_snapshot(
            connection,
            ticket_id,
            session_tenant_id,
        )

        if snapshot is None:
            raise ApplicationWorkflowError(
                "TICKET_NOT_FOUND_OR_ACCESS_DENIED"
            )

        ticket = snapshot["ticket"]

        if ticket["status"] != "open":
            raise ApplicationWorkflowError(
                "LIVE_TICKET_NOT_OPEN"
            )

        version = packet.get(
            "execution_ticket_version"
        )

        if type(version) is not int or version < 1:
            raise ApplicationWorkflowError(
                "INVALID_TICKET_VERSION"
            )

        if snapshot["version"] != version:
            raise ApplicationWorkflowError(
                "TICKET_VERSION_CONFLICT"
            )

        expected_context = {
            "version": CONTEXT_VERSION,
            "action": RESOLUTION_ACTION,
            "ticket_id": ticket_id,
            "tenant_id": session_tenant_id,
            "customer_id": ticket["customer_id"],
            "ticket_sha256": snapshot[
                "ticket_sha256"
            ],
        }

        if (
            packet_fingerprint(
                packet.get("resolution_context")
            )
            != packet_fingerprint(
                expected_context
            )
        ):
            raise ApplicationWorkflowError(
                "RESOLUTION_CONTEXT_MISMATCH"
            )

    def submit_approval(
        self,
        *,
        principal: AuthenticatedActor,
        session_tenant_id: str,
        approval_type: str,
        confirmed: bool,
        event: dict,
        claim_request: dict,
        packet: dict,
        packet_id: str,
    ) -> dict:

        def rejected(reason):

            return {
                "success": False,
                "reason": reason,
                "record": None,
                "ticket_updated": False,
            }

        try:

            self._validate_identity(
                principal,
                session_tenant_id,
            )

            if confirmed is not True:
                return rejected(
                    "EXPLICIT_CONFIRMATION_REQUIRED"
                )

            if approval_type not in (
                "CUSTOMER",
                "OPERATOR",
            ):
                return rejected(
                    "INVALID_APPROVAL_TYPE"
                )

            # Isolate request data from caller mutations.
            packet = deepcopy(packet)
            event = deepcopy(event)
            claim_request = deepcopy(claim_request)

            ticket_id = get_ticket_id(packet)

            with self.repository.transaction() as connection:

                with (
                    self.repository.bind_reader(
                        connection=connection
                    ),
                    self.approval_store.bind_reader(
                        connection=connection
                    ),
                ):

                    # Establish tenant scope before access.
                    snapshot = (
                        self.repository._read_snapshot(
                            connection,
                            ticket_id,
                            session_tenant_id,
                        )
                    )

                    if snapshot is None:
                        raise ApplicationWorkflowError(
                            "TICKET_NOT_FOUND_OR_ACCESS_DENIED"
                        )

                    self._authorize(
                        ticket_id,
                        principal,
                        approval_type,
                    )

                    self._validate_approval_context(
                        connection=connection,
                        packet=packet,
                        ticket_id=ticket_id,
                        session_tenant_id=session_tenant_id,
                    )

                    investigation = (
                        safe_run_investigation(
                            request_data={
                                "ticket_id": ticket_id,
                            },
                            session_tenant_id=session_tenant_id,
                        )
                    )

                    if not investigation.success:
                        raise ApplicationWorkflowError(
                            "LIVE_INVESTIGATION_FAILED"
                        )

                    account_error = (
                        _check_account_freshness(
                            packet,
                            investigation.data,
                        )
                    )

                    if account_error is not None:
                        raise ApplicationWorkflowError(
                            account_error
                        )

                    document_error = (
                        _check_document_freshness(
                            packet
                        )
                    )

                    if document_error is not None:
                        raise ApplicationWorkflowError(
                            document_error
                        )

                    result = self.approval_store._issue(
                        principal=principal,
                        approval_type=approval_type,
                        confirmed=confirmed,
                        event=event,
                        claim_request=claim_request,
                        packet=packet,
                        packet_id=packet_id,
                        _connection=connection,
                    )

                    if not result["success"]:
                        raise ApplicationWorkflowError(
                            result["reason"]
                        )

            # Return success only after commit.
            return result

        except (
            ApplicationWorkflowError,
            TicketRepositoryError,
        ) as exc:

            return rejected(str(exc))

        except (sqlite3.Error, OSError):

            return rejected(
                "APPLICATION_STORAGE_FAILURE"
            )

        except (
            ValueError,
            TypeError,
            KeyError,
            OverflowError,
        ):

            return rejected(
                "INVALID_APPROVAL_CONTEXT"
            )

    def resolve(
        self,
        *,
        principal: AuthenticatedActor,
        session_tenant_id: str,
        idempotency_key: str,
        event: dict,
        claim_request: dict,
        packet: dict,
        packet_id: str,
    ) -> dict:

        return self.executor.execute(
            principal=principal,
            session_tenant_id=session_tenant_id,
            idempotency_key=idempotency_key,
            event=event,
            claim_request=claim_request,
            packet=packet,
            packet_id=packet_id,
        )
