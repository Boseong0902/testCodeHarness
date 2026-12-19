"""사례 만들기 · 실행 · 줄이기와 알려진 위험(구현 계획 1-2 harness/explore.py · known.py)."""
import json
from dataclasses import asdict, replace

import pytest

from harness.explore import Case, Outcome, make_case, minimize, overlapped, run_case
from harness.known import find_known
from harness.schedule import Result
from harness.target import load_target

BUMP = {"op": "bump", "row": 1}
NOISE = {"op": "noise"}


def fake_case(impl, seed, ops, schedule, faults=()):
    return Case("fake", impl, seed, ops, schedule, list(faults), {"rows": [1, 2]})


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
    out = await run_case(fake, engine, fake_case("racy", 1, [NOISE, NOISE], given))
    assert out.schedule == actual


# 한 행에서 기다리는 작업은 하나까지다. 둘이 줄 서면 PostgreSQL 이 깨우는 순서가 드물게 바뀐다(harness/schedule.py 의 한계)
ONE_WAITER = [BUMP, BUMP, {"op": "lock", "rows": [2, 3]}, {"op": "lock", "rows": [3, 2]}]


@pytest.mark.parametrize("case", [
    # 갱신 손실 뒤에 데드락까지 나는 순서
    Case("fake", "racy", 1, ONE_WAITER, [0, 1, 0, 1, 0, 1, 2, 3, 2, 3], [], {"rows": [1, 2, 3]}),
    # 순서를 시드로 고르고 하나를 끊는다
    *(Case("fake", "racy", seed, ONE_WAITER, [], [[0, 3]], {"rows": [1, 2, 3]}) for seed in range(3)),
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
    case = fake_case("racy", 1, ops, [0, 2, 1, 5, 3, 2, 4, 5, 2, 5, 3, 0], [[4, 1]])
    small = await minimize(fake, engine, case, "LOST")
    # other 만 남기면 위반은 있지만 다른 불변식이다. 그쪽으로 줄이면 안 된다
    assert small.ops == [BUMP, BUMP]
    assert small.faults == []
    assert set(small.schedule) <= {0, 1}
    out = await run_case(fake, engine, small)
    assert [v.invariant for v in out.violations] == ["LOST"]


async def test_minimize_keeps_the_fault_that_causes_it(engine, fake):
    case = fake_case("racy", 1, [NOISE, {"op": "half"}], [0, 1, 1, 0, 1], [[0, 1], [1, 3]])
    small = await minimize(fake, engine, case, "HALF")
    assert (small.ops, small.faults) == ([{"op": "half"}], [[0, 3]])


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
