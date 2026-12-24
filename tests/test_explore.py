"""사례 만들기 · 실행 · 줄이기와 알려진 위험(구현 계획 1-2 harness/explore.py · known.py)."""
import hashlib
import json
from dataclasses import asdict, replace

import pytest

import harness.explore as explore_mod
from harness.explore import Case, Outcome, Violation, make_case, minimize, overlapped, run_case
from harness.known import find_known
from harness.schedule import Result
from harness.target import load_target

BUMP = {"op": "bump", "row": 1}
NOISE = {"op": "noise"}


@pytest.mark.parametrize("impl", ["fanout", "live_rank"])
def test_make_case_is_pure_and_json(impl):
    target = load_target("newsfeed")
    cases = [make_case(target, impl, seed) for seed in range(50)]
    assert cases == [make_case(target, impl, seed) for seed in range(50)]
    assert [Case(**json.loads(json.dumps(asdict(c)))) for c in cases] == cases
    assert all(2 <= len(c.ops) <= 6 for c in cases)
    assert len({json.dumps(c.ops) for c in cases}) > 40  # 시드가 실제로 사례를 바꾼다


@pytest.mark.parametrize("given, actual", [
    ([1, 1, 1, 1, 0], [1, 1, 0, 0]),  # 끝난 작업의 차례는 건너뛴다
    ([1], [1, 0, 0, 1]),  # 다 쓰면 번호가 작은 작업부터 끝낸다
])
async def test_run_case_follows_schedule(engine, fake, given, actual):
    out = await run_case(fake, engine, Case("fake", "racy", 1, [NOISE, NOISE], given))
    assert out.schedule == actual


@pytest.mark.parametrize("case", [
    # 갱신 손실 뒤에 데드락까지 나는 순서
    Case("fake", "racy", 1, [BUMP, BUMP, {"op": "lock", "rows": [1, 2]}, {"op": "lock", "rows": [2, 1]}],
         [0, 1, 0, 1, 0, 1, 2, 3, 2, 3]),
    # 순서를 시드로 고르고 하나를 끊는다
    *(Case("fake", "racy", seed, [BUMP, BUMP, {"op": "lock", "rows": [1, 2]}, {"op": "lock", "rows": [2, 1]}],
           [], [[0, 3]]) for seed in range(3)),
])
async def test_same_case_gives_same_outcome(engine, fake, case):
    outs = [await run_case(fake, engine, case) for _ in range(5)]
    # 데드락 문구에는 프로세스 번호가 들어가므로 상태만 견준다
    seen = [(o.schedule, o.violations, [r.status for r in o.results]) for o in outs]
    assert seen == [seen[0]] * 5
    if case.schedule:
        assert [v.invariant for v in outs[0].violations] == ["LOST"]
        assert sorted(r.status for r in outs[0].results) == ["error", "ok", "ok", "ok"]


async def test_minimize_keeps_only_the_two_causes(engine, fake):
    ops = [NOISE, {"op": "other"}, BUMP, {"op": "bump", "row": 2}, NOISE, BUMP]
    case = Case("fake", "racy", 1, ops, [0, 2, 1, 5, 3, 2, 4, 5, 2, 5, 3, 0], [[4, 1]])
    small = await minimize(fake, engine, case, "LOST")
    # other 만 남기면 위반은 있지만 다른 불변식이다. 그쪽으로 줄이면 안 된다
    assert small.ops == [BUMP, BUMP]
    assert small.faults == []
    assert set(small.schedule) <= {0, 1}
    out = await run_case(fake, engine, small)
    assert [v.invariant for v in out.violations] == ["LOST"]


async def test_minimize_keeps_the_fault_that_causes_it(engine, fake):
    case = Case("fake", "racy", 1, [NOISE, {"op": "half"}], [0, 1, 1, 0, 1], [[0, 1], [1, 3]])
    small = await minimize(fake, engine, case, "HALF")
    assert (small.ops, small.faults) == ([{"op": "half"}], [[0, 3]])


