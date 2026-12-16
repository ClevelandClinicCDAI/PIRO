"""Configure and run the optional specimen parser from an Airflow task."""

import logging
import time as time_module
import uuid
from dataclasses import dataclass
from datetime import datetime, time, timezone
from typing import Callable

from piro_specimen_parser import __version__ as parser_version
from piro_specimen_parser.configuration import Settings
from piro_specimen_parser.llm_client import LlmClient
from piro_specimen_parser.processor.core import SpecimenDiagnosisProcessor
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from tasks.specimen_level_parser.case_getter import (
    CandidateCaseGetter,
)
from tasks.specimen_level_parser.processor import (
    AirflowSpecimenDiagnosisProcessor,
)
from tasks.specimen_level_parser.repository import (
    AirflowProcessingRepository,
)
from tasks.specimen_level_parser.runner import (
    RunLimits,
    RunSummary,
    run_specimen_processing,
)

logger = logging.getLogger(__name__)

VariableReader = Callable[[str, str | None], str | None]


@dataclass(frozen=True)
class SpecimenRunConfiguration:
    """Defines configuration values for a run."""

    settings: Settings
    limits: RunLimits
    page_size: int
    overlap_minutes: int


def _required_variable(read_variable: VariableReader, name: str) -> str:
    """Retrieval and validation for required variables."""

    value: str | None = read_variable(name, None)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Airflow variable {name} must be configured.")
    return value.strip()


def _optional_variable(
    read_variable: VariableReader, name: str, default: str
) -> str:
    """Retrieval and validation for optional variables."""

    value: str | None = read_variable(name, default)
    if not isinstance(value, str):
        raise ValueError(f"Airflow variable {name} must be a string.")
    return value.strip()


def _optional_secret(read_variable: VariableReader, name: str) -> str:
    """Retrieval for optional secrets.

    Enforces string type for the secret."""

    value: str | None = read_variable(name, "")
    if not isinstance(value, str):
        raise ValueError(f"Airflow variable {name} must be a string.")
    return value


def load_run_configuration(
    read_variable: VariableReader,
    database: tuple[str, str, str, str, str],
) -> SpecimenRunConfiguration:
    """Set up configuration values for the run."""

    server: str
    instance: str
    database_name: str
    username: str
    password: str

    server, instance, database_name, username, password = database
    if not all((server, database_name, username, password)):
        raise ValueError(
            "PIRO database connection settings must be configured."
        )
    database_server: str = f"{server}\\{instance}" if instance else server

    provider: str = _optional_variable(
        read_variable, "SPECIMEN_PARSER_LLM_PROVIDER", "generic"
    ).lower()
    if provider not in ("generic", "azure"):
        raise ValueError(
            "Specimen parser LLM provider must be generic or azure."
        )
    api_version: str | None = (
        _optional_variable(
            read_variable, "SPECIMEN_PARSER_LLM_API_VERSION", ""
        )
        or None
    )
    if provider == "azure" and api_version is None:
        raise ValueError("Azure specimen parsing requires an LLM API version.")
    verify_text: str = _optional_variable(
        read_variable, "SPECIMEN_PARSER_LLM_VERIFY", "true"
    )
    verify: str | bool
    if verify_text.lower() == "true":
        verify = True
    elif verify_text.lower() == "false":
        verify = False
    elif verify_text:
        verify = verify_text
    else:
        raise ValueError("Specimen parser LLM verification cannot be empty.")

    # Note: arguments below may differ slightly from the Settings object's
    # attributes.  But Pydantic accepts these arguments without error.
    settings: Settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        PIRO_DB_SERVER=database_server,  # pyright: ignore[reportCallIssue]
        PIRO_DB_NAME=database_name,  # pyright: ignore[reportCallIssue]
        PIRO_DB_USER=username,  # pyright: ignore[reportCallIssue]
        PIRO_DB_PASSWORD=password,  # pyright: ignore[reportCallIssue]
        db_driver="ODBC Driver 18 for SQL Server",
        database_echo=False,
        LLM_BASE_URL=_required_variable(  # pyright: ignore[reportCallIssue]
            read_variable, "SPECIMEN_PARSER_LLM_URL"
        ),
        LLM_API_KEY=_optional_secret(  # pyright: ignore[reportCallIssue]
            read_variable, "SPECIMEN_PARSER_LLM_API_KEY"
        ),
        LLM_PROVIDER=provider,  # pyright: ignore[reportCallIssue]
        LLM_API_VERSION=api_version,  # pyright: ignore[reportCallIssue]
        llm_api_verify=verify,
        llm_request_timeout_seconds=int(
            _optional_variable(
                read_variable, "SPECIMEN_PARSER_LLM_TIMEOUT_SECONDS", "180"
            )
        ),
        LLM_MODEL=_required_variable(  # pyright: ignore[reportCallIssue]
            read_variable, "SPECIMEN_PARSER_LLM_MODEL"
        ),
        llm_model_version=_optional_variable(
            read_variable, "SPECIMEN_PARSER_LLM_MODEL_VERSION", ""
        )
        or None,
        prompt_version=_optional_variable(
            read_variable, "SPECIMEN_PARSER_PROMPT_VERSION", "v1"
        ),
        processor_version=parser_version,
        default_batch_size=100,
        max_retry_attempts=3,
        claim_stale_after_minutes=int(
            _optional_variable(
                read_variable, "SPECIMEN_PARSER_CLAIM_STALE_MINUTES", "60"
            )
        ),
        worker_id=f"airflow-{uuid.uuid4().hex}",
    )
    if settings.llm_request_timeout_seconds < 1:
        raise ValueError("Specimen parser LLM timeout must be positive.")
    if not settings.prompt_version:
        raise ValueError("Specimen parser prompt version cannot be empty.")

    limits = RunLimits(
        max_attempts=int(
            _optional_variable(
                read_variable, "SPECIMEN_PARSER_MAX_ATTEMPTS", "5000"
            )
        ),
        max_candidates=int(
            _optional_variable(
                read_variable, "SPECIMEN_PARSER_MAX_CANDIDATES", "20000"
            )
        ),
        cutoff=time.fromisoformat(
            _optional_variable(
                read_variable, "SPECIMEN_PARSER_CUTOFF_EASTERN", "07:00"
            )
        ),
        max_case_attempts=int(
            _optional_variable(
                read_variable, "SPECIMEN_PARSER_MAX_CASE_ATTEMPTS", "3"
            )
        ),
    )
    page_size: int = int(
        _optional_variable(
            read_variable, "SPECIMEN_PARSER_DISCOVERY_PAGE_SIZE", "100"
        )
    )
    if not 1 <= page_size <= 1000:
        raise ValueError("Discovery page size must be between 1 and 1000.")

    overlap_minutes: int = int(
        _optional_variable(
            read_variable, "SPECIMEN_PARSER_RECENT_OVERLAP_MINUTES", "5"
        )
    )
    if not 0 <= overlap_minutes <= 1440:
        raise ValueError("Recent overlap must be between 0 and 1440 minutes.")

    return SpecimenRunConfiguration(
        settings, limits, page_size, overlap_minutes
    )


