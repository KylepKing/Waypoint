import pytest
from pydantic import ValidationError

from backend.config import Settings

REQUIRED = {
    "DATABASE_URL": "postgresql+psycopg://u:p@localhost:5433/db",
    "OPENROUTER_API_KEY": "sk-or-test",
}


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point Settings at no .env file and clear any real values from the shell."""
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    for name in [*REQUIRED, "LLM_MODEL_PRIMARY", "GOOGLE_PLACES_API_KEY", "VERIFY_CONCURRENCY"]:
        monkeypatch.delenv(name, raising=False)


def set_env(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    for name, value in {**REQUIRED, **values}.items():
        monkeypatch.setenv(name, value)


def test_loads_with_only_required_values(monkeypatch: pytest.MonkeyPatch) -> None:
    set_env(monkeypatch)

    settings = Settings()

    assert settings.llm_model_primary == "anthropic/claude-opus-5"
    assert settings.openrouter_api_key.get_secret_value() == "sk-or-test"


@pytest.mark.parametrize("missing", sorted(REQUIRED))
def test_missing_required_value_fails(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    set_env(monkeypatch)
    monkeypatch.delenv(missing)

    with pytest.raises(ValidationError, match=missing.lower()):
        Settings()


def test_empty_required_value_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    # `OPENROUTER_API_KEY=` in .env must not count as a key.
    set_env(monkeypatch, OPENROUTER_API_KEY="")

    with pytest.raises(ValidationError, match="openrouter_api_key"):
        Settings()


def test_empty_optional_value_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    set_env(monkeypatch, GOOGLE_PLACES_API_KEY="")

    assert Settings().google_places_api_key is None


def test_malformed_value_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    set_env(monkeypatch, VERIFY_CONCURRENCY="five")

    with pytest.raises(ValidationError, match="verify_concurrency"):
        Settings()


def test_secrets_are_masked_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    set_env(monkeypatch)

    assert "sk-or-test" not in repr(Settings())
