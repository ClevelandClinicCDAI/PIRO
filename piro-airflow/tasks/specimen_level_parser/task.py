"""Airflow task for specimen-level parsing."""

from airflow.sdk import Variable, get_current_context, task  # type: ignore


@task(retries=0)
def specimen_parser_task():

    # Note: imports are performed inside the function to avoid errors when the
    # supporting library isn't available globally
    from tasks.specimen_level_parser.service import (
        load_run_configuration,
        run_specimen_parser,
    )
    from tasks.utils.database_setup import (
        get_piro_db_connection_params,
        get_piro_db_engine,
    )

    def read_variable(name: str, default: str | None) -> str | None:
        return Variable.get(name, default=default)

    context = get_current_context()
    configuration = load_run_configuration(
        read_variable, get_piro_db_connection_params()
    )
    engine = get_piro_db_engine()
    try:
        summary = run_specimen_parser(
            engine,
            configuration,
            context["run_id"],
            context["task"].task_id,
        )
        return {
            "candidates": summary.candidates,
            "attempts": summary.attempts,
            "failed_attempts": summary.failed_attempts,
            "failures": summary.failures,
            "stop_reason": summary.stop_reason,
        }
    finally:
        engine.dispose()
