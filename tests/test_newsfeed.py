"""newsfeed 대상: 안전장치와, 있는 결함만 잡는지(구현 계획 1-4 · 1-5)."""
from collections import Counter
from pathlib import Path
from random import Random

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from harness.explore import Case, make_case, run_case
from harness.schedule import Result
from harness.target import load_target


@pytest.fixture
def newsfeed():
    return load_target("newsfeed")


def newsfeed_case(newsfeed, seed: int, ops: list[dict], schedule=()) -> Case:
    return Case("newsfeed", "fanout", seed, ops, list(schedule), [], newsfeed.make_world(seed))


def overlap(a: int, b: int) -> list[int]:
    """작업 0(문장 a개)과 1(문장 b개)이 둘 다 커밋만 남긴 뒤 차례로 커밋하는 순서."""
    return [0] * (a - 1) + [1] * (b - 1) + [0, 1]


def broken(out) -> set[str]:
    return {v.invariant for v in out.violations}


async def test_reset_refuses_other_database(engine, newsfeed):
    import app.writes
    init = Path(app.writes.__file__).parents[1] / "db" / "init"
    admin = engine.execution_options(isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text("DROP DATABASE IF EXISTS tch_guard_test"))
        await conn.execute(text("CREATE DATABASE tch_guard_test"))
    other = create_async_engine(engine.url.set(database="tch_guard_test"), poolclass=NullPool)
    try:
        async with other.begin() as conn:  # 진짜 스키마여야 안전장치가 없을 때 정말 지워진다
            raw = (await conn.get_raw_connection()).driver_connection
            for sql in sorted(init.glob("*.sql")):
                await raw.execute(sql.read_text(encoding="utf-8"))
            await conn.execute(text("INSERT INTO users (username) VALUES ('keep')"))
        with pytest.raises(RuntimeError):
            await newsfeed.reset(other, "fanout", newsfeed.make_world(1))
        async with other.connect() as conn:
            assert (await conn.execute(text("SELECT username FROM users"))).scalars().all() == ["keep"]
    finally:
        await other.dispose()
        async with admin.connect() as conn:
            await conn.execute(text("DROP DATABASE tch_guard_test WITH (FORCE)"))


async def test_create_and_approve_break_i1_only_when_overlapped(engine, newsfeed):
    def case(seed, user, schedule):
        return newsfeed_case(newsfeed, seed, [
            {"op": "create_post", "me": 1, "club_id": 1, "visibility": "PRIVATE", "content": "new"},
            {"op": "approve", "me": 1, "club_id": 1, "user_id": user}], schedule)

    # 승인이 성공하는 것은 그 시드의 세계에서 그 사용자가 PENDING 일 때다
    for seed, user in ((s, u) for s in range(1, 10) for u in range(2, 6)):
        serial = await run_case(newsfeed, engine, case(seed, user, [0] * 20))
        if [r.status for r in serial.results] == ["ok", "ok"]:
            break
    else:
        pytest.fail("PENDING 회원이 있는 시드를 못 찾았다")
    a, b = serial.schedule.count(0), serial.schedule.count(1)
    assert serial.schedule == [0] * a + [1] * b
    assert broken(serial) == set()
    assert broken(await run_case(newsfeed, engine, case(seed, user, [1] * b + [0] * a))) == set()

    out = await run_case(newsfeed, engine, case(seed, user, overlap(a, b)))
    assert out.schedule == overlap(a, b)
    assert [r.status for r in out.results] == ["ok", "ok"]
    assert broken(out) == {"I1"}


DRIFT = text("SELECT c.post_id, c.like_count - (SELECT count(*) FROM likes l WHERE l.post_id = c.post_id)"
             " FROM post_counters c ORDER BY c.post_id")


async def drift(engine) -> dict[int, int]:
    """글마다 like_count 가 실제 좋아요 수에서 어긋난 값."""
    async with engine.connect() as conn:
        return {post: d for post, d in await conn.execute(DRIFT)}


