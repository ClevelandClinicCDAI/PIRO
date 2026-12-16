"""Opt-in SQL Server tests, restricted to a newly created local container."""

import os
import json
import re
import secrets
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from itertools import count
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import URL, create_engine, text
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.orm import Session

pytest.importorskip("piro_specimen_parser")

from piro_specimen_parser.repository.errors import CaseBusyError  # noqa: E402
from piro_specimen_parser.processor.core import (  # noqa: E402
    SpecimenDiagnosisProcessor,
)
from piro_specimen_parser.repository.processing_repository import (  # noqa: E402, E501
    ProcessingConfiguration,
)

from tasks.specimen_level_parser.repository import (  # noqa: E402
    AirflowProcessingRepository,
)
from tasks.specimen_level_parser.case_getter import (  # noqa: E402
    CandidateCaseGetter,
)
from tasks.specimen_level_parser.processor import (  # noqa: E402
    AirflowSpecimenDiagnosisProcessor,
)
from tasks.specimen_level_parser.runner import (  # noqa: E402
    CandidateCase,
    RunLimits,
    run_specimen_processing,
)
from tasks.specimen_level_parser import service  # noqa: E402

pytestmark = pytest.mark.skipif(
    os.environ.get("PIRO_SPECIMEN_SQL_CONTAINER_TEST") != "1",
    reason="Requires explicit opt-in to a disposable local SQL Server container.",  # noqa:E501
)

CONFIGURATION = ProcessingConfiguration("v1", "test-model", None, "0.3.0")


