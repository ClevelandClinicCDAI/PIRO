from datetime import datetime, time, timezone
from unittest.mock import Mock

import pytest

from tasks.specimen_level_parser.specimen_parser_runner import (
    CandidateCase,
    CaseOutcome,
    RunLimits,
    run_specimen_processing,
)


class FakeSource:
    def __init__(self, recent=(), historical=()):
        self.pending = {
            "recent": list(recent),
            "historical": list(historical),
        }
        self.acknowledged = []

    def get_next_candidate_case(self, phase):
        return self.pending[phase][0] if self.pending[phase] else None

    def acknowledge(self, phase, candidate):
        assert self.pending[phase][0] == candidate
        self.pending[phase].pop(0)
        self.acknowledged.append((phase, candidate.case_id))


class FixedClock:
    def __init__(self, now):
        self.value = now

    def now(self):
        return self.value


def candidate(case_id):
    return CandidateCase(case_id, str(case_id))


@pytest.fixture
def clock():
    return FixedClock(datetime(2026, 12, 9, 6, tzinfo=timezone.utc))


def test_recent_cases_go_first_and_share_attempt_budget(clock):
    source = FakeSource(
        recent=[candidate(3), candidate(4)],
        historical=[candidate(1), candidate(2)],
    )
    processor = Mock()
    processor.process.return_value = CaseOutcome(claimed=True)
    summary = run_specimen_processing(
        source, processor, clock, RunLimits(max_attempts=3)
    )
    assert source.acknowledged == [
        ("recent", 3),
        ("recent", 4),
        ("historical", 1),
    ]
    assert summary.attempts == 3
    assert summary.stop_reason == "attempt_limit"


def test_skips_count_toward_scan_limit_but_not_attempt_limit(clock):
    source = FakeSource(recent=[candidate(1), candidate(2), candidate(3)])
    processor = Mock()
    processor.process.return_value = CaseOutcome(claimed=False)
    summary = run_specimen_processing(
        source, processor, clock, RunLimits(max_candidates=2)
    )
    assert summary.candidates == 2
    assert summary.attempts == 0
    assert not summary.recent_exhausted
    assert summary.stop_reason == "candidate_limit"
    assert source.pending["recent"] == [candidate(3)]


def test_failed_attempt_uses_budget_and_remains_visible(clock):
    source = FakeSource(recent=[candidate(1)])
    processor = Mock()
    processor.process.return_value = CaseOutcome(claimed=True, failed=True)
    summary = run_specimen_processing(
        source, processor, clock, RunLimits(max_case_attempts=1)
    )
    assert summary.attempts == 1
    assert summary.failures == 1
    assert summary.failed_attempts == 1
    assert summary.recent_exhausted and summary.historical_exhausted
    assert summary.stop_reason == "exhausted"


def test_retry_success_counts_attempts_but_not_final_failure(clock):
    source = FakeSource(recent=[candidate(1)])
    processor = Mock()
    processor.process.return_value = CaseOutcome(claimed=True, failed=True)
    processor.retry.side_effect = [
        CaseOutcome(claimed=True, failed=True),
        CaseOutcome(claimed=True),
    ]
    summary = run_specimen_processing(source, processor, clock, RunLimits())
    assert (summary.candidates, summary.attempts, summary.failed_attempts) == (
        1,
        3,
        2,
    )
    assert summary.failures == 0
    assert source.acknowledged == [("recent", 1)]
    assert processor.retry.call_count == 2


def test_retries_stop_at_case_limit_and_report_failure(clock):
    source = FakeSource(recent=[candidate(1)])
    processor = Mock()
    processor.process.return_value = CaseOutcome(claimed=True, failed=True)
    processor.retry.return_value = CaseOutcome(claimed=True, failed=True)
    summary = run_specimen_processing(
        source, processor, clock, RunLimits(max_case_attempts=2)
    )
    assert (summary.attempts, summary.failed_attempts, summary.failures) == (
        2,
        2,
        1,
    )
    processor.retry.assert_called_once_with(1)


