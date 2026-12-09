"""Bounded, recent-first orchestration independent of Airflow and SQL."""

import logging
from dataclasses import dataclass
from datetime import datetime, time
from typing import Protocol
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CandidateCase:
    case_id: int
    cursor: str


@dataclass(frozen=True)
class CaseOutcome:
    claimed: bool
    failed: bool = False

    def __post_init__(self) -> None:
        if self.failed and not self.claimed:
            raise ValueError(
                "A failed processing attempt must have been claimed."
            )


@dataclass(frozen=True)
class RunLimits:
    max_attempts: int = 5000
    max_candidates: int = 20000
    cutoff: time = time(7)
    max_case_attempts: int = 3

    def __post_init__(self) -> None:
        if (
            self.max_attempts < 1
            or self.max_candidates < 1
            or self.max_case_attempts < 1
        ):
            raise ValueError("Attempt and candidate limits must be positive.")
        if self.cutoff.tzinfo is not None:
            raise ValueError("Cutoff must be a local Eastern time.")


@dataclass
class RunSummary:
    candidates: int = 0
    attempts: int = 0
    failures: int = 0
    failed_attempts: int = 0
    recent_exhausted: bool = False
    historical_exhausted: bool = False
    stop_reason: str = ""


class CandidateSource(Protocol):
    def next_candidate(self, phase: str) -> CandidateCase | None:
        """Return the next candidate without committing its cursor."""

    def acknowledge(self, phase: str, candidate: CandidateCase) -> None:
        """Persist the cursor after the candidate was safely handled."""


class CaseProcessor(Protocol):
    def process(self, case_id: int) -> CaseOutcome:
        """
        Process or skip a case; propagate errors that require rediscovery.
        """
        ...

    def retry(self, case_id: int) -> CaseOutcome:
        """Retry the exact failed claim from this case operation."""
        ...


class Clock(Protocol):
    def now(self) -> datetime:
        """Return a timezone-aware timestamp."""
        ...


def _past_cutoff(clock: Clock, cutoff: time) -> bool:
    now = clock.now()
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError(
            "The specimen processing clock must be timezone-aware."
        )
    return now.astimezone(EASTERN).time() >= cutoff


def run_specimen_processing(
    source: CandidateSource,
    processor: CaseProcessor,
    clock: Clock,
    limits: RunLimits,
) -> RunSummary:
    summary = RunSummary()

    for phase in ("recent", "historical"):
        while True:
            if _past_cutoff(clock, limits.cutoff):
                summary.stop_reason = "cutoff"
                return summary
            if summary.attempts >= limits.max_attempts:
                summary.stop_reason = "attempt_limit"
                return summary
            if summary.candidates >= limits.max_candidates:
                summary.stop_reason = "candidate_limit"
                return summary

            candidate = source.next_candidate(phase)
            if candidate is None:
                if phase == "recent":
                    summary.recent_exhausted = True
                else:
                    summary.historical_exhausted = True
                break

            if _past_cutoff(clock, limits.cutoff):
                summary.stop_reason = "cutoff"
                return summary
            outcome = processor.process(candidate.case_id)
            summary.candidates += 1
            summary.attempts += int(outcome.claimed)
            summary.failed_attempts += int(outcome.failed)
            case_attempts = int(outcome.claimed)
            failed = outcome.failed
            while (
                failed
                and case_attempts < limits.max_case_attempts
                and summary.attempts < limits.max_attempts
                and not _past_cutoff(clock, limits.cutoff)
            ):
                logger.info(
                    "Retrying specimen parsing for case %s (attempt %s of %s).",  # noqa: E501
                    candidate.case_id,
                    case_attempts + 1,
                    limits.max_case_attempts,
                )
                outcome = processor.retry(candidate.case_id)
                summary.attempts += int(outcome.claimed)
                summary.failed_attempts += int(outcome.failed)
                case_attempts += int(outcome.claimed)
                if not outcome.claimed:
                    break
                failed = outcome.failed
            if failed:
                summary.failures += 1
                logger.error(
                    "Specimen parsing failed for case %s after %s attempt(s) "
                    "in this run; manual intervention is required.",
                    candidate.case_id,
                    case_attempts,
                )
            source.acknowledge(phase, candidate)

    summary.stop_reason = "exhausted"
    return summary