async def test_minimize_retries_ops_after_schedule_shrinks(monkeypatch):
    # x 는 순서가 길 때만 필요하다. 순서를 줄인 뒤 다시 돌아야 x 가 빠진다. 순서는 뒤에서부터 줄어 [0] 이 남는다
    async def fake_run(target, engine, c):
        names = [op["op"] for op in c.ops]
        hit = {"a", "b"} <= set(names) and ("x" in names or len(c.schedule) <= 2)
        return Outcome([Violation("V", "")] if hit else [], list(c.schedule), [])

    monkeypatch.setattr(explore_mod, "run_case", fake_run)
    case = Case("fake", "racy", 1, [{"op": "a"}, {"op": "x"}, {"op": "b"}], [0, 1, 2, 0])
    small = await minimize(None, None, case, "V")
    assert [op["op"] for op in small.ops] == ["a", "b"]


async def test_minimize_drops_op_that_held_the_last_turn(monkeypatch):
    # 하나 남은 차례가 상관없는 x 의 것이어도 x 를 뺄 수 있어야 한다
    async def fake_run(target, engine, c):
        hit = {"a", "b"} <= {op["op"] for op in c.ops}
        return Outcome([Violation("V", "")] if hit else [], list(c.schedule), [])

    monkeypatch.setattr(explore_mod, "run_case", fake_run)
    case = Case("fake", "racy", 1, [{"op": "a"}, {"op": "x"}, {"op": "b"}], [1])
    small = await minimize(None, None, case, "V")
    assert [op["op"] for op in small.ops] == ["a", "b"]


KILLED = replace(Case("newsfeed", "fanout", 1, [{"op": "approve"}, {"op": "create_post"}]), faults=[[0, 1]])
KNOWN = [{"id": "k", "invariant": "I1", "impl": "fanout", "ops": ["create_post", "approve"], "reason": "r"}]
SAME = Case("newsfeed", "fanout", 1, [{"op": "approve"}, {"op": "create_post"}])


def test_known_matches_same_ops_in_any_order():
    assert find_known(KNOWN, SAME, "I1") == KNOWN[0]


def test_known_tells_fault_apart():
    with_fault = [{**KNOWN[0], "fault": True}]
    assert find_known(with_fault, KILLED, "I1") == with_fault[0]
    assert find_known(with_fault, SAME, "I1") is None
    assert find_known(KNOWN, KILLED, "I1") is None  # fault 가 없으면 false 다


@pytest.mark.parametrize("case, invariant", [
    (SAME, "I2"),
    (replace(SAME, impl="live_rank"), "I1"),
    (replace(SAME, ops=SAME.ops[:1]), "I1"),
    (replace(SAME, ops=[*SAME.ops, {"op": "follow"}]), "I1"),
])
def test_any_difference_is_a_new_violation(case, invariant):
    assert find_known(KNOWN, case, invariant) is None


@pytest.mark.parametrize("schedule, second, pairs", [
    ([0, 1, 0, 1], "ok", {("like", "noise")}),
    ([0, 1, 1, 0], "ok", {("like", "noise")}),
    ([0, 0, 1, 1], "ok", set()),  # 차례로 돌았다
    ([0, 1, 0, 1], "rejected", set()),
])
def test_only_successful_overlaps_are_counted(schedule, second, pairs):
    case = Case("fake", "atomic", 1, [NOISE, {"op": "like"}])
    assert overlapped(case, Outcome([], schedule, [Result("ok"), Result(second)])) == pairs


def test_make_case_with_only_makes_just_those_ops():
    target = load_target("newsfeed")
    only = {"approve", "follow"}
    cases = [make_case(target, "fanout", seed, only=only) for seed in range(30)]
    assert {op["op"] for c in cases for op in c.ops} <= only


# 묶음 2 이전 코드(4e54fbf)로 시드 0 ~ 49 의 사례를 만들어 구한 값. only · must 없이는 사례가 바뀌지 않아야 한다
OLD_CASES = {"fanout": "4f5f840f725f98b9c5362b7da65b568830c75728b3aaa1ea42628235f46473fe",
             "live_rank": "71b1d5c0e8d51f1302c87f358629de048bcb42d590441c9f30966694c0cfc8b0"}


