"""훑기(구현 계획 7-1 harness/sweep.py · parallel.py)."""
import asyncio
import json
import os
import sys

import pytest
from sqlalchemy import text

from harness import known, parallel
from harness import sweep as sweep_mod
from harness.__main__ import main
from harness.db import make_engine
from harness.explore import Case, Finds, summary
from harness.parallel import run_all
from harness.sweep import Sweep
from harness.target import load_target


class SweepTarget:
    """작업마다 정해진 의심(SERIAL · TWICE · RETRY)을 내거나 내지 않는 대상. 인자는 늘 같다."""

    name = "tch_sweep"
    impls = ["x"]
    later = None
    names = ["add", "lost", "set", "token", "claim", "once", "lease", "close", "reject"]

    def op_names(self, impl):
        return list(self.names)

    def gen_ops(self, rng, impl, seed, only=None):
        return [{"op": n} for n in sorted(self.names if only is None else only)] * 2

    async def reset(self, engine, impl, seed):
        async with engine.begin() as conn:
            if not (await conn.execute(text("SELECT current_database()"))).scalar_one().endswith("_harness"):
                raise RuntimeError("시험용 DB 가 아니다")
            await conn.execute(text("CREATE TABLE IF NOT EXISTS tch_row (id int PRIMARY KEY, n int DEFAULT 0,"
                                    " flag text, lease boolean DEFAULT false, done boolean DEFAULT false, token text)"))
            await conn.execute(text("CREATE TABLE IF NOT EXISTS tch_log (id serial PRIMARY KEY,"
                                    " at timestamptz DEFAULT clock_timestamp())"))
            await conn.execute(text("TRUNCATE tch_row, tch_log RESTART IDENTITY"))
            await conn.execute(text("INSERT INTO tch_row (id) VALUES (1)"))

    def bind(self, op, impl):
        async def run(conn):
            async def q(sql, **params):
                return await conn.execute(text(sql), params)

            log = "INSERT INTO tch_log DEFAULT VALUES"
            kind = op["op"]
            if kind == "add":  # 보낼 때마다 한 줄
                await q(log)
            elif kind == "lost":  # 읽은 값에 더해 쓴다
                n = (await q("SELECT n FROM tch_row WHERE id = 1")).scalar_one()
                await q("UPDATE tch_row SET n = :n WHERE id = 1", n=n + 1)
            elif kind == "set":  # 멱등
                await q("UPDATE tch_row SET n = 5 WHERE id = 1")
            elif kind == "token":  # 돌릴 때마다 다른 값
                await q("UPDATE tch_row SET token = gen_random_uuid()::text WHERE id = 1")
            elif kind == "claim":  # 잠그지 않고 보고 만든다. 차례로는 한 번만 생긴다
                if (await q("SELECT flag FROM tch_row WHERE id = 1")).scalar_one() is None:
                    await q(log)
                    await q("UPDATE tch_row SET flag = 'busy' WHERE id = 1")
            elif kind == "once":  # 잠그고 보고, 두 번째는 거절한다
                if (await q("SELECT flag FROM tch_row WHERE id = 1 FOR UPDATE")).scalar_one():
                    raise ValueError("이미 했다")
                await q(log)
                await q("UPDATE tch_row SET flag = 'used' WHERE id = 1")
            elif kind == "lease":  # 선점을 먼저 커밋한다. 사이에서 끊기면 선점이 남는다
                got = await q("UPDATE tch_row SET lease = true WHERE id = 1 AND NOT lease AND NOT done")
                await conn.commit()
                if got.rowcount:
                    await q(log)
                    await q("UPDATE tch_row SET done = true, lease = false WHERE id = 1")
            elif kind == "close":
                await q("UPDATE tch_row SET flag = 'closed' WHERE id = 1")
            elif kind == "wait":  # later: 시간이 지나 선점이 풀린다
                await q("UPDATE tch_row SET lease = false")
            elif kind == "reject":
                raise ValueError("늘 거절")
            await conn.commit()
        return run

    async def check(self, engine, impl, case, results):
        return []


@pytest.fixture
def sweeper(monkeypatch):
    target = SweepTarget()
    # 인자가 늘 같아 시드를 더 봐도 같은 것을 다시 돌릴 뿐이다
    monkeypatch.setattr(sweep_mod, "INSTANCES", 1)
    monkeypatch.setattr(sweep_mod, "SEEDS", 3)
    monkeypatch.setitem(sys.modules, "targets.tch_sweep", target)
    yield target

    async def drop():
        engine = make_engine()
        async with engine.begin() as conn:
            await conn.execute(text("DROP TABLE IF EXISTS tch_row, tch_log"))
        await engine.dispose()
    asyncio.run(drop())


async def swept(target, engine, out, how, *names):
    await target.reset(engine, "x", 0)  # 진짜 대상처럼 견주기 전에 표가 있어야 한다
    finds = Finds(target, engine, out)
    sweep = await Sweep.create(target, "x", finds)
    await getattr(sweep, how)(*names)
    return finds


def invariants(finds):
    return sorted(v["invariant"] for v in finds.found.values())


