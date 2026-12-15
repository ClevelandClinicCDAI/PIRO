# Introduction

The PIRO Airflow application is an implementation of scheduled jobs for the PIRO application using the [Apache Airflow](https://airflow.apache.org/) job scheduling tool.

## Getting Started

```powershell
git clone [repository url]
python -m venv env   #create a virtual environment (First time only)

pip install -r .\requirements.txt

.\env\Scripts\activate  # activate your virtual environment (Windows)

# Update the localhost_debugging.py with the function to be executed and pass the parameters
py .\localhost_debugging.py
```

## Optional specimen diagnosis processing

The `specimen_diagnosis_processing` DAG is registered only when
`piro-specimen-parser` is installed in the DAG processor environment. It is
created paused; install the same compatible package on every worker before
unpausing it. The adapter currently requires parser version `0.3.0` and its
`cli` extra. This is a separate, optional deployment dependency, not part of
the mandatory Airflow requirements. An installed but incomplete or
incompatible parser fails the task rather than being treated as absent.

The DAG runs at 1:00 AM Eastern, with one active run and no Airflow catchup
or automatic task retries. It checks case, FINAL comment, and specimen
creation/update timestamps before scanning the historical case ID range.
Recent work has priority. Each scheduled run starts at most 5,000 parser
attempts by default, including failures, and stops starting cases at 7:00 AM
Eastern. An in-progress case can finish later; manually triggered runs each
have a separate limit. A separate candidate limit bounds discovery work
even when cases are already current or ineligible.

The first run initializes a cursor at the current database time; the historical
scan covers existing cases in descending `CaseId` order, including those
without an accession date. Higher case IDs are considered first; this does not
guarantee chronological order. Cursor
state is stored in the `PIRO_SPECIMEN_PARSER_STATE` entry in
`ApplicationConfiguration`. Do not edit or remove that entry while a run is
active. Stop the DAG before resetting it; resetting restarts the historical
scan and establishes a new recent baseline. The parser's work keys prevent
reprocessing unchanged successful inputs. Duplicate or inactive state entries
are errors, not an instruction to choose one arbitrarily.
The parser considers signed-out/addendum cases with active specimens and
nonempty FINAL diagnosis text; it excludes the performing-lab footer. A
changed source or parser configuration can generate a new result. The
historical scan repeats to catch changes not observable from timestamps,
including deletions, late commits, and changes to related lookup data.
Completed recent scans overlap the next scan by five minutes by default;
partially completed scans resume without rewinding. This overlap does not
guarantee capture of arbitrarily late commits. Full reconciliation can take
longer than a day. Timestamps can also be
refreshed without meaningful content changes, and candidate limits do not
bound SQL Server's underlying table scans. Verify query plans, indexes,
source timestamp behavior, volume, and throughput before enabling the DAG.
The 24-hour goal and completion before business hours depend on measured
capacity and are not guarantees.

For each newly claimed case, the task can retry failures immediately in the
same run, up to three total attempts by default. Each retry creates its own
processing record, consumes the shared attempt budget, and is subject to the
cutoff. Failed attempts remain in the database even if a later attempt succeeds.
If the case still fails, or the budget or cutoff prevents another retry, the
case is logged as failed and the task fails after completing the run. Subsequent
DAG runs do not automatically retry the same failed input; a changed source or
parser configuration is a new input. A task interruption also ends the
automatic retry opportunity; expired claims are marked failed. Review parser
processing records and correct the cause before manually requeuing. The parser CLI's
`retry-failed` command is global and can requeue multiple failures; review its
scope before using it. Its `--max-attempts` must be greater than the latest
attempt number, including automatic retries, for a failed case to qualify.
A manually queued newer attempt is processed when
change discovery or historical reconciliation next reaches the case, which
may not be the next DAG run; that attempt is also eligible for immediate
within-run retries. Airflow run and task IDs are attached atomically to claimed
processing rows. Aggregate counts distinguish failed attempts from cases still
failed after retries. Elapsed time, stop reason, and recent
cursor lag are logged; cursor lag is not an exact backlog age. Investigate
warnings about an unexhausted recent backlog and configure `DEVELOPER_EMAILS`
for task failure alerts.

### Specimen parser Airflow Variables

The task reuses the existing `PIRO_DB_SERVER`, `PIRO_DB_INSTANCE`,
`PIRO_DB_NAME`, `PIRO_DB_USERNAME`, and `PIRO_DB_PASSWORD` settings and
the existing SQLAlchemy database connection. Set these additional variables:

| Variable | Default | Description |
| --- | --- | --- |
| `SPECIMEN_PARSER_LLM_URL` | required | Approved LLM endpoint; Azure uses its base URL. |
| `SPECIMEN_PARSER_LLM_MODEL` | required | Approved model or Azure deployment name. |
| `SPECIMEN_PARSER_LLM_PROVIDER` | `generic` | `generic` or `azure`. |
| `SPECIMEN_PARSER_LLM_API_KEY` | empty | LLM credential when required; store as a secret. |
| `SPECIMEN_PARSER_LLM_API_VERSION` | empty | Required for Azure. |
| `SPECIMEN_PARSER_LLM_VERIFY` | `true` | `true`, `false`, or a CA bundle path accessible to the worker. Prefer certificate verification. |
| `SPECIMEN_PARSER_LLM_TIMEOUT_SECONDS` | `180` | Positive per-request timeout. |
| `SPECIMEN_PARSER_LLM_MODEL_VERSION` | empty | Optional model revision for parser provenance. |
| `SPECIMEN_PARSER_PROMPT_VERSION` | `v1` | Parser prompt version; changes trigger reprocessing. |
| `SPECIMEN_PARSER_CLAIM_STALE_MINUTES` | `60` | Heartbeat expiration threshold. |
| `SPECIMEN_PARSER_MAX_ATTEMPTS` | `5000` | Maximum claimed attempts per run. |
| `SPECIMEN_PARSER_MAX_CASE_ATTEMPTS` | `3` | Maximum total attempts per case operation in one run, including the first; set to `1` to disable automatic retries. |
| `SPECIMEN_PARSER_MAX_CANDIDATES` | `20000` | Maximum candidates examined per run, including skips. |
| `SPECIMEN_PARSER_DISCOVERY_PAGE_SIZE` | `100` | SQL page size, from 1 through 1,000. |
| `SPECIMEN_PARSER_RECENT_OVERLAP_MINUTES` | `5` | Minutes of overlap after a completed recent scan, from 0 through 1,440. |
| `SPECIMEN_PARSER_CUTOFF_EASTERN` | `07:00` | Local Eastern time after which new cases are not started. |

### Deployment checklist

1. Back up the target database. Follow the parser project's SQL guide to
   apply its fresh-install schema and lookup seeds, or the appropriate
   existing-installation upgrades. The specimen schema is not supplied by
   this Airflow change. Verify the resulting schema before starting workers.
   Coordinate with the SSIS/database owners: the new foreign keys reference
   case, comment, and specimen data, and existing full-load procedures that
   truncate those tables need a compatible, approved recovery/load procedure.
   Validate both delta and full-load operations before production rollout.
2. Verify PIRO database permissions for source reads, processing and diagnosis
   writes, and `ApplicationConfiguration` state reads/inserts/updates. Review
   index and query plans with a database administrator.
3. Install and validate the approved `piro-specimen-parser[cli]==0.3.0`
   artifact and compatible dependencies separately on the DAG processor and
   all workers. Confirm the DAG appears paused and other DAGs remain healthy.
4. Configure the approved LLM endpoint, model, credentials, TLS, limits,
   notifications, and worker network access. Confirm the endpoint is approved
   to receive diagnosis text. Never put credentials in this repository.
5. In development, run a small approved pilot with conservative limits.
   Verify current results, failure handling, provenance, restart/cursor
   behavior, load impact, and recent backlog age. Tune capacity using measured
   results, then repeat the release checks in production before unpausing.
6. To pause or roll back, pause the DAG and allow its active task to finish
   or follow the parser's claim recovery procedure. Preserve processing
   history and cursor state; removing the package omits the DAG on subsequent
   DAG processing but does not undo persisted results.

### Specimen tests

Run the unit tests from the repository root with the Airflow directory on
`PYTHONPATH`. Tests requiring the optional parser are skipped if it is absent.
The SQL integration tests are opt-in: they create and remove their own local
SQL Server container with synthetic data and do not connect to a PIRO database.
Docker must be running, the `mcr.microsoft.com/mssql/server:2022-latest`
image must already exist locally, and the parser project's SQL directory must
be available. Use a disposable test environment:

```powershell
$env:PYTHONPATH = "piro-airflow"
python -m pytest -q piro-airflow\tests

$env:PIRO_SPECIMEN_SQL_CONTAINER_TEST = "1"
$env:PIRO_SPECIMEN_SQL_ROOT = "<path to specimen parser checkout>\sql"
$env:PIRO_SPECIMEN_SQL_TEST_DIALECT = "pymssql"
python -m pytest -q piro-airflow\tests
```

Set `PIRO_SPECIMEN_SQL_TEST_DIALECT` to `pyodbc` instead to test the ODBC
driver; `PIRO_SPECIMEN_SQL_TEST_DRIVER` selects its installed driver name.

## Airflow Variables

The following is an export of the Airflow Variables used in this application in JSON format.

Notes:

- `DEVELOPER_EMAILS` must be a JSON-formatted list of email strings (e.g. `["dev1@test.org", "dev2@test.org"]`).
- DAG failure notifications are enabled only when `DEVELOPER_EMAILS` contains at least one address.

{
    "CONCENTRIQ_CASE_DB_RELOAD_DATA": 0,
    "CONCENTRIQ_CASE_DETAIL_PAGE_SIZE": {
        "description": "Case Details API call batch size",
        "value": 1000
    },
    "CONCENTRIQ_CASE_DETAIL_URL_DATA_IMPORT": {
        "description": "Case Details API URL",
        "value": "https://[concentriq_url]/api/v2/caseDetails/worklist"
    },
    "CONCENTRIQ_CERTIFICAT_NAME": {
        "description": "CONCENTRIQ SSL Cert name",
        "value": ""
    },
    "CONCENTRIQ_HEADER_AUTH": {
        "description": "BASIC Auth header",
        "value": ""
    },
    "DEVELOPER_EMAILS": {
        "description": "Email recipients for DAG failure notifications (JSON list of strings)",
        "value": []
    },
    "MALIGNANT_ANNOTATION_MAX_RECORDS": 50000,
    "MALIGNANT_ANNOTATION_MODEL": "",
    "OLLAMA_API_URL": {
        "description": "OpenAI-compatible chat completions endpoint URL used by the malignant annotator",
        "value": "<https://[ollama_url]/api/chat/completions>"
    },
    "OLLAMA_API_VERIFY": {
        "description": "PEM file (in the certificates directory) used to verify the Ollama API HTTPS connection",
        "value": ""
    },
    "OLLAMA_API_BEARER_TOKEN": "",
    "PIRO_DB_INSTANCE": "",
    "PIRO_DB_NAME": "",
    "PIRO_DB_PASSWORD": "",
    "PIRO_DB_SERVER": "",
    "PIRO_DB_USERNAME": "",
    "RTF_TO_PLAIN_TEXT_MAX_CASES": 100000,
    "SOLR_CASE_DB_RELOAD_DATA": 0,
    "SOLR_CASE_STAFF_BATCH_DATA_UPDATE": 10000,
    "SOLR_CASE_STAFF_DB_RELOAD_DATA": 0,
    "SOLR_CASE_STAFF_URL_DATA_IMPORT": "<https://[piro_url]/solr/PIROSuggestStaff/dataimport?indent=on&wt=json&command=full-import&verbose=false&clean=false&commit=true&core=PIROSuggestStaff&name=dataimport>",
    "SOLR_CASE_STAFF_URL_DATA_UPDATE": "<https://[piro_url]/solr/PIROSuggestStaff/update?commitWithin=1000&overwrite=true&wt=json>",
    "SOLR_CASE_STAFF_URL_STATUS": "<https://[piro_url]/solr/PIROSuggestStaff/dataimport?command=status&indent=on&wt=json>",
    "SOLR_CASE_SUGGEST_BATCH_DATA_UPDATE": 10000,
    "SOLR_CASE_SUGGEST_DB_RELOAD_DATA": 0,
    "SOLR_CASE_SUGGEST_URL_DATA_COUNT": "<https://[piro_url]/solr/PIROSuggestCase/select?indent=true&q=*:*&q.op=OR&rows=0>",
    "SOLR_CASE_SUGGEST_URL_DATA_IMPORT": "<https://[piro_url]/solr/PIROSuggestCase/dataimport?indent=on&wt=json&command=full-import&verbose=false&clean=false&commit=true&core=PIROSuggestCase&name=dataimport>",
    "SOLR_CASE_SUGGEST_URL_DATA_UPDATE": "<https://[piro_url]/solr/PIROSuggestCase/update?commitWithin=1000&overwrite=true&wt=json>",
    "SOLR_CASE_SUGGEST_URL_STATUS": "<https://[piro_url]/solr/PIROSuggestCase/dataimport?command=status&indent=on&wt=json>",
    "SOLR_CASE_UPDATE_BATCH_SIZE": 1000,
    "SOLR_CASE_URL_DATA_COUNT": "<https://[piro_url]/solr/PIROCase/select?indent=true&q=*:*&q.op=OR&rows=0>",
    "SOLR_CASE_URL_DATA_IMPORT": "<https://[piro_url]/solr/PIROCase/dataimport?indent=on&wt=json&command=full-import&verbose=false&clean=false&commit=true&core=PIROCase&name=dataimport>",
    "SOLR_CASE_URL_DATA_UPDATE": "<https://[piro_url]/solr/PIROCase/update?commitWithin=1000&overwrite=true&wt=json>",
    "SOLR_CASE_URL_STATUS": "<https://[piro_url]/solr/PIROCase/dataimport?command=status&indent=on&wt=json>",
    "SOLR_CERTIFICAT_NAME": "",
    "SOLR_COHORT_BATCH_DATA_UPDATE": 10000,
    "SOLR_COHORT_DB_RELOAD_DATA": 0,
    "SOLR_COHORT_URL_DATA_IMPORT": "<https://[piro_url]/solr/PIROCohort/dataimport?_=indent=on&wt=json&command=full-import&verbose=false&clean=false&commit=true&core=PIROCohort&name=dataimport&cohortId=>",
    "SOLR_COHORT_URL_DATA_UPDATE": "<https://[piro_url]/solr/PIROCohort/update?commit=true&overwrite=true&wt=json>",
    "SOLR_COHORT_URL_STATUS": "<https://[piro_url]/solr/PIROCohort/dataimport?_=command=status&indent=on&wt=json>",
    "SOLR_HEADER_AUTH": "",
    "SSIS_DELTA_LOAD_JOB_SCHEDULE": {
        "description": "Schedule for the 'ssis_delta_load_job_schedule'.  Configured via this variable to ensure DEV & PROD DAGs don't run simultaneously.",
        "value": ""
    },
    "SSIS_PIRO_DB_INSTANCE": "",
    "SSIS_PIRO_DB_NAME": "",
    "SSIS_PIRO_DB_PASSWORD": "",
    "SSIS_PIRO_DB_SERVER": "",
    "SSIS_PIRO_DB_USERNAME": ""
}
