import pytest

pytest.importorskip("piro_specimen_parser")

from tasks.specimen_level_parser.service import (  # noqa: E402
    load_run_configuration,
)

DATABASE = ("test-server", "test-instance", "test-db", "user", "password")


def variables(values):
    return lambda name, default: values.get(name, default)


def test_configuration_maps_piro_and_llm_without_environment_leakage(
    monkeypatch,
):
    monkeypatch.setenv("PIRO_DB_USER", "unrelated")
    monkeypatch.setenv("LLM_MODEL", "unrelated-model")
    monkeypatch.setenv("PIRO_SPECIMEN_PARSER_LLM_API_VERIFY", "false")
    config = load_run_configuration(
        variables(
            {
                "SPECIMEN_PARSER_LLM_URL": "https://llm.example.invalid",
                "SPECIMEN_PARSER_LLM_MODEL": "approved-model",
                "SPECIMEN_PARSER_LLM_API_KEY": " test-key ",
            }
        ),
        DATABASE,
    )
    assert config.settings.db_server == "test-server\\test-instance"
    assert config.settings.db_user == "user"
    assert config.settings.db_password == "password"
    assert config.settings.llm_model_name == "approved-model"
    assert config.settings.llm_api_bearer_token == " test-key "
    assert config.settings.llm_api_verify is True
    assert config.settings.llm_provider == "generic"
    assert config.limits.max_attempts == 5000
    assert config.limits.max_candidates == 20000
    assert config.limits.max_case_attempts == 3


def test_case_attempt_limit_is_configurable():
    config = load_run_configuration(
        variables(
            {
                "SPECIMEN_PARSER_LLM_URL": "https://llm.invalid",
                "SPECIMEN_PARSER_LLM_MODEL": "model",
                "SPECIMEN_PARSER_MAX_CASE_ATTEMPTS": "5",
            }
        ),
        DATABASE,
    )
    assert config.limits.max_case_attempts == 5


@pytest.mark.parametrize(
    "values,match",
    [
        ({}, "LLM_URL"),
        ({"SPECIMEN_PARSER_LLM_URL": "https://llm.invalid"}, "LLM_MODEL"),
        (
            {
                "SPECIMEN_PARSER_LLM_URL": "https://llm.invalid",
                "SPECIMEN_PARSER_LLM_MODEL": "model",
                "SPECIMEN_PARSER_LLM_PROVIDER": "azure",
            },
            "API version",
        ),
        (
            {
                "SPECIMEN_PARSER_LLM_URL": "https://llm.invalid",
                "SPECIMEN_PARSER_LLM_MODEL": "model",
                "SPECIMEN_PARSER_MAX_ATTEMPTS": "0",
            },
            "positive",
        ),
        (
            {
                "SPECIMEN_PARSER_LLM_URL": "https://llm.invalid",
                "SPECIMEN_PARSER_LLM_MODEL": "model",
                "SPECIMEN_PARSER_MAX_CASE_ATTEMPTS": "0",
            },
            "positive",
        ),
        (
            {
                "SPECIMEN_PARSER_LLM_URL": "https://llm.invalid",
                "SPECIMEN_PARSER_LLM_MODEL": "model",
                "SPECIMEN_PARSER_DISCOVERY_PAGE_SIZE": "1001",
            },
            "page size",
        ),
    ],
)
def test_bad_configuration_fails_visibly(values, match):
    with pytest.raises(ValueError, match=match):
        load_run_configuration(variables(values), DATABASE)
