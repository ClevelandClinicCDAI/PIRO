import ast
import importlib
import importlib.util
import runpy
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

DAG_FILE = Path(__file__).resolve().parents[1] / "piro_dags.py"


def test_task_module_imports_without_loading_optional_parser(monkeypatch):
    task_module_name = "tasks.specimen_level_parser.task"
    service_module_name = "tasks.specimen_level_parser.service"
    sdk = ModuleType("airflow.sdk")
    sdk.Variable = Mock()  # type: ignore
    sdk.get_current_context = Mock()  # type: ignore
    sdk.task = lambda **kwargs: lambda function: function  # type: ignore
    airflow = ModuleType("airflow")
    airflow.sdk = sdk  # type: ignore
    monkeypatch.setitem(sys.modules, "airflow", airflow)
    monkeypatch.setitem(sys.modules, "airflow.sdk", sdk)
    monkeypatch.delitem(sys.modules, task_module_name, raising=False)
    monkeypatch.delitem(sys.modules, service_module_name, raising=False)

    module = importlib.import_module(task_module_name)
    assert callable(module.specimen_parser_task)
    assert service_module_name not in sys.modules


@pytest.mark.parametrize("parser_available", [False, True])
def test_optional_dag_registration_without_airflow(
    monkeypatch, parser_available
):
    source = ast.parse(DAG_FILE.read_text(encoding="utf-8"))
    for node in ast.walk(source):
        if not isinstance(node, ast.ImportFrom) or not node.module:
            continue
        if not node.module.startswith("tasks."):
            continue
        module = ModuleType(node.module)
        for alias in node.names:
            setattr(module, alias.name, Mock())
        if node.module == "tasks.utils.logging_setup":
            module.get_logger = lambda: Mock()  # type: ignore
        monkeypatch.setitem(sys.modules, node.module, module)

    registrations = {}

    def dag(**kwargs):
        def decorate(function):
            def instantiate():
                registrations[function.__name__] = kwargs

            return instantiate

        return decorate

    class Variable:
        @staticmethod
        def get(name, default=None, **kwargs):
            return default

    sdk = ModuleType("airflow.sdk")
    sdk.dag = dag  # type: ignore
    sdk.Variable = Variable  # type: ignore
    airflow = ModuleType("airflow")
    airflow.sdk = sdk  # type: ignore
    monkeypatch.setitem(sys.modules, "airflow", airflow)
    monkeypatch.setitem(sys.modules, "airflow.sdk", sdk)
    pendulum = ModuleType("pendulum")
    pendulum.datetime = lambda *args, **kwargs: SimpleNamespace(  # type: ignore  # noqa:E501
        args=args, kwargs=kwargs
    )
    monkeypatch.setitem(sys.modules, "pendulum", pendulum)
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name: object() if parser_available else None,
    )

    runpy.run_path(str(DAG_FILE))
    assert "piro_annotations" in registrations
    assert (
        "specimen_diagnosis_processing" in registrations
    ) is parser_available
    if parser_available:
        options = registrations["specimen_diagnosis_processing"]
        assert options["schedule"] == "0 1 * * *"
        assert options["start_date"].kwargs["tz"] == "US/Eastern"
        assert options["max_active_runs"] == 1
        assert options["catchup"] is False
        assert options["is_paused_upon_creation"] is True
