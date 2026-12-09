"""Opt-in SQL Server tests, restricted to a newly created local container."""

import os
import json
import re
import secrets
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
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
from piro_specimen_parser.repository.processing_repository import (  # noqa: E402
    ProcessingConfiguration,
)

from tasks.specimen_parser_repository import (  # noqa: E402
    AirflowSpecimenProcessingRepository,
)
from tasks.specimen_parser_discovery import SqlSpecimenCandidateSource  # noqa: E402
from tasks import specimen_parser_service  # noqa: E402

pytestmark = pytest.mark.skipif(
    os.environ.get("PIRO_SPECIMEN_SQL_CONTAINER_TEST") != "1",
    reason="Requires explicit opt-in to a disposable local SQL Server container.",
)

CONFIGURATION = ProcessingConfiguration("v1", "test-model", None, "0.3.0")


@pytest.fixture(scope="module")
def sql_engine():
    sql_root_value = os.environ.get("PIRO_SPECIMEN_SQL_ROOT")
    if not sql_root_value:
        pytest.fail("PIRO_SPECIMEN_SQL_ROOT must point to the parser SQL directory.")
    sql_root = Path(sql_root_value).resolve()
    if not (sql_root / "Table" / "dbo.SpecimenDiagnosisProcessing.Table.sql").is_file():
        pytest.fail("PIRO_SPECIMEN_SQL_ROOT does not contain the parser schema.")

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
                    connection.exec_driver_sql("CREATE DATABASE SpecimenAirflowTest")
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
            """)
            for directory, filename in (
                ("Table", "dbo.SpecimenDiagnosisProcessingStatus.Table.sql"),
                ("Table", "dbo.SpecimenDiagnosisMatchMethod.Table.sql"),
                ("Migration", "dbo.Specimen.AddCaseCompositeKey.Migration.sql"),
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
    return AirflowSpecimenProcessingRepository(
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


def test_changed_input_after_failure_creates_new_attempt(repo, sql_engine, case_id):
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
    SqlSpecimenCandidateSource(sql_engine, page_size=1, state_name=name)
    with sql_engine.begin() as connection:
        connection.exec_driver_sql("WAITFOR DELAY '00:00:00.020'")
        connection.execute(
            text("UPDATE [Case] SET UpdateDate=GETDATE() WHERE CaseId=:case_id"),
            {"case_id": case_id},
        )
    source = SqlSpecimenCandidateSource(sql_engine, page_size=1, state_name=name)
    first = source.next_candidate("recent")
    assert first.case_id == case_id

    restarted = SqlSpecimenCandidateSource(sql_engine, page_size=1, state_name=name)
    assert restarted.next_candidate("recent") == first
    restarted.acknowledge("recent", first)
    assert restarted.next_candidate("recent") is None


def test_historical_discovery_includes_null_accession_and_persists_cursor(
    sql_engine, case_id
):
    name = "test-" + uuid4().hex
    source = SqlSpecimenCandidateSource(sql_engine, page_size=1, state_name=name)
    processed = []
    while True:
        candidate = source.next_candidate("historical")
        if candidate is None:
            break
        processed.append(candidate.case_id)
        source.acknowledge("historical", candidate)
        if candidate.case_id == case_id:
            break
    assert case_id in processed
    restarted = SqlSpecimenCandidateSource(sql_engine, page_size=1, state_name=name)
    following = restarted.next_candidate("historical")
    assert following is None or following.case_id > case_id


def test_concurrent_discovery_state_changes_are_detected(sql_engine, case_id):
    name = "test-" + uuid4().hex
    first = SqlSpecimenCandidateSource(sql_engine, page_size=1, state_name=name)
    second = SqlSpecimenCandidateSource(sql_engine, page_size=1, state_name=name)
    candidate = first.next_candidate("historical")
    assert candidate == second.next_candidate("historical")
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
        SqlSpecimenCandidateSource(sql_engine, state_name=name)


def test_concurrent_discovery_initialization_creates_one_state(sql_engine):
    name = "test-" + uuid4().hex
    barrier = Barrier(2)

    def initialize(_):
        barrier.wait()
        return SqlSpecimenCandidateSource(sql_engine, state_name=name)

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
    SqlSpecimenCandidateSource(sql_engine, page_size=1, state_name=name)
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
    source = SqlSpecimenCandidateSource(sql_engine, page_size=1, state_name=name)
    seen = []
    while True:
        candidate = source.next_candidate("recent")
        if candidate is None:
            break
        seen.append((candidate.case_id, json.loads(candidate.cursor)["recent"][1]))
        source.acknowledge("recent", candidate)
    assert seen == [(case_id, 2), (case_id, 3)]


def test_completed_recent_scan_overlaps_late_changes(sql_engine, case_id):
    name = "test-" + uuid4().hex
    initial = SqlSpecimenCandidateSource(sql_engine, state_name=name)
    assert initial.next_candidate("recent") is None
    with sql_engine.begin() as connection:
        connection.execute(
            text("""
                UPDATE [Case]
                   SET UpdateDate=DATEADD(second, -1, GETDATE())
                 WHERE CaseId=:case_id
            """),
            {"case_id": case_id},
        )
    next_run = SqlSpecimenCandidateSource(sql_engine, state_name=name)
    assert next_run.next_candidate("recent").case_id == case_id


def test_partial_recent_scan_resumes_without_rewinding(sql_engine, case_id):
    name = "test-" + uuid4().hex
    SqlSpecimenCandidateSource(sql_engine, page_size=1, state_name=name)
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
    source = SqlSpecimenCandidateSource(sql_engine, page_size=1, state_name=name)
    first = source.next_candidate("recent")
    source.acknowledge("recent", first)
    restarted = SqlSpecimenCandidateSource(sql_engine, page_size=1, state_name=name)
    second = restarted.next_candidate("recent")
    assert json.loads(first.cursor)["recent"][1] == 2
    assert json.loads(second.cursor)["recent"][1] == 3


def test_service_prioritizes_changed_case_and_persists_result(
    sql_engine, case_id, monkeypatch
):
    SqlSpecimenCandidateSource(sql_engine)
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

    monkeypatch.setattr(specimen_parser_service, "LlmClient", lambda **_: FakeLlm())
    monkeypatch.setattr(specimen_parser_service, "SystemClock", BeforeCutoff)
    values = {
        "SPECIMEN_PARSER_LLM_URL": "https://example.invalid",
        "SPECIMEN_PARSER_LLM_MODEL": "test-model",
        "SPECIMEN_PARSER_MAX_ATTEMPTS": "1",
    }
    config = specimen_parser_service.load_run_configuration(
        lambda name, default: values.get(name, default),
        ("synthetic", "", "synthetic", "synthetic", "synthetic"),
    )
    summary = specimen_parser_service.run_specimen_parser(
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
            """),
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
    repository = AirflowSpecimenProcessingRepository(
        lambda: Session(sql_engine), "next-run", "test-task"
    )
    assert repository.claim_case(case_id, "next-worker", CONFIGURATION) is None