@pytest.mark.parametrize("op, found", [
    ("add", ["TWICE"]),  # 커밋 뒤에 끊고 다시 보낸 것은 TWICE 와 같은 결과라 RETRY 로 적지 않는다
    ("lost", ["SERIAL", "TWICE"]),
    ("set", []),  # 멱등
    ("token", []),  # 돌릴 때마다 다른 칸은 견주지 않는다
    ("claim", ["SERIAL"]),
    ("once", []),  # 한쪽이 거절된다
    ("lease", ["RETRY"]),
])
async def test_alone_reports_exactly_the_suspicions_of_the_op(sweeper, engine, tmp_path, op, found):
    finds = await swept(sweeper, engine, tmp_path, "alone", op)
    assert invariants(finds) == found
    assert all(v["status"] == "undecided" for v in finds.found.values())
    assert finds.not_swept == []


async def test_later_runs_between_the_cut_and_the_resend(sweeper, engine, tmp_path):
    sweeper.later = "wait"  # 선점이 풀린 뒤 다시 보내면 한 번 성공한 것과 같다
    finds = await swept(sweeper, engine, tmp_path, "alone", "lease")
    assert invariants(finds) == []
    assert "wait" not in finds.stats  # 대상의 작업이 아니라 세지 않는다
    assert finds.stats["lease"]["killed"] > 0


@pytest.mark.parametrize("a, b, found", [("claim", "close", ["SERIAL"]), ("add", "set", [])])
async def test_pair_finds_only_interleavings_no_serial_order_gives(sweeper, engine, tmp_path, a, b, found):
    finds = await swept(sweeper, engine, tmp_path, "pair", a, b)
    assert invariants(finds) == found


@pytest.mark.parametrize("how, names, said", [
    ("alone", ("reject",), "reject 은 "),
    ("pair", ("add", "reject"), "add + reject 은 "),
])
async def test_what_could_not_be_swept_is_in_not_checked(sweeper, engine, tmp_path, how, names, said):
    finds = await swept(sweeper, engine, tmp_path, how, *names)
    lines = summary(sweeper, "x", 1, 0, finds)["not_checked"]
    assert any(x.startswith(said) and "훑지 못했다" in x for x in lines)


@pytest.mark.parametrize("op, invariant, fault", [
    ("add", "TWICE", False), ("claim", "SERIAL", False), ("lease", "RETRY", True),
])
async def test_suspicion_accepted_in_known_json_is_known(sweeper, engine, tmp_path, monkeypatch, op, invariant, fault):
    folder = tmp_path / "targets" / sweeper.name
    folder.mkdir(parents=True)
    (folder / "known.json").write_text(json.dumps(
        [{"id": "k", "invariant": invariant, "impl": "x", "ops": [op], "fault": fault, "reason": "r"}]), encoding="utf-8")
    monkeypatch.setattr(known, "TARGETS", tmp_path / "targets")
    finds = await swept(sweeper, engine, tmp_path / "out", "alone", op)
    assert [(v["invariant"], v["status"], v["known_id"]) for v in finds.found.values()] == [(invariant, "known", "k")]


def test_changed_with_only_suspicions_exits_0(sweeper, monkeypatch, tmp_path):
    sweeper.names = ["add"]
    monkeypatch.setattr(sys, "argv", ["harness", "changed", "--target", "tch_sweep", "--impl", "x", "--ops", "add",
                                      "--runs", "1", "--out", str(tmp_path)])
    assert main() == 0
    [path] = tmp_path.glob("*/report.json")
    report = json.loads(path.read_text(encoding="utf-8"))
    assert [(v["invariant"], v["status"]) for v in report["violations"]] == [("TWICE", "undecided")]


async def test_jobs_refuse_to_copy_a_database_that_is_not_for_tests(tmp_path):
    engine = make_engine(database="postgres")
    with pytest.raises(RuntimeError, match="복사하지 않는다"):
        await run_all("newsfeed", None, engine, "fanout", tmp_path, [], set(), set(), {}, 2)


async def test_two_jobs_find_the_same_as_one_and_leave_no_copy(tmp_path):
    target = load_target("newsfeed")
    tasks = [("seeds", 2, 1), ("seeds", 3, 1)]  # 둘 다 I1 이 나는 가장 싼 시드
    ops = {"approve", "create_post"}
    found = []
    for jobs in (1, 2):
        engine = make_engine(target)
        try:
            finds = await run_all("newsfeed", target, engine, "fanout", tmp_path / str(jobs), tasks, ops, ops, {}, jobs)
        finally:
            await engine.dispose()
        found.append(sorted((v["invariant"], sorted(v["ops"]), v["fault"]) for v in finds.found.values()))
    assert found[0] == found[1] != []
    engine = make_engine(database="postgres")
    mine = f"{make_engine(target).url.database.removesuffix('_harness')}_w{os.getpid()}_%"  # 다른 실행의 복사본은 보지 않는다
    async with engine.connect() as conn:
        left = (await conn.execute(text("SELECT datname FROM pg_database WHERE datname LIKE :m"), {"m": mine})
                ).scalars().all()
    await engine.dispose()
    assert left == []