class SystemClock:
    """UTC-based clock."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


def run_specimen_parser(
    engine: Engine,
    configuration: SpecimenRunConfiguration,
    dag_run_id: str,
    task_id: str,
) -> RunSummary:
    """Master function for specimen level parsing.

    Called from the Airflow task, this function performs the set up and tear
    down functionality needed for processing."""

    started: float = time_module.monotonic()
    settings: Settings = configuration.settings
    repository: AirflowProcessingRepository = AirflowProcessingRepository(
        lambda: Session(engine), dag_run_id, task_id
    )
    client: LlmClient = LlmClient(
        api_url=settings.llm_api_url,
        bearer_token=settings.llm_api_bearer_token,
        verify=settings.llm_api_verify,
        timeout_seconds=settings.llm_request_timeout_seconds,
        provider=settings.llm_provider,
        api_version=settings.llm_api_version,
    )
    processor: SpecimenDiagnosisProcessor = SpecimenDiagnosisProcessor(
        settings, repository, client
    )
    stale: int | None = repository.reconcile_stale_claims(
        settings.claim_stale_after_minutes
    )
    if stale:
        logger.warning(
            "Marked %s expired specimen parser claims as failed; "
            "manual intervention is required.",
            stale,
        )
    candidate_case_source: CandidateCaseGetter = CandidateCaseGetter(
        engine,
        configuration.page_size,
        overlap_minutes=configuration.overlap_minutes,
    )
    summary: RunSummary = run_specimen_processing(
        candidate_case_source,
        AirflowSpecimenDiagnosisProcessor(processor, repository),
        SystemClock(),
        configuration.limits,
    )
    logger.info(
        "Specimen run: candidates=%s attempts=%s failed_attempts=%s failures=%s "  # noqa:E501
        "recent_exhausted=%s historical_exhausted=%s stop_reason=%s "
        "elapsed_seconds=%.1f recent_case_processing_lag_in_seconds=%.1f",
        summary.candidates,
        summary.attempts,
        summary.failed_attempts,
        summary.failures,
        summary.recent_exhausted,
        summary.historical_exhausted,
        summary.stop_reason,
        time_module.monotonic() - started,
        candidate_case_source.recent_case_processing_lag_in_seconds,
    )
    if not summary.recent_exhausted:
        logger.warning(
            "Recent specimen backlog was not exhausted; inspect capacity, "
            "candidate limits, and the %s Eastern cutoff.",
            configuration.limits.cutoff,
        )
    if summary.failures:
        raise RuntimeError(
            f"{summary.failures} specimen cases failed; "
            "manual intervention is required."
        )
    return summary
