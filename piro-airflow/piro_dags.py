"""Master DAG configuration file for the 'piro-airflow' project."""

import json
from importlib.util import find_spec

import pendulum  # type: ignore
from airflow.sdk import dag, Variable  # type: ignore
from tasks.rtf_to_plain_text_task import rtf_to_plain_text_task
from tasks.malignant_annotation_task import malignant_annotation_task
from tasks.solr_cohort_data_delete_task import solr_cohort_delete_task
from tasks.solr_cohort_data_load_task import (
    solr_cohort_load_task,
    solr_cohort_queue_reload_task,
)
from tasks.solr_case_data_load_task import (
    solr_case_load_task,
    solr_case_queue_reload_task,
)
from tasks.solr_case_suggest_load_task import (
    solr_case_number_suggest_queue_reload_task,
    solr_case_number_suggest_load_task,
)
from tasks.solr_case_staff_load_task import (
    solr_staff_suggest_load_task,
    solr_staff_suggest_queue_reload_task,
)
from tasks.concentriq_case_load_task import (
    concentriq_load_task,
    concentriq_reset_task,
)
from tasks.ssis_data_load_task import (
    ssis_delta_load_job_task,
    ssis_full_load_task,
)
from tasks.linked_order_backfill_task import (
    linked_order_backfill_task,
)
from tasks.utils.logging_setup import get_logger

logger = get_logger()

DEVELOPER_EMAILS_VAR_NAME = "DEVELOPER_EMAILS"


def _parse_email_list(value: object) -> list[str]:
    if value is None:
        return []

    # Preferred path: Airflow Variable.get(..., deserialize_json=True)
    # returns a native list.
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]

    # If a JSON list was stored as a string, accept it only if it decodes
    # to a list.
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        parsed = json.loads(text)
        if not isinstance(parsed, list):
            return []
        return [str(item).strip() for item in parsed if str(item).strip()]

    return []


def get_developer_emails() -> list[str]:
    try:
        value = Variable.get(
            DEVELOPER_EMAILS_VAR_NAME,
            default=[],
            deserialize_json=True,
        )
        emails = _parse_email_list(value)
    except Exception:
        logger.exception(
            "Failed to load Airflow Variable '%s' as a JSON list.",
            DEVELOPER_EMAILS_VAR_NAME,
        )
        emails = []

    if not emails:
        logger.warning(
            "No developer emails configured via Airflow Variable '%s'; "
            "email notifications will be disabled.",
            DEVELOPER_EMAILS_VAR_NAME,
        )
    return emails


DEVELOPER_EMAILS = get_developer_emails()
EMAIL_ON_FAILURE = bool(DEVELOPER_EMAILS)


@dag(
    description=(
        "DAG for creating annotations from case text in the PIRO database."
    ),
    schedule="0 0 * * *",  # Midnight Eastern Daily
    start_date=pendulum.datetime(2024, 1, 1, tz="US/Eastern"),
    max_active_runs=1,
    catchup=False,
    tags=["Annotation"],
    default_args={
        "email": DEVELOPER_EMAILS,
        "email_on_failure": EMAIL_ON_FAILURE,
    },
)
def piro_annotations():
    # tasks to execute
    rtf_to_plain_text = rtf_to_plain_text_task()
    malignant_annotation = malignant_annotation_task()

    # dependency definitions
    rtf_to_plain_text >> malignant_annotation  # type: ignore


###############################################################################
@dag(
    description="DAG for loading cohort and cohort-case data into Solr.",
    schedule="15 6 * * *",  # 6:15AM Eastern Daily
    start_date=pendulum.datetime(2024, 1, 1, tz="US/Eastern"),
    max_active_runs=5,
    catchup=False,
    tags=["Solr", "Cohort"],
    default_args={
        "email": DEVELOPER_EMAILS,
        "email_on_failure": EMAIL_ON_FAILURE,
    },
)
def solr_cohort_load():
    solr_cohort_load_task()


###############################################################################
@dag(
    description=("""DAG for queuing up a reload of cohort data in Solr.

        This DAG does not update Solr, it updates the PIRO database so that
        the next run of the load task will reload all records.
        """),
    start_date=pendulum.datetime(2024, 1, 1, tz="US/Eastern"),
    max_active_runs=1,
    catchup=False,
    tags=["Solr", "Cohort"],
    default_args={
        "email": DEVELOPER_EMAILS,
        "email_on_failure": EMAIL_ON_FAILURE,
    },
)
def solr_cohort_queue_reload():

    solr_cohort_queue_reload_task()


