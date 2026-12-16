"""Airflow-specific targeted claims for the optional specimen parser."""

import logging
from collections.abc import Callable, Generator
from contextlib import contextmanager

from sqlalchemy import text
from sqlalchemy.engine import Result
from sqlalchemy.orm import Session

from piro_specimen_parser.repository.errors import CaseBusyError
from piro_specimen_parser.repository.processing_repository import (
    ClaimedCase,
    ProcessingConfiguration,
    ProcessingRepository,
)

logger = logging.getLogger(__name__)


class AirflowProcessingRepository(ProcessingRepository):
    """
    Claim targeted work and restrict retries to the current case operation.
    """

    def __init__(
        self,
        session_factory: Callable[[], Session],
        dag_run_id: str,
        task_id: str,
    ) -> None:
        super().__init__(session_factory)

        if not dag_run_id or len(dag_run_id) > 250:
            raise ValueError(
                "Airflow DAG run ID must contain 1 to 250 characters."
            )
        if not task_id or len(task_id) > 250:
            raise ValueError(
                "Airflow task ID must contain 1 to 250 characters."
            )

        self._dag_run_id = dag_run_id
        self._task_id = task_id
        self._last_claim: tuple[ClaimedCase, str] | None = None
        self._retry_claim: tuple[ClaimedCase, str] | None = None

    @contextmanager
    def retry_last_claim(self, case_id: int) -> Generator[None, None, None]:
        """ContextManager for case retries.

        Used by the 'AirflowSpecimenDiagnosisProcessor'."""

        if self._retry_claim is not None or self._last_claim is None:
            raise RuntimeError(
                "No previous specimen claim is available for retry."
            )
        if self._last_claim[0].case_id != case_id:
            raise RuntimeError("Cannot retry a different specimen case.")
        self._retry_claim = self._last_claim

        try:
            yield
        finally:
            self._retry_claim = None

    def claim_case(
        self,
        case_id: int,
        worker_id: str,
        configuration: ProcessingConfiguration,
        *,
        force: bool = False,
    ) -> ClaimedCase | None:
        if force:
            raise ValueError(
                "Scheduled specimen processing cannot force a retry."
            )

        with self._session_factory() as session, session.begin():
            self._lock_case(session, case_id)
            source = self._read_source(session, case_id)
            work_key = self._work_key(source, configuration)
            active = self._active_work(session, case_id)
            retry_claim = self._retry_claim

            if retry_claim is not None and (
                retry_claim[0].case_id != case_id or retry_claim[1] != work_key
            ):
                logger.warning(
                    "Case %s changed before its specimen retry; skipping retry.",  # noqa:E501
                    case_id,
                )
                return None

            if any(row["StatusCode"] == "PROCESSING" for row in active):
                raise CaseBusyError(
                    f"CaseId {case_id} is already being processed."
                )

            if self._current_matches(session, case_id, work_key):
                for row in active:
                    self._supersede_pending(
                        session,
                        row["SpecimenDiagnosisProcessingId"],
                        worker_id,
                    )
                return None

            matching = next(
                (row for row in active if row["WorkKey"] == work_key), None
            )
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

            retry_attempt = None
            if retry_claim is not None:
                previous = retry_claim[0]
                eligible = session.execute(
                    text("""
                        SELECT COUNT(*)
                        FROM SpecimenDiagnosisProcessing p
                        JOIN SpecimenDiagnosisProcessingStatus s
                          ON s.SpecimenDiagnosisProcessingStatusId =
                             p.SpecimenDiagnosisProcessingStatusId
                        WHERE p.SpecimenDiagnosisProcessingId = :processing_id
                          AND p.CaseId = :case_id AND p.WorkKey = :work_key
                          AND p.AttemptNumber = :attempt
                          AND p.AirflowDagRunId = :run_id
                          AND p.AirflowTaskId = :task_id AND s.Code = 'FAILED'
                          AND NOT EXISTS (
                              SELECT 1 FROM SpecimenDiagnosisProcessing newer
                              WHERE newer.CaseId = p.CaseId
                                AND newer.SpecimenDiagnosisProcessingId >
                                    p.SpecimenDiagnosisProcessingId
                          )
                    """),
                    {
                        "processing_id": previous.processing_id,
                        "case_id": case_id,
                        "work_key": work_key,
                        "attempt": previous.attempt_number,
                        "run_id": self._dag_run_id,
                        "task_id": self._task_id,
                    },
                ).scalar_one()
                if (
                    not eligible
                    or active
                    or latest_failure != previous.attempt_number
                ):
                    logger.warning(
                        "Case %s no longer has the expected failed claim; "
                        "skipping specimen retry.",
                        case_id,
                    )
                    return None
                retry_attempt = previous.attempt_number + 1

            # Only an explicitly authorized retry or a manually queued newer
            # attempt may follow a failed work key.
            if (
                latest_failure is not None
                and (
                    matching is None
                    or matching["AttemptNumber"] <= latest_failure
                )
                and retry_attempt is None
            ):
                logger.warning(
                    "Case %s has a failed specimen parsing attempt and requires "  # noqa:E501
                    "manual retry.",
                    case_id,
                )
                return None

            for row in active:
                if row is not matching:
                    self._supersede_pending(
                        session,
                        row["SpecimenDiagnosisProcessingId"],
                        worker_id,
                    )

            if matching is None:
                attempt = retry_attempt if retry_attempt is not None else 1
                processing_id = self._insert_work(
                    session, case_id, source, configuration, worker_id, attempt
                )
            else:
                processing_id = matching["SpecimenDiagnosisProcessingId"]
                attempt = matching["AttemptNumber"]

            claimed = self._claim(
                session, processing_id, case_id, source, worker_id, attempt
            )
            result: Result = session.execute(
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
            if result.rowcount != 1:  # type: ignore
                raise RuntimeError(
                    "Could not attribute the claimed processing row."
                )
        self._last_claim = (claimed, work_key)
        return claimed
