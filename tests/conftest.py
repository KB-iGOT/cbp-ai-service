import pytest

from pipelines.common.settings import PipelineSettings


@pytest.fixture
def settings() -> PipelineSettings:
    return PipelineSettings(
        _env_file=None,
        DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/db",
        KB_BASE_URL="https://kb.example",
        KB_AUTH_TOKEN="Bearer test",
        KAFKA_CONTENT_TOPIC="content-events",
        PIPELINE_MAX_ATTEMPTS=3,
        PIPELINE_RETRY_BACKOFF_SECONDS=1,
    )