###############################################################################
@dag(
    description=("""DAG for deleting cohort data in Solr.

        This DAG ensures that, if a cohort is deleted in the PIRO database, it
        will also be deleted in Solr."""),
    schedule="30 6 * * *",  # 6:30AM Eastern Daily
    start_date=pendulum.datetime(2024, 1, 1, tz="US/Eastern"),
    max_active_runs=5,
    catchup=False,
    tags=["Solr", "Cohort", "DELETE"],
    default_args={
        "email": DEVELOPER_EMAILS,
        "email_on_failure": EMAIL_ON_FAILURE,
    },
)
def solr_cohort_delete():

    solr_cohort_delete_task()


###############################################################################
@dag(
    description="DAG for loading case data into Solr.",
    schedule="0 6 * * *",  # 6AM Eastern Daily
    start_date=pendulum.datetime(2024, 1, 1, tz="US/Eastern"),
    max_active_runs=5,
    catchup=False,
    tags=["Solr", "Case"],
    default_args={
        "email": DEVELOPER_EMAILS,
        "email_on_failure": EMAIL_ON_FAILURE,
    },
)
def solr_case_load():

    solr_case_load_task()


###############################################################################
@dag(
    description=("""DAG for queuing up a reload of case data in Solr.

        This DAG does not update Solr, it updates the PIRO database so that
        the next run of the load task will reload all records.
        """),
    start_date=pendulum.datetime(2024, 1, 1, tz="US/Eastern"),
    max_active_runs=1,
    catchup=False,
    tags=["Solr", "Case"],
    default_args={
        "email": DEVELOPER_EMAILS,
        "email_on_failure": EMAIL_ON_FAILURE,
    },
)
def solr_case_queue_reload():

    solr_case_queue_reload_task()


###############################################################################
@dag(
    description=("""DAG for loading case 'suggest' data into Solr.

        The case 'suggest' data is used in the PIRO user interface. When the user
        selects 'Case Number' from the drop-down menu in the main search box
        and begins typing, case numbers from this Solr index will be used to
        present the user with auto-complete options."""),  # noqa: E501
    schedule="30 6 * * *",  # 6:30AM Eastern Daily
    start_date=pendulum.datetime(2024, 1, 1, tz="US/Eastern"),
    max_active_runs=5,
    catchup=False,
    tags=["Solr", "CaseSuggest"],
    default_args={
        "email": DEVELOPER_EMAILS,
        "email_on_failure": EMAIL_ON_FAILURE,
    },
)
def solr_case_number_suggest_load():

    solr_case_number_suggest_load_task()


###############################################################################
@dag(
    description=("""DAG for queuing up a reload of case 'suggest' data in Solr.

        This DAG does not update Solr, it updates the PIRO database so that
        the next run of the load task will reload all records."""),
    start_date=pendulum.datetime(2024, 1, 1, tz="US/Eastern"),
    max_active_runs=1,
    catchup=False,
    tags=["Solr", "CaseSuggest"],
    default_args={
        "email": DEVELOPER_EMAILS,
        "email_on_failure": EMAIL_ON_FAILURE,
    },
)
def solr_case_number_suggest_queue_reload():

    solr_case_number_suggest_queue_reload_task()


###############################################################################
@dag(
    description=(""""DAG for loading staff 'suggest' data into Solr.

        The staff 'suggest' data is used in the PIRO user interface. When the
        user selects 'Pathologist' from the drop-down menu in the main search
        box and begins typing, staff names from this Solr index will be used to
        present the user with auto-complete options."""),
    schedule="30 6 * * *",  # 6:30AM Eastern Daily
    start_date=pendulum.datetime(2024, 1, 1, tz="US/Eastern"),
    max_active_runs=5,
    catchup=False,
    tags=["Solr", "CaseStaff"],
    default_args={
        "email": DEVELOPER_EMAILS,
        "email_on_failure": EMAIL_ON_FAILURE,
    },
)
def solr_staff_suggest_load():

    solr_staff_suggest_load_task()


