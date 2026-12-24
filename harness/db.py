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


def make_engine(target=None, database: str | None = None) -> AsyncEngine:
    """DB 이름은 대상의 database 속성이다. 없으면 feed_harness. 일꾼 프로세스는 HARNESS_DB 로 자기 복사본을 쓴다."""
    load_env()
    return create_async_engine(URL.create(
        "postgresql+asyncpg", os.environ.get("POSTGRES_USER") or "feed", os.environ["POSTGRES_PASSWORD"],
        "127.0.0.1", 55460, database or os.environ.get("HARNESS_DB") or getattr(target, "database", "feed_harness"),
        # 막힌 작업은 데드락 검사가 지나갈 때까지 기다리므로(schedule.py) 짧게 둔다. 시험용 DB 라 커밋을 디스크까지 기다리지 않는다
    ), connect_args={"server_settings": {"deadlock_timeout": "30ms", "synchronous_commit": "off", "jit": "off"}})
