from contextlib import nullcontext
from unittest.mock import Mock

import pytest

pytest.importorskip("piro_specimen_parser")

from piro_specimen_parser.processor.core import BatchSummary  # noqa: E402
from piro_specimen_parser.repository.errors import (  # noqa: E402
    CaseBusyError,
    CaseNotFoundError,
)

from tasks.specimen_level_parser.processor import (  # noqa: E402
    AirflowSpecimenDiagnosisProcessor,
)
from tasks.specimen_level_parser.runner import (  # noqa: E402
    CaseOutcome,
)


def test_processed_case_reports_attempt_and_failure():
    parser = Mock()
    parser.process_case.return_value = BatchSummary(
        cases_claimed=1, cases_failed=1
    )
    result = AirflowSpecimenDiagnosisProcessor(parser, Mock()).process(42)
    assert result == CaseOutcome(claimed=True, failed=True)
    parser.process_case.assert_called_once_with(42)


def test_unavailable_source_is_skipped():
    parser = Mock()
    parser.process_case.side_effect = CaseNotFoundError("unavailable")
    assert AirflowSpecimenDiagnosisProcessor(parser, Mock()).process(
        42
    ) == CaseOutcome(False)


def test_busy_case_is_not_silently_discarded():
    parser = Mock()
    parser.process_case.side_effect = CaseBusyError("busy")
    with pytest.raises(CaseBusyError):
        AirflowSpecimenDiagnosisProcessor(parser, Mock()).process(42)


def test_retry_authorizes_only_the_wrapped_case_operation():
    parser = Mock()
    parser.process_case.return_value = BatchSummary(cases_claimed=1)
    repository = Mock()
    repository.retry_last_claim.return_value = nullcontext()
    result = AirflowSpecimenDiagnosisProcessor(parser, repository).retry(42)
    assert result == CaseOutcome(claimed=True)
    repository.retry_last_claim.assert_called_once_with(42)
    parser.process_case.assert_called_once_with(42)


@pytest.mark.parametrize(
    "summary",
    [BatchSummary(cases_claimed=2), BatchSummary(cases_failed=2)],
)
def test_invalid_parser_summary_is_not_accepted(summary):
    parser = Mock()
    parser.process_case.return_value = summary
    with pytest.raises(RuntimeError):
        AirflowSpecimenDiagnosisProcessor(parser, Mock()).process(42)