###############################################################################
@dag(
    description=(
        """DAG for queuing up a reload of staff 'suggest' data in Solr.

        This DAG does not update Solr, it updates the PIRO database so that
        the next run of the load task will reload all records."""
    ),
    start_date=pendulum.datetime(2024, 1, 1, tz="US/Eastern"),
    max_active_runs=1,
    catchup=False,
    tags=["Solr", "CaseStaff"],
    default_args={
        "email": DEVELOPER_EMAILS,
        "email_on_failure": EMAIL_ON_FAILURE,
    },
)
def solr_staff_suggest_queue_reload():

    solr_staff_suggest_queue_reload_task()


###############################################################################
@dag(
    description="DAG for loading Concentriq data into PIRO.",
    schedule="30 12 * * *",  # 12:30AM Eastern Daily
    start_date=pendulum.datetime(2025, 1, 1, tz="US/Eastern"),
    max_active_runs=5,
    catchup=False,
    tags=["Concentriq"],
    default_args={
        "email": DEVELOPER_EMAILS,
        "email_on_failure": EMAIL_ON_FAILURE,
    },
)
def concentriq_load():

    concentriq_load_task()


###############################################################################
@dag(
    description="DAG for deleting concentriq data in the PIRO database.",
    start_date=pendulum.datetime(2024, 1, 1, tz="US/Eastern"),
    max_active_runs=1,
    catchup=False,
    tags=["Concentriq"],
    default_args={
        "email": DEVELOPER_EMAILS,
        "email_on_failure": EMAIL_ON_FAILURE,
    },
)
def concentriq_reset():

    concentriq_reset_task()


###############################################################################
ssis_delta_schedule: str = Variable.get(
    "SSIS_DELTA_LOAD_JOB_SCHEDULE", "30 16 * * *"
)


@dag(
    description=(
        "DAG for triggering the delta data load job in the PIRO SSIS database."
    ),
    schedule=ssis_delta_schedule,  # See Airflow Vars
    start_date=pendulum.datetime(2025, 1, 1, tz="US/Eastern"),
    max_active_runs=5,
    catchup=False,
    tags=["SSIS", "Delta Load"],
    default_args={
        "email": DEVELOPER_EMAILS,
        "email_on_failure": EMAIL_ON_FAILURE,
    },
)
def ssis_delta_load():

    ssis_delta_load_job_task()


###############################################################################
@dag(
    description=(
        "DAG for triggering the full data load job in the PIRO SSIS database."
    ),
    start_date=pendulum.datetime(2025, 1, 1, tz="US/Eastern"),
    max_active_runs=1,
    catchup=False,
    tags=["SSIS", "Full Load"],
    default_args={
        "email": DEVELOPER_EMAILS,
        "email_on_failure": EMAIL_ON_FAILURE,
    },
)
def ssis_full_load():

    ssis_full_load_task()


###############################################################################
@dag(
    description=(
        "DAG for backfilling missing linked order records from Clarity into"
        " the PIRO database."
    ),
    schedule="0 22 * * *",  # 10:00PM Eastern Daily
    start_date=pendulum.datetime(2025, 1, 1, tz="US/Eastern"),
    max_active_runs=1,
    catchup=False,
    tags=["Backfill", "LinkedOrder"],
    default_args={
        "email": DEVELOPER_EMAILS,
        "email_on_failure": EMAIL_ON_FAILURE,
    },
)
def linked_order_backfill():

    linked_order_backfill_task()


if find_spec("piro_specimen_parser") is not None:
    from tasks.specimen_level_parser.task import specimen_parser_task

    @dag(
        description="Specimen-level parsing of PIRO cases, both new and historical.",  # noqa:E501
        schedule="0 1 * * *",
        start_date=pendulum.datetime(2025, 1, 1, tz="US/Eastern"),
        max_active_runs=1,
        catchup=False,
        is_paused_upon_creation=True,
        tags=["Specimen", "Annotation"],
        default_args={
            "email": DEVELOPER_EMAILS,
            "email_on_failure": EMAIL_ON_FAILURE,
        },
    )
    def specimen_diagnosis_processing():
        specimen_parser_task()

    specimen_diagnosis_processing()


# DAG Instantiation
piro_annotations()
solr_cohort_load()
solr_cohort_queue_reload()
solr_cohort_delete()
solr_case_load()
solr_case_queue_reload()
solr_case_number_suggest_load()
solr_case_number_suggest_queue_reload()
solr_staff_suggest_load()
solr_staff_suggest_queue_reload()
concentriq_load()
concentriq_reset()
ssis_delta_load()
ssis_full_load()
linked_order_backfill()
