"""Contract tests for the Airflow-specific specimen claim adapter."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("piro_specimen_parser")

from piro_specimen_parser.repository.errors import CaseBusyError  # noqa: E402

from tasks.specimen_level_parser.repository import (  # noqa: E402
    AirflowProcessingRepository,
)


@pytest.fixture
def repository():
    session = MagicMock()
    session.__enter__.return_value = session
    session.execute.return_value.scalar_one.return_value = None
    session.execute.return_value.rowcount = 1
    repository = AirflowProcessingRepository(
        lambda: session, "scheduled__example", "process_specimens"
    )
    repository._lock_case = MagicMock()
    repository._read_source = MagicMock(return_value={"input_hash": "source"})
    repository._work_key = MagicMock(return_value="key")
    repository._active_work = MagicMock(return_value=[])
    repository._current_matches = MagicMock(return_value=False)
    repository._insert_work = MagicMock(return_value=12)
    repository._supersede_pending = MagicMock()
    repository._claim = MagicMock(
        return_value=SimpleNamespace(claim_token="token")
    )
    return repository, session


def test_new_case_is_claimed_and_attributed_in_claim_transaction(repository):
    repo, session = repository
    result = repo.claim_case(7, "worker", "config")
    assert result.claim_token == "token"
    repo._lock_case.assert_called_once_with(session, 7)
    repo._claim.assert_called_once_with(
        session, 12, 7, {"input_hash": "source"}, "worker", 1
    )
    params = session.execute.call_args_list[-1].args[1]
    assert params == {
        "run_id": "scheduled__example",
        "task_id": "process_specimens",
        "processing_id": 12,
        "claim_token": "token",
    }


def test_failed_input_does_not_create_an_automatic_retry(repository):
    repo, session = repository
    session.execute.return_value.scalar_one.return_value = 1
    assert repo.claim_case(7, "worker", "config") is None
    repo._insert_work.assert_not_called()
    repo._claim.assert_not_called()


def test_manually_requeued_newer_attempt_can_be_claimed(repository):
    repo, session = repository
    session.execute.return_value.scalar_one.return_value = 1
    repo._active_work.return_value = [
        {
            "StatusCode": "QUEUED",
            "WorkKey": "key",
            "SpecimenDiagnosisProcessingId": 15,
            "AttemptNumber": 2,
        }
    ]
    repo.claim_case(7, "worker", "config")
    repo._insert_work.assert_not_called()
    repo._claim.assert_called_once_with(
        session, 15, 7, {"input_hash": "source"}, "worker", 2
    )


def test_queued_attempt_not_newer_than_failure_is_not_retried(repository):
    repo, session = repository
    session.execute.return_value.scalar_one.return_value = 2
    repo._active_work.return_value = [
        {
            "StatusCode": "QUEUED",
            "WorkKey": "key",
            "SpecimenDiagnosisProcessingId": 15,
            "AttemptNumber": 2,
        }
    ]
    assert repo.claim_case(7, "worker", "config") is None
    repo._claim.assert_not_called()


def test_current_result_skips_and_supersedes_stale_queue(repository):
    repo, _ = repository
    repo._current_matches.return_value = True
    repo._active_work.return_value = [
        {
            "StatusCode": "QUEUED",
            "SpecimenDiagnosisProcessingId": 15,
        }
    ]
    assert repo.claim_case(7, "worker", "config") is None
    repo._supersede_pending.assert_called_once()
    repo._claim.assert_not_called()


def test_active_claim_is_not_superseded(repository):
    repo, _ = repository
    repo._active_work.return_value = [{"StatusCode": "PROCESSING"}]
    with pytest.raises(CaseBusyError):
        repo.claim_case(7, "worker", "config")
    repo._supersede_pending.assert_not_called()


def test_invalid_provenance_rolls_back_claim(repository):
    repo, session = repository
    session.execute.return_value.rowcount = 0
    with pytest.raises(RuntimeError, match="attribute"):
        repo.claim_case(7, "worker", "config")
    assert (
        session.begin.return_value.__exit__.call_args.args[0] is RuntimeError
    )


def test_forced_claim_is_forbidden(repository):
    repo, _ = repository
    with pytest.raises(ValueError, match="force"):
        repo.claim_case(7, "worker", "config", force=True)


def test_retry_requires_a_previous_claim_and_matching_case(repository):
    repo, _ = repository
    with pytest.raises(RuntimeError, match="No previous"):
        with repo.retry_last_claim(7):
            pass
    repo._last_claim = (SimpleNamespace(case_id=7), "key")
    with pytest.raises(RuntimeError, match="different"):
        with repo.retry_last_claim(8):
            pass


def test_retry_authorization_is_cleared_after_exception(repository):
    repo, _ = repository
    repo._last_claim = (SimpleNamespace(case_id=7), "key")
    with pytest.raises(RuntimeError, match="failure"):
        with repo.retry_last_claim(7):
            raise RuntimeError("failure")
    assert repo._retry_claim is None


def test_unsupported_version_fails_visibly():
    with patch(
        "tasks.specimen_level_parser.repository.parser_version",
        "0.4.0",
    ):
        with pytest.raises(RuntimeError, match="Unsupported"):
            AirflowProcessingRepository(lambda: None, "run", "task")  # type: ignore  # noqa:E501


@pytest.mark.parametrize(
    "run_id,task_id", [("", "task"), ("run", ""), ("x" * 251, "task")]
)
def test_invalid_provenance_is_rejected(run_id, task_id):
    with pytest.raises(ValueError):
        AirflowProcessingRepository(lambda: None, run_id, task_id)  # type: ignore  # noqa:E501