async def liked_case(newsfeed, engine, second: int, first_drift: int = 0):
    """사용자 1 과 second 가 같은 글의 좋아요를 지운 뒤 다시 누르는 사례. 둘 다 볼 수 있는 글을 찾는다."""
    for seed, post in ((s, p) for s in range(1, 10) for p in range(1, 7)):
        if newsfeed.make_world(seed)["posts"][post - 1]["drift"] != first_drift:
            continue
        ops = [{"op": kind, "me": me, "post_id": post} for kind in ("unlike", "like") for me in (1, second)]
        # 취소 둘을 차례로 끝낸 뒤 좋아요 둘을 한 문장씩 번갈아 돌린다
        case = newsfeed_case(newsfeed, seed, ops, [0] * 5 + [1] * 5 + [2, 3] * 5)
        out = await run_case(newsfeed, engine, case)
        if all(r.status == "ok" for r in out.results):
            return case, out
    pytest.fail("둘 다 볼 수 있는 글이 있는 시드를 못 찾았다")


async def test_same_like_twice_is_not_a_violation(engine, newsfeed):
    _, out = await liked_case(newsfeed, engine, second=1)
    likes = [i for i in out.schedule if i > 1]
    assert likes[:4] == [2, 3, 2, 3]  # 둘 다 넣기까지 겹쳤다
    assert likes.count(2) == likes.count(3) + 1  # 먼저 넣은 쪽만 좋아요 수를 올렸다
    assert broken(out) == set()


@pytest.mark.parametrize("first_drift", [0, 1])  # +1 이면 잃은 갱신이 어긋남을 0 으로 가린다
async def test_read_then_write_like_count_breaks_i2(engine, newsfeed, monkeypatch, first_drift):
    import app.writes
    case, out = await liked_case(newsfeed, engine, 2, first_drift)
    assert broken(out) == set()  # like_count = like_count + 1

    async def racy_like(conn, me, post_id, impl):
        n = (await conn.execute(text("SELECT like_count FROM post_counters WHERE post_id = :p"),
                                {"p": post_id})).scalar_one()
        await conn.execute(text("INSERT INTO likes (post_id, user_id) VALUES (:p, :u)"), {"p": post_id, "u": me})
        await conn.execute(text("UPDATE post_counters SET like_count = :n WHERE post_id = :p"),
                           {"n": n + 1, "p": post_id})
        await conn.commit()

    monkeypatch.setattr(app.writes, "like", racy_like)
    out = await run_case(newsfeed, engine, case)
    assert [r.status for r in out.results] == ["ok"] * 4
    assert "I2" in broken(out)


@pytest.mark.parametrize("drifted, times, reconcile, found", [
    (True, 0, None, set()),  # 어긋난 그대로
    (True, 0, "ok", set()),  # 계약은 대조가 성공해도 처음 값을 허용한다
    (True, -1, "ok", set()),  # 대조가 0 으로 고쳤다
    (True, -1, None, {"I2"}),  # 대조 없이 0 이 되었다
    (True, -1, "killed", {"I2"}),
    (True, 1, "ok", {"I2"}),
    (False, 1, None, {"I2"}),
])
async def test_i2_allows_zero_only_after_reconcile(engine, newsfeed, locked, drifted, times, reconcile, found):
    ops, results = ([{"op": "reconcile_like_counts"}], [Result(reconcile)]) if reconcile else ([], [])
    await newsfeed.reset(engine, "fanout", newsfeed.make_world(100000))
    first = await drift(engine)
    post = next(p for p, d in first.items() if bool(d) == drifted)
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE post_counters SET like_count = like_count + :n WHERE post_id = :p"),
                           {"n": times * (first[post] or 1), "p": post})
    violations = await newsfeed.check(engine, "fanout", newsfeed_case(newsfeed, 100000, ops), results)
    assert {v.invariant for v in violations} == found