@pytest.mark.parametrize("impl", OLD_CASES)
def test_make_case_without_must_is_same_as_before(impl):
    target = load_target("newsfeed")
    dump = json.dumps([asdict(make_case(target, impl, s)) for s in range(50)], sort_keys=True)
    assert hashlib.sha256(dump.encode()).hexdigest() == OLD_CASES[impl]


def test_make_case_with_must_always_has_the_must_op():
    target = load_target("newsfeed")
    cases = [make_case(target, "fanout", s, must={"approve"}) for s in range(30)]
    assert all(any(op["op"] == "approve" for op in c.ops) for c in cases if c.ops)
    assert sum(bool(c.ops) for c in cases) > 20  # 다시 뽑으면 대부분 얻는다


def test_make_case_with_must_keeps_seed_and_only():
    target = load_target("newsfeed")
    only = {"approve", "follow"}
    case = make_case(target, "fanout", 7, only=only, must={"approve"})
    assert {op["op"] for op in case.ops} <= only and case.seed == 7


def test_make_case_with_empty_only_has_no_ops():
    assert make_case(load_target("newsfeed"), "fanout", 1, only=set()).ops == []


def test_make_case_has_no_ops_when_must_op_cannot_be_drawn():
    assert make_case(load_target("newsfeed"), "fanout", 1, only={"follow"}, must={"approve"}).ops == []


async def test_explore_skips_cases_that_have_no_ops(engine, fake_target, fake, tmp_path):
    runs = 5
    report = await explore_mod.explore(fake_target, engine, "atomic", 1, runs, tmp_path / "out",
                                       only={"noise"}, must={"bump"})  # bump 는 뽑을 수 없다
    # 보고서 키 이름은 계약에 없어 only · must · skipped 로 가정했다
    assert (sorted(report["only"]), sorted(report["must"]), report["skipped"]) == (["noise"], ["bump"], runs)
    assert report["executions"] == 0


async def test_explore_counts_only_executed_cases(monkeypatch, engine, fake_target, fake, tmp_path):
    real = make_case

    def half_empty(target, impl, seed, only=None, must=None, steps=None):
        case = real(target, impl, seed, only=only, must=must)
        return replace(case, ops=[]) if seed % 2 == 0 else case  # 짝수 시드는 뽑지 못한 사례
    monkeypatch.setattr(explore_mod, "make_case", half_empty)
    report = await explore_mod.explore(fake_target, engine, "atomic", 1, 6, tmp_path / "out",
                                       only={"bump", "noise"}, must={"bump"})
    assert (report["skipped"], report["executions"]) == (3, 3 * explore_mod.ORDERS)


def test_make_case_with_steps_cuts_anywhere_in_the_op():
    target = load_target("newsfeed")
    steps = dict.fromkeys(target.op_names("fanout"), 30)
    pairs = [(make_case(target, "fanout", s), make_case(target, "fanout", s, steps=steps)) for s in range(100)]
    assert [a.ops for a, _ in pairs] == [b.ops for _, b in pairs]
    cuts = [n for _, b in pairs for _, n in b.faults]
    assert min(cuts) >= 1 and explore_mod.MAX_STATEMENT < max(cuts) <= 30
    short = dict.fromkeys(steps, 1)
    assert {n for s in range(100) for _, n in make_case(target, "fanout", s, steps=short).faults} == {1}


async def test_run_case_snap_holds_tables_before_and_after(engine, fake):
    out = await run_case(fake, engine, Case("fake", "atomic", 1, [BUMP]), snap=True)
    before, after = ({r["id"]: r["n"] for r in s["tch_test"]} for s in (out.base, out.state))
    assert (before, after) == ({1: 0, 2: 0}, {1: 1, 2: 0})
    assert out.commits == [(0, 2)]


async def test_minimize_keeps_an_after_fault(engine, fake):
    case = Case("fake", "atomic", 1, [NOISE, {"op": "half"}], [], [[1, 2, "after"]])  # a 만 커밋된다
    small = await minimize(fake, engine, case, "HALF")
    assert (small.ops, small.faults) == ([{"op": "half"}], [[0, 2, "after"]])