@pytest.fixture(scope="module")
def sql_engine():
    sql_root_value = os.environ.get("PIRO_SPECIMEN_SQL_ROOT")
    if not sql_root_value:
        pytest.fail(
            "PIRO_SPECIMEN_SQL_ROOT must point to the parser SQL directory."
        )
    sql_root = Path(sql_root_value).resolve()
    if not (
        sql_root / "Table" / "dbo.SpecimenDiagnosisProcessing.Table.sql"
    ).is_file():
        pytest.fail(
            "PIRO_SPECIMEN_SQL_ROOT does not contain the parser schema."
        )

    password = "Synthetic1!" + secrets.token_urlsafe(24)
    container_name = "piro-specimen-test-" + uuid4().hex
    environment = os.environ.copy()
    environment["MSSQL_SA_PASSWORD"] = password
    container_id = None
    engine = None
    admin = None
    try:
        container_id = subprocess.run(
            [
                "docker",
                "run",
                "--detach",
                "--pull=never",
                "--name",
                container_name,
                "--publish",
                "127.0.0.1::1433",
                "--env",
                "ACCEPT_EULA=Y",
                "--env",
                "MSSQL_SA_PASSWORD",
                "mcr.microsoft.com/mssql/server:2022-latest",
            ],
            env=environment,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        port_result = subprocess.run(
            ["docker", "port", container_id, "1433/tcp"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        port = int(port_result.rsplit(":", 1)[1])
        dialect = os.environ.get("PIRO_SPECIMEN_SQL_TEST_DIALECT", "pyodbc")
        if dialect == "pyodbc":
            query = {
                "driver": os.environ.get(
                    "PIRO_SPECIMEN_SQL_TEST_DRIVER",
                    "ODBC Driver 17 for SQL Server",
                ),
                "TrustServerCertificate": "yes",
            }
        elif dialect == "pymssql":
            query = {}
        else:
            pytest.fail("SQL test dialect must be pyodbc or pymssql.")
        deadline = time.monotonic() + 120
        while True:
            logs = subprocess.run(
                ["docker", "logs", container_id],
                check=True,
                capture_output=True,
                text=True,
            )
            if "SQL Server is now ready for client connections" in (
                logs.stdout + logs.stderr
            ):
                break
            if time.monotonic() >= deadline:
                pytest.fail("The disposable SQL Server did not become ready.")
            time.sleep(2)
        url = URL.create(
            f"mssql+{dialect}",
            username="sa",
            password=password,
            host="127.0.0.1",
            port=port,
            database="master",
            query=query,
        )
        connect_args = {"timeout": 10}
        if dialect == "pymssql":
            connect_args["login_timeout"] = 3
        admin = create_engine(
            url, isolation_level="AUTOCOMMIT", connect_args=connect_args
        )
        deadline = time.monotonic() + 120
        while True:
            try:
                with admin.connect() as connection:
                    connection.exec_driver_sql(
                        "CREATE DATABASE SpecimenAirflowTest"
                    )
                break
            except (InterfaceError, OperationalError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(2)

        engine = create_engine(
            url.set(database="SpecimenAirflowTest"),
            connect_args=connect_args,
        )
        with engine.begin() as connection:
            connection.exec_driver_sql("""
                CREATE TABLE CaseType (CaseTypeId int PRIMARY KEY,
                    ReviewType varchar(100));
                CREATE TABLE CaseStatus (CaseStatusId int PRIMARY KEY,
                    Code varchar(50), ShortName varchar(100));
                CREATE TABLE [Case] (CaseId int PRIMARY KEY, CaseTypeId int,
                    AccessionDate datetime, CaseStatusId int,
                    CreateDate datetime, UpdateDate datetime);
                CREATE TABLE CommentType (CommentTypeId int PRIMARY KEY,
                    Code varchar(50));
                CREATE TABLE CaseComment (CaseCommentId int PRIMARY KEY,
                    CaseId int, CommentTypeId int, Text nvarchar(max),
                    CreateDate datetime, UpdateDate datetime,
                    RefLabCompName varchar(100) NULL);
                CREATE TABLE Specimen (SpecimenId int PRIMARY KEY, CaseId int,
                    SpecimenNumber varchar(100), IsActive bit,
                    CreateDate datetime, UpdateDate datetime);
                CREATE TABLE ApplicationConfiguration (
                    ApplicationConfigurationId int IDENTITY PRIMARY KEY,
                    ConfigName varchar(100) NOT NULL,
                    ConfigValue varchar(max) NOT NULL, IsActive bit NOT NULL,
                    CreateDate datetime NOT NULL, CreateBy varchar(100) NOT NULL,
                    UpdateDate datetime NULL, UpdateBy varchar(100) NULL);
            """)  # noqa:E501
            for directory, filename in (
                ("Table", "dbo.SpecimenDiagnosisProcessingStatus.Table.sql"),
                ("Table", "dbo.SpecimenDiagnosisMatchMethod.Table.sql"),
                (
                    "Migration",
                    "dbo.Specimen.AddCaseCompositeKey.Migration.sql",
                ),
                ("Table", "dbo.SpecimenDiagnosisProcessing.Table.sql"),
                ("Table", "dbo.SpecimenDiagnosis.Table.sql"),
                ("Table", "dbo.SpecimenDiagnosisSearch.Table.sql"),
                ("Seed", "SpecimenDiagnosisProcessingStatus.Seed.sql"),
                ("Seed", "SpecimenDiagnosisMatchMethod.Seed.sql"),
            ):
                script = (sql_root / directory / filename).read_text(
                    encoding="utf-8-sig"
                )
                for statement in re.split(r"(?im)^GO\s*$", script):
                    if statement.strip():
                        connection.exec_driver_sql(statement)
            connection.exec_driver_sql("""
                INSERT INTO CaseType VALUES (1, 'Routine');
                INSERT INTO CaseStatus VALUES (7, 'Signed Out', 'Signed Out');
                INSERT INTO CommentType VALUES (1, 'FINAL');
            """)
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        if admin is not None:
            admin.dispose()
        if container_id:
            subprocess.run(
                ["docker", "rm", "--force", container_id],
                check=True,
                capture_output=True,
            )


@pytest.fixture
def case_id(sql_engine):
    case_id = next(case_ids)
    with sql_engine.begin() as connection:
        connection.execute(
            text("""
                INSERT INTO [Case] VALUES
                    (:case_id, 1, NULL, 7, DATEADD(day, -1, GETDATE()), NULL);
                INSERT INTO CaseComment VALUES
                    (:case_id, :case_id, 1, 'A. Benign tissue.',
                     DATEADD(day, -1, GETDATE()), NULL, NULL);
                INSERT INTO Specimen VALUES
                    (:case_id, :case_id, 'A', 1,
                     DATEADD(day, -1, GETDATE()), NULL);
            """),
            {"case_id": case_id},
        )
    return case_id


case_ids = count(100)


@pytest.fixture
def repo(sql_engine):
    return AirflowProcessingRepository(
        lambda: Session(sql_engine), "test-run", "test-task"
    )


def test_claim_attribution_and_manual_retry(repo, sql_engine, case_id):
    claim = repo.claim_case(case_id, "worker", CONFIGURATION)
    with sql_engine.connect() as connection:
        row = (
            connection.execute(
                text("""
                SELECT AirflowDagRunId, AirflowTaskId, ClaimToken
                FROM SpecimenDiagnosisProcessing
                WHERE SpecimenDiagnosisProcessingId = :id
            """),
                {"id": claim.processing_id},
            )
            .mappings()
            .one()
        )
    assert row["AirflowDagRunId"] == "test-run"
    assert row["AirflowTaskId"] == "test-task"
    assert str(row["ClaimToken"]).lower() == claim.claim_token.lower()

    repo.save_failure(
        claim.processing_id,
        "worker",
        "TEST",
        "Synthetic failure",
        claim_token=claim.claim_token,
    )
    assert repo.claim_case(case_id, "worker", CONFIGURATION) is None
    assert repo.requeue_failed(3, "operator") == 1
    retry = repo.claim_case(case_id, "worker", CONFIGURATION)
    assert retry.attempt_number == 2
    assert retry.processing_id != claim.processing_id


def test_targeted_retries_preserve_history_and_do_not_restart_next_run(
    repo, sql_engine, case_id
):
    claims = []
    for index in range(3):
        if index == 0:
            claim = repo.claim_case(case_id, "worker", CONFIGURATION)
        else:
            with repo.retry_last_claim(case_id):
                claim = repo.claim_case(case_id, "worker", CONFIGURATION)
        claims.append(claim)
        repo.save_failure(
            claim.processing_id,
            "worker",
            "TEST",
            "Synthetic failure",
            claim_token=claim.claim_token,
        )

    assert [claim.attempt_number for claim in claims] == [1, 2, 3]
    with sql_engine.connect() as connection:
        rows = (
            connection.execute(
                text("""
                SELECT p.AttemptNumber, p.AirflowDagRunId, p.AirflowTaskId, s.Code
                FROM SpecimenDiagnosisProcessing p
                JOIN SpecimenDiagnosisProcessingStatus s
                  ON s.SpecimenDiagnosisProcessingStatusId =
                     p.SpecimenDiagnosisProcessingStatusId
                WHERE p.CaseId = :case_id ORDER BY p.AttemptNumber
            """),  # noqa:E501
                {"case_id": case_id},
            )
            .mappings()
            .all()
        )
    assert [(row["AttemptNumber"], row["Code"]) for row in rows] == [
        (1, "FAILED"),
        (2, "FAILED"),
        (3, "FAILED"),
    ]
    assert all(row["AirflowDagRunId"] == "test-run" for row in rows)
    assert all(row["AirflowTaskId"] == "test-task" for row in rows)
    next_run = AirflowProcessingRepository(
        lambda: Session(sql_engine), "next-run", "test-task"
    )
    assert next_run.claim_case(case_id, "worker", CONFIGURATION) is None
    with pytest.raises(RuntimeError, match="No previous"):
        with next_run.retry_last_claim(case_id):
            pass


def test_real_processor_failures_are_retried_and_persisted(
    repo, sql_engine, case_id, monkeypatch, caplog
):
    variables = {
        "SPECIMEN_PARSER_LLM_URL": "https://llm.invalid",
        "SPECIMEN_PARSER_LLM_MODEL": "test-model",
    }
    configuration = service.load_run_configuration(
        lambda name, default: variables.get(name, default),
        ("server", "", "database", "user", "password"),
    )
    parser = SpecimenDiagnosisProcessor(configuration.settings, repo, None)

    def fail_processing(claimed, check_claim):
        raise ValueError("Synthetic processing error")

    monkeypatch.setattr(parser, "_process_claimed_case", fail_processing)

    class Source:
        def __init__(self):
            self.pending = CandidateCase(case_id, "cursor")

        def get_next_candidate_case(self, phase):
            return self.pending if phase == "recent" else None

        def acknowledge(self, phase, candidate):
            assert phase == "recent" and candidate == self.pending
            self.pending = None

    class Clock:
        def now(self):
            return datetime(2026, 12, 9, 6, tzinfo=timezone.utc)

    source = Source()
    summary = run_specimen_processing(
        source,
        AirflowSpecimenDiagnosisProcessor(parser, repo),
        Clock(),
        RunLimits(),
    )
    assert (summary.attempts, summary.failed_attempts, summary.failures) == (
        3,
        3,
        1,
    )
    assert source.pending is None
    assert f"Specimen parsing failed for case {case_id}" in caplog.text
    with sql_engine.connect() as connection:
        rows = (
            connection.execute(
                text("""
                SELECT p.AttemptNumber, p.AirflowDagRunId, s.Code
                FROM SpecimenDiagnosisProcessing p
                JOIN SpecimenDiagnosisProcessingStatus s
                  ON s.SpecimenDiagnosisProcessingStatusId =
                     p.SpecimenDiagnosisProcessingStatusId
                WHERE p.CaseId = :case_id ORDER BY p.AttemptNumber
            """),
                {"case_id": case_id},
            )
            .mappings()
            .all()
        )
    assert [
        (row["AttemptNumber"], row["Code"], row["AirflowDagRunId"])
        for row in rows
    ] == [
        (1, "FAILED", "test-run"),
        (2, "FAILED", "test-run"),
        (3, "FAILED", "test-run"),
    ]


def test_real_processor_can_succeed_after_recorded_failure(
    repo, sql_engine, case_id, monkeypatch
):
    variables = {
        "SPECIMEN_PARSER_LLM_URL": "https://llm.invalid",
        "SPECIMEN_PARSER_LLM_MODEL": "test-model",
    }
    configuration = service.load_run_configuration(
        lambda name, default: variables.get(name, default),
        ("server", "", "database", "user", "password"),
    )

    class SyntheticLlm:
        def parse_specimen_diagnoses(self, **kwargs):
            return json.dumps(
                {
                    "case_id": case_id,
                    "specimen_diagnoses": [
                        {
                            "specimen_label": "A",
                            "diagnosis_text": "Benign tissue.",
                        }
                    ],
                }
            )

    parser = SpecimenDiagnosisProcessor(
        configuration.settings, repo, SyntheticLlm()
    )
    process_claimed = parser._process_claimed_case
    calls = 0

    def fail_once(claimed, check_claim):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ValueError("Synthetic processing error")
        return process_claimed(claimed, check_claim)

    monkeypatch.setattr(parser, "_process_claimed_case", fail_once)
    processor = AirflowSpecimenDiagnosisProcessor(parser, repo)
    assert processor.process(case_id).failed
    retry = processor.retry(case_id)
    assert retry.claimed and not retry.failed
    with sql_engine.connect() as connection:
        rows = (
            connection.execute(
                text("""
                SELECT p.AttemptNumber, p.IsCurrent, s.Code
                FROM SpecimenDiagnosisProcessing p
                JOIN SpecimenDiagnosisProcessingStatus s
                  ON s.SpecimenDiagnosisProcessingStatusId =
                     p.SpecimenDiagnosisProcessingStatusId
                WHERE p.CaseId = :case_id ORDER BY p.AttemptNumber
            """),
                {"case_id": case_id},
            )
            .mappings()
            .all()
        )
    assert rows[0]["Code"] == "FAILED"
    assert rows[1]["Code"] in ("COMPLETED", "COMPLETED_WITH_WARNINGS")
    assert rows[1]["AttemptNumber"] == 2 and rows[1]["IsCurrent"]


def test_retry_does_not_claim_changed_input(repo, sql_engine, case_id):
    claim = repo.claim_case(case_id, "worker", CONFIGURATION)
    repo.save_failure(
        claim.processing_id,
        "worker",
        "TEST",
        "Synthetic failure",
        claim_token=claim.claim_token,
    )
    with sql_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE CaseComment SET Text='A. Changed.' WHERE CaseId=:case_id"  # noqa:E501
            ),
            {"case_id": case_id},
        )
    with repo.retry_last_claim(case_id):
        assert repo.claim_case(case_id, "worker", CONFIGURATION) is None
    changed = repo.claim_case(case_id, "worker", CONFIGURATION)
    assert changed.attempt_number == 1
    assert changed.processing_id != claim.processing_id


def test_retry_does_not_override_a_newer_manual_claim(
    repo, sql_engine, case_id
):
    claim = repo.claim_case(case_id, "worker", CONFIGURATION)
    repo.save_failure(
        claim.processing_id,
        "worker",
        "TEST",
        "Synthetic failure",
        claim_token=claim.claim_token,
    )
    # Create a separately queued attempt using the parser's supported method.
    # Other failed test cases may also be requeued by this global operation.
    assert repo.requeue_failed(3, "operator") >= 1
    with repo.retry_last_claim(case_id):
        assert repo.claim_case(case_id, "worker", CONFIGURATION) is None
    manual = repo.claim_case(case_id, "worker", CONFIGURATION)
    assert manual.attempt_number == 2
    assert manual.processing_id != claim.processing_id


def test_concurrent_claims_only_allow_one_owner(repo, case_id):
    barrier = Barrier(2)

    def claim(worker):
        barrier.wait()
        try:
            return repo.claim_case(case_id, worker, CONFIGURATION)
        except CaseBusyError:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(claim, ("worker-one", "worker-two")))
    assert sum(result is not None for result in results) == 1


def test_changed_input_after_failure_creates_new_attempt(
    repo, sql_engine, case_id
):
    claim = repo.claim_case(case_id, "worker", CONFIGURATION)
    repo.save_failure(
        claim.processing_id,
        "worker",
        "TEST",
        "Synthetic failure",
        claim_token=claim.claim_token,
    )
    with sql_engine.begin() as connection:
        connection.execute(
            text("""
                UPDATE CaseComment
                   SET Text = 'A. A changed synthetic diagnosis.',
                       UpdateDate = GETDATE()
                 WHERE CaseId = :case_id
            """),
            {"case_id": case_id},
        )
    updated = repo.claim_case(case_id, "worker", CONFIGURATION)
    assert updated.processing_id != claim.processing_id
    assert updated.attempt_number == 1


def test_discovery_recovers_unacknowledged_recent_change(sql_engine, case_id):
    name = "test-" + uuid4().hex
    CandidateCaseGetter(sql_engine, page_size=1, state_name=name)
    with sql_engine.begin() as connection:
        connection.exec_driver_sql("WAITFOR DELAY '00:00:00.020'")
        connection.execute(
            text(
                "UPDATE [Case] SET UpdateDate=GETDATE() WHERE CaseId=:case_id"
            ),
            {"case_id": case_id},
        )
    source = CandidateCaseGetter(sql_engine, page_size=1, state_name=name)
    first = source.get_next_candidate_case("recent")
    assert first is not None
    assert first.case_id == case_id

    restarted = CandidateCaseGetter(sql_engine, page_size=1, state_name=name)
    assert restarted.get_next_candidate_case("recent") == first
    restarted.acknowledge("recent", first)
    assert restarted.get_next_candidate_case("recent") is None


def test_historical_discovery_includes_null_accession_and_persists_cursor(
    sql_engine, case_id
):
    name = "test-" + uuid4().hex
    source = CandidateCaseGetter(sql_engine, page_size=1, state_name=name)
    with sql_engine.connect() as connection:
        expected = (
            connection.execute(
                text(
                    "SELECT CaseId FROM [Case] WHERE CaseId > 0 ORDER BY CaseId DESC"  # noqa:E501
                )
            )
            .scalars()
            .all()
        )
    assert case_id in expected

    first = source.get_next_candidate_case("historical")
    assert first is not None
    assert first.case_id == expected[0]
    assert source.get_next_candidate_case("historical") == first
    source.acknowledge("historical", first)
    with sql_engine.connect() as connection:
        stored = connection.execute(
            text(
                "SELECT ConfigValue FROM ApplicationConfiguration WHERE ConfigName=:name"  # noqa:E501
            ),
            {"name": name},
        ).scalar_one()
    state = json.loads(stored)
    assert state["version"] == 1
    assert state["historical_cursor"] == first.case_id
    restarted = CandidateCaseGetter(sql_engine, page_size=1, state_name=name)
    processed = [first.case_id]
    while True:
        candidate = restarted.get_next_candidate_case("historical")
        if candidate is None:
            break
        processed.append(candidate.case_id)
        restarted.acknowledge("historical", candidate)
    assert processed == expected

    next_sweep = CandidateCaseGetter(sql_engine, page_size=2, state_name=name)
    assert (
        next_sweep.get_next_candidate_case("historical").case_id == expected[0]  # type: ignore  # noqa:E501
    )


def test_new_higher_case_does_not_restart_partial_historical_sweep(
    sql_engine, case_id
):
    name = "test-" + uuid4().hex
    source = CandidateCaseGetter(sql_engine, page_size=1, state_name=name)
    first = source.get_next_candidate_case("historical")
    assert first is not None
    assert first.case_id == case_id
    source.acknowledge("historical", first)
    new_case_id = 2147483647
    with sql_engine.begin() as connection:
        connection.execute(
            text("""
                INSERT INTO [Case]
                    VALUES (:case_id, 1, NULL, 7, GETDATE(), NULL)
            """),
            {"case_id": new_case_id},
        )
    try:
        restarted = CandidateCaseGetter(
            sql_engine, page_size=1, state_name=name
        )
        seen = []
        while True:
            candidate = restarted.get_next_candidate_case("historical")
            if candidate is None:
                break
            seen.append(candidate.case_id)
            restarted.acknowledge("historical", candidate)
        assert all(candidate_id < first.case_id for candidate_id in seen)
        next_sweep = CandidateCaseGetter(
            sql_engine, page_size=1, state_name=name
        )
        assert (
            next_sweep.get_next_candidate_case("historical").case_id  # type: ignore  # noqa:E501
            == new_case_id
        )
    finally:
        with sql_engine.begin() as connection:
            connection.execute(
                text("DELETE FROM [Case] WHERE CaseId = :case_id"),
                {"case_id": new_case_id},
            )


def test_unrecognized_discovery_state_version_is_rejected(sql_engine, case_id):
    name = "test-" + uuid4().hex
    with sql_engine.begin() as connection:
        now = connection.execute(text("SELECT GETDATE()")).scalar_one()
        state = {
            "version": 2,
            "recent_stage_values": [now.isoformat(), 0, 0],
            "in_recent_stage": True,
            "historical_cursor": case_id,
        }
        connection.execute(
            text("""
                INSERT INTO ApplicationConfiguration
                    (ConfigName, ConfigValue, IsActive, CreateDate, CreateBy)
                VALUES (:name, :value, 1, GETDATE(), 'test')
            """),
            {"name": name, "value": json.dumps(state)},
        )
    with pytest.raises(RuntimeError, match="Invalid specimen discovery state"):
        CandidateCaseGetter(sql_engine, state_name=name)


def test_concurrent_discovery_state_changes_are_detected(sql_engine, case_id):
    name = "test-" + uuid4().hex
    first = CandidateCaseGetter(sql_engine, page_size=1, state_name=name)
    second = CandidateCaseGetter(sql_engine, page_size=1, state_name=name)
    candidate = first.get_next_candidate_case("historical")
    assert candidate is not None
    assert candidate == second.get_next_candidate_case("historical")
    first.acknowledge("historical", candidate)
    with pytest.raises(RuntimeError, match="changed concurrently"):
        second.acknowledge("historical", candidate)


def test_duplicate_discovery_state_is_rejected(sql_engine):
    name = "test-" + uuid4().hex
    with sql_engine.begin() as connection:
        connection.execute(
            text("""
                INSERT INTO ApplicationConfiguration
                    (ConfigName, ConfigValue, IsActive, CreateDate, CreateBy)
                VALUES (:name, '{}', 1, GETDATE(), 'test'),
                       (:name, '{}', 1, GETDATE(), 'test')
            """),
            {"name": name},
        )
    with pytest.raises(RuntimeError, match="Duplicate"):
        CandidateCaseGetter(sql_engine, state_name=name)


def test_concurrent_discovery_initialization_creates_one_state(sql_engine):
    name = "test-" + uuid4().hex
    barrier = Barrier(2)

    def initialize(_):
        barrier.wait()
        return CandidateCaseGetter(sql_engine, state_name=name)

    with ThreadPoolExecutor(max_workers=2) as executor:
        sources = list(executor.map(initialize, (1, 2)))
    assert len(sources) == 2
    with sql_engine.connect() as connection:
        count_rows = connection.execute(
            text("""
                SELECT COUNT(*) FROM ApplicationConfiguration
                WHERE ConfigName = :name
            """),
            {"name": name},
        ).scalar_one()
    assert count_rows == 1


def test_comment_and_specimen_changes_are_discovered(sql_engine, case_id):
    name = "test-" + uuid4().hex
    CandidateCaseGetter(sql_engine, page_size=1, state_name=name)
    with sql_engine.begin() as connection:
        connection.exec_driver_sql("WAITFOR DELAY '00:00:00.020'")
        connection.execute(
            text("""
                UPDATE CaseComment SET UpdateDate=GETDATE()
                 WHERE CaseId=:case_id;
                UPDATE Specimen SET UpdateDate=GETDATE()
                 WHERE CaseId=:case_id;
            """),
            {"case_id": case_id},
        )
    source = CandidateCaseGetter(sql_engine, page_size=1, state_name=name)
    seen = []
    while True:
        candidate = source.get_next_candidate_case("recent")
        if candidate is None:
            break
        seen.append(
            (
                candidate.case_id,
                json.loads(candidate.cursor)["recent_stage_values"][1],
            )
        )
        source.acknowledge("recent", candidate)
    assert seen == [(case_id, 2), (case_id, 3)]


def test_completed_recent_scan_overlaps_late_changes(sql_engine, case_id):
    name = "test-" + uuid4().hex
    initial = CandidateCaseGetter(sql_engine, state_name=name)
    assert initial.get_next_candidate_case("recent") is None
    with sql_engine.begin() as connection:
        connection.execute(
            text("""
                UPDATE [Case]
                   SET UpdateDate=DATEADD(second, -1, GETDATE())
                 WHERE CaseId=:case_id
            """),
            {"case_id": case_id},
        )
    next_run = CandidateCaseGetter(sql_engine, state_name=name)
    seen = []
    while True:
        candidate = next_run.get_next_candidate_case("recent")
        if candidate is None:
            break
        seen.append(candidate.case_id)
        next_run.acknowledge("recent", candidate)
    assert case_id in seen


def test_partial_recent_scan_resumes_without_rewinding(sql_engine, case_id):
    name = "test-" + uuid4().hex
    CandidateCaseGetter(sql_engine, page_size=1, state_name=name)
    with sql_engine.begin() as connection:
        connection.exec_driver_sql("WAITFOR DELAY '00:00:00.020'")
        connection.execute(
            text("""
                UPDATE CaseComment SET UpdateDate=GETDATE()
                 WHERE CaseId=:case_id;
                UPDATE Specimen SET UpdateDate=GETDATE()
                 WHERE CaseId=:case_id;
            """),
            {"case_id": case_id},
        )
    source = CandidateCaseGetter(sql_engine, page_size=1, state_name=name)
    first = source.get_next_candidate_case("recent")
    assert first is not None
    source.acknowledge("recent", first)
    restarted = CandidateCaseGetter(sql_engine, page_size=1, state_name=name)
    second = restarted.get_next_candidate_case("recent")
    assert second is not None
    assert json.loads(first.cursor)["recent_stage_values"][1] == 2
    assert json.loads(second.cursor)["recent_stage_values"][1] == 3


def test_service_prioritizes_changed_case_and_persists_result(
    sql_engine, case_id, monkeypatch
):
    CandidateCaseGetter(sql_engine)
    with sql_engine.begin() as connection:
        connection.exec_driver_sql("WAITFOR DELAY '00:00:00.020'")
        connection.execute(
            text("""
                UPDATE CaseComment SET UpdateDate=GETDATE()
                WHERE CaseId=:case_id
            """),
            {"case_id": case_id},
        )

    class FakeLlm:
        def parse_specimen_diagnoses(self, **kwargs):
            return json.dumps(
                {
                    "case_id": kwargs["case_id"],
                    "specimen_diagnoses": [
                        {
                            "specimen_label": "A",
                            "diagnosis_text": "Benign tissue.",
                        }
                    ],
                }
            )

    class BeforeCutoff:
        def now(self):
            from datetime import datetime, timezone

            return datetime(2026, 12, 9, 6, tzinfo=timezone.utc)

    monkeypatch.setattr(service, "LlmClient", lambda **_: FakeLlm())
    monkeypatch.setattr(service, "SystemClock", BeforeCutoff)
    values = {
        "SPECIMEN_PARSER_LLM_URL": "https://example.invalid",
        "SPECIMEN_PARSER_LLM_MODEL": "test-model",
        "SPECIMEN_PARSER_MAX_ATTEMPTS": "1",
    }
    config = service.load_run_configuration(
        lambda name, default: values.get(name, default),
        ("synthetic", "", "synthetic", "synthetic", "synthetic"),
    )
    summary = service.run_specimen_parser(
        sql_engine, config, "test-dag-run", "test-task"
    )
    assert summary.attempts == 1
    with sql_engine.connect() as connection:
        row = (
            connection.execute(
                text("""
                SELECT p.CaseId, p.AirflowDagRunId, p.AirflowTaskId, p.IsCurrent,
                       s.Code
                FROM SpecimenDiagnosisProcessing p
                JOIN SpecimenDiagnosisProcessingStatus s
                  ON s.SpecimenDiagnosisProcessingStatusId =
                     p.SpecimenDiagnosisProcessingStatusId
                WHERE p.CaseId = :case_id
            """),  # noqa:E501
                {"case_id": case_id},
            )
            .mappings()
            .one()
        )
    assert row["CaseId"] == case_id
    assert row["AirflowDagRunId"] == "test-dag-run"
    assert row["AirflowTaskId"] == "test-task"
    assert row["IsCurrent"]
    assert row["Code"] in ("COMPLETED", "COMPLETED_WITH_WARNINGS")
    repository = AirflowProcessingRepository(
        lambda: Session(sql_engine), "next-run", "test-task"
    )
    assert repository.claim_case(case_id, "next-worker", CONFIGURATION) is None
