"""Airflow-specific targeted claims for the optional specimen parser."""

import logging
from collections.abc import Callable

from sqlalchemy import text
from sqlalchemy.orm import Session

from piro_specimen_parser import __version__ as parser_version
from piro_specimen_parser.repository.errors import CaseBusyError
from piro_specimen_parser.repository.processing_repository import (
    ClaimedCase,
    ProcessingConfiguration,
    ProcessingRepository,
)

logger = logging.getLogger(__name__)


class AirflowSpecimenProcessingRepository(ProcessingRepository):
    """Preserve parser claim semantics without automatically retrying failures."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        dag_run_id: str,
        task_id: str,
    ) -> None:
        super().__init__(session_factory)
        if parser_version != "0.3.0":
            raise RuntimeError(
                f"Unsupported specimen parser version {parser_version}; "
                "this adapter requires version 0.3.0."
            )
        if not dag_run_id or len(dag_run_id) > 250:
            raise ValueError("Airflow DAG run ID must contain 1 to 250 characters.")
        if not task_id or len(task_id) > 250:
            raise ValueError("Airflow task ID must contain 1 to 250 characters.")
        self._dag_run_id = dag_run_id
        self._task_id = task_id

    def claim_case(
        self,
        case_id: int,
        worker_id: str,
        configuration: ProcessingConfiguration,
        *,
        force: bool = False,
    ) -> ClaimedCase | None:
        if force:
            raise ValueError("Scheduled specimen processing cannot force a retry.")

        with self._session_factory() as session, session.begin():
            self._lock_case(session, case_id)
            source = self._read_source(session, case_id)
            work_key = self._work_key(source, configuration)
            active = self._active_work(session, case_id)

            if any(row["StatusCode"] == "PROCESSING" for row in active):
                raise CaseBusyError(f"CaseId {case_id} is already being processed.")

            if self._current_matches(session, case_id, work_key):
                for row in active:
                    self._supersede_pending(
                        session, row["SpecimenDiagnosisProcessingId"], worker_id
                    )
                return None

            matching = next((row for row in active if row["WorkKey"] == work_key), None)
            latest_failure = session.execute(
                text("""
                    SELECT MAX(p.AttemptNumber)
                    FROM SpecimenDiagnosisProcessing p
                    JOIN SpecimenDiagnosisProcessingStatus s
                      ON s.SpecimenDiagnosisProcessingStatusId =
                         p.SpecimenDiagnosisProcessingStatusId
                    WHERE p.CaseId = :case_id
                      AND p.WorkKey = :work_key
                      AND s.Code = 'FAILED'
                """),
                {"case_id": case_id, "work_key": work_key},
            ).scalar_one()

            # Only a separately queued, newer attempt constitutes a manual retry.
            if latest_failure is not None and (
                matching is None or matching["AttemptNumber"] <= latest_failure
            ):
                logger.warning(
                    "Case %s has a failed specimen parsing attempt and requires "
                    "manual retry.",
                    case_id,
                )
                return None

            for row in active:
                if row is not matching:
                    self._supersede_pending(
                        session, row["SpecimenDiagnosisProcessingId"], worker_id
                    )

            if matching is None:
                processing_id = self._insert_work(
                    session, case_id, source, configuration, worker_id
                )
                attempt = 1
            else:
                processing_id = matching["SpecimenDiagnosisProcessingId"]
                attempt = matching["AttemptNumber"]

            claimed = self._claim(
                session, processing_id, case_id, source, worker_id, attempt
            )
            result = session.execute(
                text("""
                    UPDATE SpecimenDiagnosisProcessing
                    SET AirflowDagRunId = :run_id, AirflowTaskId = :task_id
                    WHERE SpecimenDiagnosisProcessingId = :processing_id
                      AND ClaimToken = :claim_token
                """),
                {
                    "run_id": self._dag_run_id,
                    "task_id": self._task_id,
                    "processing_id": processing_id,
                    "claim_token": claimed.claim_token,
                },
            )
            if result.rowcount != 1:
                raise RuntimeError("Could not attribute the claimed processing row.")
            return claimed