async def test_i4_counts_db_errors_of_requests_only(engine, newsfeed, locked):
    await newsfeed.reset(engine, "fanout", newsfeed.make_world(1))
    ops = [{"op": "like", "me": 1, "post_id": 1}, {"op": "reconcile_like_counts"}]
    results = [Result("error", "SQLSTATE 40P01 DBAPIError: deadlock detected")] * 2
    found = await newsfeed.check(engine, "fanout", newsfeed_case(newsfeed, 1, ops), results)
    assert [v.invariant for v in found] == ["I4"]
    assert "40P01" in found[0].detail


async def test_periodic_jobs_have_rows_to_fix(engine, newsfeed, locked):
    async def ranks(conn):
        return dict((await conn.execute(text("SELECT post_id, bucket FROM feed_rank_live"))).all())

    drifted = moved = expired = 0
    for seed in range(100000, 100020):
        await newsfeed.reset(engine, "live_rank", newsfeed.make_world(seed))
        before = await drift(engine)
        async with engine.connect() as conn:
            old = await ranks(conn)
            await newsfeed.bind({"op": "tick"}, "live_rank")(conn)
            await newsfeed.bind({"op": "reconcile_like_counts"}, "live_rank")(conn)
            new = await ranks(conn)
        drifted += any(before.values()) and any(d != before[p] for p, d in (await drift(engine)).items())
        moved += any(new[p] != old[p] for p in new)
        expired += len(new) < len(old)
    assert drifted >= 10 and moved >= 10 and expired >= 1


class NoCommit:
    """커밋을 건너뛰어 세계를 되돌릴 수 있게 한다."""

    def __init__(self, conn):
        self.execute = conn.execute

    async def commit(self):
        pass


async def test_generated_args_mostly_change_something(engine, newsfeed, locked):
    tables = ("posts", "post_counters", "likes", "club_members", "follows")
    state = text("SELECT " + ", ".join(
        f"(SELECT coalesce(jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)), '[]') FROM {t} t)::text" for t in tables))
    tried, changed, new_post = Counter(), Counter(), 0
    for seed in range(100000, 100120):
        await newsfeed.reset(engine, "fanout", newsfeed.make_world(seed))
        async with engine.connect() as conn:
            before = (await conn.execute(state)).one()
            for op in make_case(newsfeed, "fanout", seed).ops:
                if op.get("post_id", 0) > 6:  # 앞 작업이 만든 글이라 처음 세계에는 없다
                    new_post += 1
                    continue
                tried[op["op"]] += 1
                try:
                    await newsfeed.bind(op, "fanout")(NoCommit(conn))
                    changed[op["op"]] += (await conn.execute(state)).one() != before
                except (PermissionError, ValueError):
                    pass
                await conn.rollback()
    assert new_post > 0
    # 90% 는 성공할 인자다. 종류마다 수십 번뿐이라 넉넉히 잡는다
    del tried["reconcile_like_counts"]
    assert len(tried) == 10 and min(tried.values()) >= 15
    assert {op: f"{changed[op]}/{n}" for op, n in tried.items() if changed[op] < 0.7 * n} == {}


async def test_pair_args_succeed_in_the_first_world(engine, newsfeed, locked):
    tried = set()
    for seed in (1, 2, 3):
        world = newsfeed.make_world(seed)
        # 쌍의 자리마다 인자를 따로 고르므로 서로 다른 작업을 모두 돌린다
        ops = {str(op): op for pair in newsfeed.gen_pairs(Random(seed), "fanout", world) for op in pair}
        await newsfeed.reset(engine, "fanout", world)
        async with engine.connect() as conn:
            for op in ops.values():
                await newsfeed.bind(op, "fanout")(NoCommit(conn))  # 거절되면 예외가 난다
                await conn.rollback()
                tried.add(op["op"])
    assert len(tried) == 11


async def test_live_rank_runs_clean_in_series(engine, newsfeed):
    # 차례로 돌리면 어긋난 좋아요 수와 tick 이 고칠 줄이 있어도 위반이 아니다
    for seed in range(100000, 100010):
        case = make_case(newsfeed, "live_rank", seed)
        case.schedule = [0]
        assert broken(await run_case(newsfeed, engine, case)) <= {"I3"}
