"""대상의 database 속성(구현 계획 7-1 harness/target.py)."""
from types import SimpleNamespace

import pytest

from harness.db import make_engine


@pytest.mark.parametrize("target, env, name", [
    (SimpleNamespace(database="other_harness"), None, "other_harness"),
    (SimpleNamespace(), None, "feed_harness"),
    (None, None, "feed_harness"),
    (SimpleNamespace(database="other_harness"), "copy_harness", "copy_harness"),  # 일꾼 프로세스의 복사본
])
def test_engine_uses_the_database_of_the_target(monkeypatch, target, env, name):
    if env:
        monkeypatch.setenv("HARNESS_DB", env)
    else:
        monkeypatch.delenv("HARNESS_DB", raising=False)
    assert make_engine(target).url.database == name