def test_retries_respect_shared_attempt_budget(clock):
    source = FakeSource(recent=[candidate(1), candidate(2)])
    processor = Mock()
    processor.process.return_value = CaseOutcome(claimed=True, failed=True)
    processor.retry.return_value = CaseOutcome(claimed=True, failed=True)
    summary = run_specimen_processing(
        source, processor, clock, RunLimits(max_attempts=2)
    )
    assert (summary.attempts, summary.failures, summary.stop_reason) == (
        2,
        1,
        "attempt_limit",
    )
    assert source.acknowledged == [("recent", 1)]
    assert source.pending["recent"] == [candidate(2)]


def test_retries_stop_at_cutoff_and_acknowledge_failed_case(clock):
    source = FakeSource(recent=[candidate(1)])
    processor = Mock()
    processor.process.return_value = CaseOutcome(claimed=True, failed=True)
    clock.now = Mock(
        side_effect=[
            datetime(2026, 12, 9, 11, 59, tzinfo=timezone.utc),
            datetime(2026, 12, 9, 11, 59, tzinfo=timezone.utc),
            datetime(2026, 12, 9, 12, tzinfo=timezone.utc),
            datetime(2026, 12, 9, 12, tzinfo=timezone.utc),
        ]
    )
    summary = run_specimen_processing(source, processor, clock, RunLimits())
    assert (summary.attempts, summary.failures, summary.stop_reason) == (
        1,
        1,
        "cutoff",
    )
    processor.retry.assert_not_called()
    assert source.acknowledged == [("recent", 1)]


def test_unavailable_retry_preserves_original_failure(clock):
    source = FakeSource(recent=[candidate(1)])
    processor = Mock()
    processor.process.return_value = CaseOutcome(claimed=True, failed=True)
    processor.retry.return_value = CaseOutcome(claimed=False)
    summary = run_specimen_processing(source, processor, clock, RunLimits())
    assert (summary.attempts, summary.failed_attempts, summary.failures) == (
        1,
        1,
        1,
    )
    processor.retry.assert_called_once_with(1)


def test_processing_error_does_not_acknowledge_candidate(clock):
    source = FakeSource(recent=[candidate(1)])
    processor = Mock()
    processor.process.side_effect = RuntimeError("processing failed")
    with pytest.raises(RuntimeError, match="processing failed"):
        run_specimen_processing(source, processor, clock, RunLimits())
    assert source.pending["recent"] == [candidate(1)]
    assert source.acknowledged == []


@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 12, 9, 12, tzinfo=timezone.utc),
        datetime(2026, 7, 9, 11, tzinfo=timezone.utc),
    ],
)
def test_cutoff_uses_eastern_standard_and_daylight_time(now):
    source = FakeSource(recent=[candidate(1)])
    processor = Mock()
    summary = run_specimen_processing(
        source, processor, FixedClock(now), RunLimits()
    )
    assert summary.stop_reason == "cutoff"
    processor.process.assert_not_called()
    assert source.pending["recent"] == [candidate(1)]


def test_cutoff_is_rechecked_after_discovery(clock):
    source = FakeSource(recent=[candidate(1)])
    processor = Mock()
    clock.now = Mock(
        side_effect=[
            datetime(2026, 12, 9, 11, 59, tzinfo=timezone.utc),
            datetime(2026, 12, 9, 12, tzinfo=timezone.utc),
        ]
    )
    summary = run_specimen_processing(source, processor, clock, RunLimits())
    assert summary.stop_reason == "cutoff"
    processor.process.assert_not_called()
    assert source.acknowledged == []


def test_naive_clock_is_rejected():
    with pytest.raises(ValueError, match="timezone-aware"):
        run_specimen_processing(
            FakeSource(), Mock(), FixedClock(datetime(2026, 1, 1)), RunLimits()
        )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_attempts": 0},
        {"max_candidates": 0},
        {"max_case_attempts": 0},
        {"cutoff": time(tzinfo=timezone.utc)},
    ],
)
def test_invalid_limits_are_rejected(kwargs):
    with pytest.raises(ValueError):
        RunLimits(**kwargs)


def test_failed_outcome_must_represent_an_attempt():
    with pytest.raises(ValueError):
        CaseOutcome(claimed=False, failed=True)