class PairTarget(SweepTarget):
    """left 와 right 의 인자가 시드마다 다르다. 0 · 1 은 다른 줄, 2 는 같은 줄에 같은 값, 3 은 같은 줄에 다른 값을 쓴다."""

    async def reset(self, engine, impl, seed):
        await super().reset(engine, impl, seed)
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO tch_row (id) VALUES (2)"))

    def op_names(self, impl):
        return ["left", "right"]

    def gen_ops(self, rng, impl, seed, only=None):
        row, value = [(2, "x"), (2, "x"), (1, "x"), (1, "y")][seed % 4]
        return [{"op": "left", "row": 1, "v": "x"}, {"op": "right", "row": row, "v": value}]

    def bind(self, op, impl):
        async def run(conn):
            await conn.execute(text("UPDATE tch_row SET flag = :v WHERE id = :row"), {"v": op["v"], "row": op["row"]})
            await conn.commit()
        return run


async def test_pair_picks_an_order_dependent_and_an_order_free_but_touching_instance(sweeper, engine, tmp_path, monkeypatch):
    monkeypatch.setattr(sweep_mod, "INSTANCES", 2)
    monkeypatch.setattr(sweep_mod, "SEEDS", 4)
    target = PairTarget()
    await target.reset(engine, "x", 0)
    sweep = await Sweep.create(target, "x", Finds(target, engine, tmp_path))
    # 영향이 없는 0 · 1 이 먼저 나와도 뒤의 둘을 고른다
    picked, apart = await sweep.instances("left", "right")
    assert ([seed for seed, _, _ in picked], apart) == ([3, 2], 2)


def pair_case(target, op, schedule, faults=(), later=None):
    ops = [{"op": op}, *([{"op": later}] if later else []), {"op": op}]
    return Case(target.name, "x", 0, ops, schedule, list(faults))


IN_TURN = [0] * 20 + [1] * 20 + [2] * 20


@pytest.mark.parametrize("op, schedule, faults, later, said", [
    ("add", IN_TURN, (), None, ["TWICE"]),
    ("claim", [0] + [1] * 20 + [0] * 20, (), None, ["SERIAL"]),  # 0 이 읽은 뒤 1 이 끝까지 끼어든다
    ("lease", IN_TURN, [[0, 3]], None, ["RETRY"]),  # 선점을 커밋한 뒤에 끊는다
    ("lease", IN_TURN, [[0, 3]], "wait", []),
    ("add", IN_TURN, (), "wait", ["TWICE"]),  # 끊기 없이 시간을 보내는 작업이 낀 사례
    ("set", IN_TURN, (), None, []),
])
async def test_recheck_finds_again_what_the_saved_case_showed(sweeper, engine, tmp_path, op, schedule, faults, later, said):
    sweeper.later = later
    await sweeper.reset(engine, "x", 0)
    sweep = await Sweep.create(sweeper, "x", Finds(sweeper, engine, tmp_path))
    lines = await sweep.recheck(pair_case(sweeper, op, schedule, faults, later))
    assert [line.split(":")[0] for line in lines] == said


async def test_pair_without_shared_effect_is_not_interleaved_and_is_listed(sweeper, engine, tmp_path):
    finds = await swept(sweeper, engine, tmp_path, "pair", "add", "set")
    [line] = finds.not_swept
    assert line.startswith("add + set 은 서로 영향을 주는 인자를 찾지 못해")
    assert finds.stats == {}  # 끼어들기를 한 번도 하지 않았다


class ExpiringTarget(SweepTarget):
    """later 가 요청과 무관한 줄(2번)의 상태도 바꾼다."""

    later = "expire"

    async def reset(self, engine, impl, seed):
        await super().reset(engine, impl, seed)
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO tch_row (id) VALUES (2)"))

    def bind(self, op, impl):
        if op["op"] != "expire":
            return super().bind(op, impl)

        async def run(conn):
            await conn.execute(text("UPDATE tch_row SET lease = false WHERE id = 1"))
            await conn.execute(text("UPDATE tch_row SET flag = 'EXPIRED' WHERE id = 2"))
            await conn.commit()
        return run


@pytest.mark.parametrize("op", ["set", "lease"])
async def test_what_later_changes_elsewhere_is_not_a_retry_gap(sweeper, engine, tmp_path, op):
    finds = await swept(ExpiringTarget(), engine, tmp_path, "alone", op)
    assert invariants(finds) == []


async def test_noise_learned_by_one_task_does_not_reach_the_next(sweeper, engine, tmp_path, monkeypatch):
    seen = []

    async def learn(sweep, task, *rest):
        seen.append(("tch_row", "token") in sweep.cmp.noise)
        sweep.cmp.noise.add(("tch_row", "token"))

    monkeypatch.setattr(parallel, "run_task", learn)
    await sweeper.reset(engine, "x", 0)
    await parallel.run_here(sweeper, engine, "x", tmp_path, [("first",), ("second",)], set(), set(), {})
    assert seen == [False, False]
