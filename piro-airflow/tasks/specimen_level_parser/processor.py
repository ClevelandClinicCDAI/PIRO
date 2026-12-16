"""Adaptation of the SpecimenDiagnosisProcessor."""

import logging

from piro_specimen_parser.processor.core import (
    BatchSummary,
    SpecimenDiagnosisProcessor,
)
from piro_specimen_parser.repository.errors import CaseNotFoundError

from tasks.specimen_level_parser.repository import (
    AirflowProcessingRepository,
)
from tasks.specimen_level_parser.runner import CaseOutcome

logger = logging.getLogger(__name__)


class AirflowSpecimenDiagnosisProcessor:
    """Wrapper class for the 'SpecimenDiagnosisProcessor'.

    Allows for case retries and adapts the interface to the
    'runner.run_specimen_processing()' function."""

    def __init__(
        self,
        processor: SpecimenDiagnosisProcessor,
        repository: AirflowProcessingRepository,
    ) -> None:
        self._processor: SpecimenDiagnosisProcessor = processor
        self._repository: AirflowProcessingRepository = repository

    def retry(self, case_id: int) -> CaseOutcome:
        with self._repository.retry_last_claim(case_id):
            return self.process(case_id)

    def process(self, case_id: int) -> CaseOutcome:
        try:
            summary: BatchSummary = self._processor.process_case(case_id)
        except CaseNotFoundError:
            logger.info(
                "Specimen source for case %s is no longer available.", case_id
            )
            return CaseOutcome(claimed=False)

        if summary.cases_claimed not in (0, 1):
            raise RuntimeError(
                "The parser claimed an unexpected number of cases."
            )
        if summary.cases_failed not in (0, 1):
            raise RuntimeError("The parser returned an invalid failure count.")
        if summary.cases_failed:
            logger.warning(
                "Specimen parsing attempt failed for case %s.", case_id
            )
        return CaseOutcome(
            claimed=summary.cases_claimed == 1,
            failed=summary.cases_failed == 1,
        )
