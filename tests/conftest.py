import asyncio
import socket
import sys
from collections import Counter

import pytest
from sqlalchemy import text

from harness.db import make_engine
from harness.__main__ import main
from harness.explore import LOCK_KEY, Violation
from harness.target import load_target


_only_one = socket.socket()


def pytest_sessionstart():
    """시험 둘이 같이 돌면 tch_test 표와 임시 DB 를 서로 지운다. 포트를 쥐어 두 번째 실행을 막는다."""
    try:
        _only_one.bind(("127.0.0.1", 55461))
    except OSError:
        pytest.exit("이 저장소의 다른 pytest 가 돌고 있다. 끝난 뒤 다시 돌린다", returncode=3)


@pytest.fixture
async def engine():
    engine = make_engine()
    yield engine
    await engine.dispose()


@pytest.fixture
def cli(monkeypatch):
    """harness 명령을 이 프로세스에서 부르고 종료 코드를 돌려준다."""
    def run(*args):
        monkeypatch.setattr(sys, "argv", ["harness", *map(str, args)])
        return main()
    return run


async def _admin(*statements):
    engine = make_engine()
    async with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
        for sql in statements:
            await conn.execute(text(sql))
    await engine.dispose()


async def _load_schema(init):
    engine = make_engine()
    async with engine.begin() as conn:
        raw = (await conn.get_raw_connection()).driver_connection
        for sql in sorted(init.glob("*.sql")):
            await raw.execute(sql.read_text(encoding="utf-8"))
    await engine.dispose()


@pytest.fixture
def temp_db(monkeypatch):
    """대상의 스키마만 있는 빈 DB 를 만들고 HARNESS_DB 로 고른다. 이름을 돌려주고 끝나면 지운다."""
    db = "t_tests_harness"
    init = load_target("newsfeed").NEWSFEED_PATH / "db" / "init"
    asyncio.run(_admin(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)", f"CREATE DATABASE {db}"))
    try:
        with monkeypatch.context() as m:
            m.setenv("HARNESS_DB", db)
            asyncio.run(_load_schema(init))
            yield db
    finally:
        asyncio.run(_admin(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)"))


@pytest.fixture
def query():
    """지금 고른 DB 에 문장 하나를 보내고 첫 열을 돌려준다."""
    def run(sql):
        async def go():
            engine = make_engine()
            async with engine.begin() as conn:
                r = await conn.execute(text(sql))
                rows = r.scalars().all() if r.returns_rows else []
            await engine.dispose()
            return rows
        return asyncio.run(go())
    return run


@pytest.fixture
async def locked(engine):
    """run_case 를 거치지 않고 세계를 만들 때, 같은 DB 를 쓰는 탐색과 겹치지 않게 하네스의 잠금을 잡는다."""
    async with engine.connect() as conn:
        await conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK_KEY})
        yield


