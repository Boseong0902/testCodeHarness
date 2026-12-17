"""스케줄러(구현 계획 1-2 harness/schedule.py)."""
from sqlalchemy import text

from harness.schedule import run_steps


def scripted(order, seen=None):
    """order 를 차례로 고르고, 다 쓰면 번호가 작은 것을 고른다. seen 에 그때의 ready 를 남긴다."""
    left = list(order)

    def choose(ready):
        if seen is not None:
            seen.append(list(ready))
        return left.pop(0) if left else min(ready)
    return choose


async def rows(engine):
    async with engine.connect() as conn:
        return (await conn.execute(text("SELECT n FROM tch_test ORDER BY id"))).scalars().all()


def adder(*ids):
    async def op(conn):
        for i in ids:
            await conn.execute(text("UPDATE tch_test SET n = n + 1 WHERE id = :i"), {"i": i})
        await conn.commit()
    return op


async def test_statements_run_in_chosen_order(engine, fake):
    ran = []

    def op(i):
        async def run(conn):
            for _ in range(3):
                # 시각은 DB 가 문장을 실행한 때다
                at = (await conn.execute(text("SELECT clock_timestamp()"))).scalar_one()
                ran.append((at, i))
            await conn.commit()
        return run

    trace = await run_steps(engine, [op(0), op(1)], scripted([1, 0, 0, 1, 1, 1, 0, 0]))
    assert trace.schedule == [1, 0, 0, 1, 1, 1, 0, 0]
    assert [i for _, i in sorted(ran)] == [1, 0, 0, 1, 1, 0]  # 커밋(작업마다 네 번째)을 뺀 순서
    assert [r.status for r in trace.results] == ["ok", "ok"]


async def test_other_ops_progress_while_one_waits_for_lock(engine, fake):
    seen = []
    # 0 이 1번 행을 잠그고, 1 이 그 행에서 막히고, 2 가 끝까지 간 뒤 0 이 커밋한다
    trace = await run_steps(engine, [adder(1), adder(1), adder(2)], scripted([0, 1, 2, 2, 0, 1], seen))
    assert trace.schedule == [0, 1, 2, 2, 0, 1]
    assert seen[2:5] == [[0, 2], [0, 2], [0]]  # 막힌 1 은 고를 수 없다
    assert [r.status for r in trace.results] == ["ok"] * 3
    assert await rows(engine) == [2, 1]


async def test_deadlock_is_error_with_sqlstate(engine, fake):
    trace = await run_steps(engine, [adder(1, 2), adder(2, 1)], scripted([0, 1, 0, 1]))
    assert sorted(r.status for r in trace.results) == ["error", "ok"]
    assert "40P01" in next(r.detail for r in trace.results if r.status == "error")
    assert await rows(engine) == [1, 1]  # 희생된 쪽의 변경은 남지 않는다


async def test_killed_op_leaves_nothing_and_frees_its_lock(engine, fake):
    # 0 은 고친 뒤 커밋(두 번째 문장) 앞에서 끊긴다. 1 은 0 의 잠금을 기다리고 있었다
    trace = await run_steps(engine, [adder(1), adder(1)], scripted([0, 1, 0, 1]), faults=[(0, 2)])
    assert [r.status for r in trace.results] == ["killed", "ok"]
    assert await rows(engine) == [1, 0]


async def test_rejection_is_not_error(engine, fake):
    def raises(exc):
        async def op(conn):
            await conn.execute(text("SELECT 1"))
            raise exc
        return op

    async def duplicate(conn):
        await conn.execute(text("INSERT INTO tch_test (id) VALUES (1)"))

    trace = await run_steps(engine, [raises(PermissionError("no")), raises(ValueError("no")),
                                     raises(KeyError("bug")), duplicate], min)
    assert [r.status for r in trace.results] == ["rejected", "rejected", "error", "error"]
    assert "23505" in trace.results[3].detail
