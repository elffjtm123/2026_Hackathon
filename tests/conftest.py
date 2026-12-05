import asyncio
import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from tests.fake_ai import FakeGazeAdapter, FakeRealtimeModelProcess, FakeSpeechAdapter


@pytest.fixture(autouse=True)
def no_fixed_interview_questions(monkeypatch):
    """A developer's INTERVIEW_FIXED_QUESTIONS_PATH (env or .env) must not pin test questions.

    An empty environment value outranks .env and means "off" for this setting.
    """
    monkeypatch.setenv("INTERVIEW_FIXED_QUESTIONS_PATH", "")


@pytest.fixture(autouse=True)
def windows_test_executables(monkeypatch):
    """Run POSIX-shebang test fixtures through Python on Windows, not in production."""
    if os.name != "nt":
        return
    spawn = asyncio.create_subprocess_exec

    async def launch(program, *args, **kwargs):
        path = Path(program)
        if path.is_file() and path.suffix != ".exe":
            with path.open("rb") as stream:
                is_script = stream.read(2) == b"#!"
            if is_script:
                environment = dict(kwargs.pop("env", os.environ))
                environment["__PYVENV_LAUNCHER__"] = sys.executable
                return await spawn(
                    sys._base_executable, str(path), *args, env=environment, **kwargs
                )
        return await spawn(program, *args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)


@pytest.fixture
def fake_models(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.main.create_realtime_process", FakeRealtimeModelProcess)
    monkeypatch.setattr("app.main.create_local_gaze_adapter", lambda *_: FakeGazeAdapter())
    monkeypatch.setattr("app.main.create_local_qwen_speech_adapter", lambda *_: FakeSpeechAdapter())


@pytest.fixture
def client(tmp_path: object, fake_models: None) -> Iterator[TestClient]:
    database_path = os.path.join(str(tmp_path), "test.db")
    settings = Settings(
        app_env="development",
        database_url=f"sqlite+aiosqlite:///{database_path}",
        redis_url=None,
        auto_create_tables=True,
        jwt_secret="test-secret-that-is-definitely-long-enough",
        cors_origins=["http://testserver"],
        ai_mode="local",
        vision_provider="uniface",
        stt_provider="qwen3_asr",
    )
    with TestClient(create_app(settings), client=("127.0.0.1", 50000)) as test_client:
        yield test_client


@pytest.fixture
def auth(client: TestClient) -> dict[str, object]:
    response = client.post(
        "/api/v1/auth/register",
        json={
            "email": "user@example.com",
            "password": "correct-horse-battery-staple",
            "display_name": "테스터",
        },
    )
    assert response.status_code == 201
    return response.json()


def bearer(auth: dict[str, object]) -> dict[str, str]:
    return {"Authorization": f"Bearer {auth['access_token']}"}