class FakeTarget:
    """표 하나짜리 대상. impl 마다 결함이 다르다.

    racy: bump 가 읽은 값에 더해 쓰므로 겹치면 갱신을 잃는다. atomic: 결함이 없다.
    always: 늘 OTHER. flaky: 첫 검사에서만 FLAKY. mixed: 홀수 시드는 늘, 짝수 시드는 끊겨야만 MIX.
    paired: 무작위 탐색은 결함 없는 작업만 고르고, 쌍 훑기만 겹쳐야 어긋나는 bump 둘을 고른다.
    ordered: 쌍의 둘째가 첫째의 커밋을 봤을 때만 어긋난다. 겹치면 멀쩡하고 차례로 돌려야 드러난다.
    """

    name = "fake"
    impls = ["racy", "atomic", "always", "flaky", "mixed", "paired", "ordered"]
    checks = 0
    resets = 0  # 사례를 돌린 수와 같다
    fail_at_check = None  # 몇 번째 검사에서 하네스 실패를 낼까

    def make_world(self, seed):
        return {"rows": [1, 2]}

    def gen_pairs(self, rng, impl, world):
        bump, noise = {"op": "bump", "row": 1}, {"op": "noise"}
        return {"paired": [[noise, bump], [bump, bump], [noise, noise]],
                "ordered": [[bump, {"op": "after"}]]}.get(impl, [[noise, bump], [bump, noise], [bump, bump]])

    def gen_ops(self, rng, impl, world):
        if impl in ("paired", "ordered"):
            return [{"op": "noise"}, {"op": "noise"}]
        if impl == "always":
            return [{"op": "other"}]
        if impl == "mixed":
            return [{"op": "noise"}]
        if impl == "flaky":
            return [{"op": "noise"}, {"op": "noise"}]
        return [{"op": rng.choice(["bump", "noise"]), "row": 1} for _ in range(rng.randint(2, 6))]

    async def reset(self, engine, impl, world):
        self.resets += 1
        async with engine.begin() as conn:
            if not (await conn.execute(text("SELECT current_database()"))).scalar_one().endswith("_harness"):
                raise RuntimeError("시험용 DB 가 아니다")
            await conn.execute(text("CREATE TABLE IF NOT EXISTS tch_test"
                                    " (id int PRIMARY KEY, n int DEFAULT 0, a int DEFAULT 0, b int DEFAULT 0)"))
            await conn.execute(text("TRUNCATE tch_test"))
            await conn.execute(text("INSERT INTO tch_test (id) SELECT unnest(CAST(:r AS int[]))"), {"r": world["rows"]})

    def bind(self, op, impl):
        async def run(conn):
            if op["op"] == "bump" and impl in ("racy", "paired"):
                n = (await conn.execute(text("SELECT n FROM tch_test WHERE id = :r"), {"r": op["row"]})).scalar_one()
                await conn.execute(text("UPDATE tch_test SET n = :n WHERE id = :r"), {"n": n + 1, "r": op["row"]})
            elif op["op"] == "bump":
                await conn.execute(text("UPDATE tch_test SET n = n + 1 WHERE id = :r"), {"r": op["row"]})
            elif op["op"] == "lock":  # 적힌 순서대로 행을 잠근다
                for r in op["rows"]:
                    await conn.execute(text("UPDATE tch_test SET a = a + 1, b = b + 1 WHERE id = :r"), {"r": r})
            elif op["op"] == "half":  # 둘로 나눠 커밋한다. 사이에서 끊기면 a 와 b 가 어긋난다
                await conn.execute(text("UPDATE tch_test SET a = a + 1 WHERE id = 1"))
                await conn.commit()
                await conn.execute(text("UPDATE tch_test SET b = b + 1 WHERE id = 1"))
            elif op["op"] == "after":
                if (await conn.execute(text("SELECT n FROM tch_test WHERE id = 1"))).scalar_one():
                    await conn.execute(text("UPDATE tch_test SET a = a + 1 WHERE id = 1"))
            elif op["op"] == "bug":
                raise TypeError("작업을 잘못 불렀다")
            else:
                await conn.execute(text("SELECT 1"))
            await conn.commit()
        return run

    async def check(self, engine, impl, case, results):
        self.checks += 1
        if self.checks == self.fail_at_check:
            raise RuntimeError("하네스 실패")
        if impl == "flaky":
            return [Violation("FLAKY", "첫 검사에서만")] if self.checks == 1 else []
        if impl == "mixed":
            return [Violation("MIX", "")] if case.seed % 2 or results[0].status == "killed" else []
        done = Counter(op["row"] for op, r in zip(case.ops, results, strict=True)
                       if op["op"] == "bump" and r.status == "ok")
        async with engine.connect() as conn:
            rows = (await conn.execute(text("SELECT id, n, a, b FROM tch_test ORDER BY id"))).all()
        found = [Violation("LOST", f"{r.id}: {r.n} != {done[r.id]}") for r in rows if r.n != done[r.id]]
        found += [Violation("HALF", f"{r.id}: {r.a} != {r.b}") for r in rows if r.a != r.b]
        if any(op["op"] == "other" for op in case.ops):
            found.append(Violation("OTHER", "늘 나오는 다른 위반"))
        return found


@pytest.fixture
def fake_target():
    return FakeTarget()


@pytest.fixture
async def fake(engine, fake_target):
    await fake_target.reset(engine, "racy", fake_target.make_world(0))
    yield fake_target
    async with engine.begin() as conn:
        await conn.execute(text("DROP TABLE tch_test"))
