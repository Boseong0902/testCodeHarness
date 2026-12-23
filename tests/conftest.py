import socket
from collections import Counter

import pytest
from sqlalchemy import text

from harness.db import make_engine
from harness.explore import LOCK_KEY, Violation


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
async def locked(engine):
    """run_case 를 거치지 않고 세계를 만들 때, 같은 DB 를 쓰는 탐색과 겹치지 않게 하네스의 잠금을 잡는다."""
    async with engine.connect() as conn:
        await conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK_KEY})
        yield


class FakeTarget:
    """표 하나짜리 대상. impl 마다 결함이 다르다.

    racy: bump 가 읽은 값에 더해 쓰므로 겹치면 갱신을 잃는다. atomic: 결함이 없다.
    always: 늘 OTHER. flaky: 첫 검사에서만 FLAKY. mixed: 홀수 시드는 늘, 짝수 시드는 끊겨야만 MIX.
    """

    name = "fake"
    impls = ["racy", "atomic", "always", "flaky", "mixed"]
    checks = 0
    fail_at_check = None  # 몇 번째 검사에서 하네스 실패를 낼까
    repo = None  # diff 를 뽑을 폴더. --since 시험이 정한다
    functions = {}  # 작업 이름 -> 그 작업을 구현한 함수. --since 시험이 정한다
    watched = {"LOST": ("tch_test",), "HALF": ("tch_test",)}

    def op_function(self, name):
        return self.functions.get(name)

    def op_names(self, impl):
        return ["bump", "noise", "fail", "half", "locked"]

    def gen_ops(self, rng, impl, seed, only=None):
        if impl == "always":
            return [{"op": "other"}]
        if impl == "mixed":
            return [{"op": "noise"}]
        if impl == "flaky":
            return [{"op": "noise"}, {"op": "noise"}]
        names = sorted(only) if only else ["bump", "noise"]
        return [{"op": rng.choice(names), "row": 1} for _ in range(rng.randint(2, 6))]

    async def reset(self, engine, impl, seed):
        async with engine.begin() as conn:
            if not (await conn.execute(text("SELECT current_database()"))).scalar_one().endswith("_harness"):
                raise RuntimeError("시험용 DB 가 아니다")
            await conn.execute(text("CREATE TABLE IF NOT EXISTS tch_test"
                                    " (id int PRIMARY KEY, n int DEFAULT 0, a int DEFAULT 0, b int DEFAULT 0)"))
            await conn.execute(text("TRUNCATE tch_test"))
            await conn.execute(text("INSERT INTO tch_test (id) VALUES (1), (2)"))

    def bind(self, op, impl):
        async def run(conn):
            if op["op"] == "bump" and impl == "racy":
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
            elif op["op"] == "fail":  # 늘 DB 오류로 끝난다. 발자국을 기록할 성공 실행이 없다
                await conn.execute(text("SELECT 1 / 0"))
            elif op["op"] == "locked":  # EXPLAIN 이 안 되는 문장(LOCK) 뒤에 쓴다
                await conn.execute(text("LOCK TABLE tch_test IN ROW EXCLUSIVE MODE"))
                await conn.execute(text("UPDATE tch_test SET n = n + 1 WHERE id = :r"), {"r": op["row"]})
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
    await fake_target.reset(engine, "racy", 0)
    yield fake_target
    async with engine.begin() as conn:
        await conn.execute(text("DROP TABLE tch_test"))
