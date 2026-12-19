import os
from pathlib import Path

from sqlalchemy import URL
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

ENV_FILE = Path(__file__).parents[1] / ".env"


def load_env() -> None:
    """docker compose 가 읽는 .env 를 같이 쓴다. 이미 있는 환경 변수가 이긴다."""
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            key, eq, value = line.partition("=")
            if eq and not key.startswith("#"):
                os.environ.setdefault(key.strip(), value.strip())


def make_engine() -> AsyncEngine:
    load_env()
    return create_async_engine(URL.create(
        "postgresql+asyncpg", os.environ.get("POSTGRES_USER") or "feed", os.environ["POSTGRES_PASSWORD"],
        "127.0.0.1", 55460, os.environ.get("HARNESS_DB") or "feed_harness",
    ))
