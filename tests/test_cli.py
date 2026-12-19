"""종료 코드와 보고서(구현 계획 1-2 harness/__main__.py, 1-6)."""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text

from harness import known
from harness.db import make_engine
from harness.explore import ORDERS, Case, make_case
from harness.target import load_target

REPO = Path(__file__).parents[1]


@pytest.fixture
def target(monkeypatch, fake_target):
    monkeypatch.setitem(sys.modules, "targets.fake", fake_target)
    yield fake_target

    async def drop():
        engine = make_engine()
        async with engine.begin() as conn:
            await conn.execute(text("DROP TABLE IF EXISTS tch_test"))
        await engine.dispose()
    asyncio.run(drop())


@pytest.fixture
def write_known(monkeypatch, tmp_path):
    def write(**entry):
        (tmp_path / "targets" / "fake").mkdir(parents=True)
        (tmp_path / "targets" / "fake" / "known.json").write_text(
            json.dumps([{"id": "k", "reason": "r", **entry}]), encoding="utf-8")
        monkeypatch.setattr(known, "TARGETS", tmp_path / "targets")
    return write


@pytest.fixture
def explore(cli, tmp_path):
    """종료 코드, 보고서(없으면 None), 저장한 사례 파일들을 돌려준다."""
    def run(impl, runs, seed=1, pairs=0):
        out = tmp_path / "out"
        code = cli("explore", "--target", "fake", "--impl", impl, "--runs", runs, "--seed", seed,
                   "--pairs", pairs, "--out", out)
        reports = list(out.glob("*/report.json"))
        report = json.loads(reports[0].read_text(encoding="utf-8")) if reports else None
        return code, report, sorted(p for p in out.glob("*/*.json") if p not in reports)
    return run


@pytest.mark.parametrize("impl, code", [("atomic", 0), ("racy", 1)])
def test_explore_finds_only_the_real_bug(target, cli, explore, impl, code):
    got, report, cases = explore(impl, 6)
    assert got == code
    assert (report["runs"], report["executions"]) == (6, 6 * ORDERS)  # 시드 수와 실행 수
    assert report["overlaps"]["bump + bump"] > 0
    if code:
        # 같은 원인은 한 번만 보고하고, 저장한 최소 사례를 다시 돌려도 새 위반이다
        [case] = cases
        assert [op["op"] for op in Case.load(case).ops] == ["bump", "bump"]
        assert cli("replay", case) == 1
    else:
        assert cases == []


@pytest.mark.parametrize("fault, code", [(False, 0), (True, 1)])
def test_known_risk_passes_explore_but_not_replay(target, cli, explore, write_known, fault, code):
    write_known(invariant="OTHER", impl="always", ops=["other"], fault=fault)
    got, report, [case] = explore("always", 1)
    assert got == code
    assert any("other + other" in x for x in report["not_checked"])  # 겹쳐 본 적이 없다
    assert cli("replay", case) == 1  # replay 는 알려진 위험과 견주지 않는다


def test_unreproduced_violation_is_kept_as_new(target, cli, explore, write_known):
    # 작업 이름이 알려진 위험과 같아도 줄이지 못한 사례는 새 위반이다
    write_known(invariant="FLAKY", impl="flaky", ops=["noise"])
    code, report, [case] = explore("flaky", 1)
    assert code == 1
    assert [v["status"] for v in report["violations"]] == ["new"]
    assert Case.load(case).ops == [{"op": "noise"}, {"op": "noise"}]
    target.checks = 0  # 다시 위반이 나오게 한다
    assert cli("replay", case) == 1


def test_fault_splits_the_same_ops_into_two_violations(target, explore):
    seed = next(s for s in range(100000, 101000, 2) if make_case(target, "mixed", s).faults in ([[0, 1]], [[0, 2]]))
    code, report, cases = explore("mixed", 2, seed)  # 짝수는 끊겨야, 홀수는 그냥 위반이다
    assert code == 1
    assert len(report["violations"]) == 2
    assert sorted(bool(Case.load(c).faults) for c in cases) == [False, True]


# 같은 시드의 다음 순서, 줄이는 도중, 다음 시드
@pytest.mark.parametrize("fail_at", [2, ORDERS + 1, ORDERS + 2])
def test_found_case_survives_a_later_failure(target, explore, fail_at):
    target.fail_at_check = fail_at
    code, report, cases = explore("flaky", 2)
    assert (code, report) == (2, None)
    assert Case.load(cases[0]).ops == [{"op": "noise"}, {"op": "noise"}]


def harness(*args, python=(), **env):
    return subprocess.run([sys.executable, *python, "-m", "harness", *map(str, args)], cwd=REPO,
                          env={**os.environ, "PYTHONUTF8": "1", **env}, capture_output=True, encoding="utf-8",
                          timeout=60)


@pytest.mark.parametrize("impl, python, env", [
    ("fanout", (), {"POSTGRES_PASSWORD": "wrong"}),  # DB 에 못 붙는다
    ("no_such_impl", (), {}),
    ("fanout", ("-S",), {}),  # site-packages 가 없어 의존성을 import 하지 못한다
])
def test_failure_to_run_is_2_not_pass(tmp_path, impl, python, env):
    r = harness("explore", "--target", "newsfeed", "--impl", impl, "--runs", 1, "--pairs", 0, "--out", tmp_path / "out",
                python=python, **env)
    assert r.returncode == 2, r.stderr
    assert list(tmp_path.glob("out/*/report.json")) == []  # 통과로 읽힐 보고서도 남지 않는다


def test_pairs_find_the_bug_that_needs_overlap(target, cli, explore):
    # 무작위 탐색은 noise 만 고르고 차례로 돌리면 멀쩡하다. 겹친 쌍만 갱신을 잃는다
    code, report, [case] = explore("paired", 1, pairs=1)
    assert code == 1
    [v] = report["violations"]
    assert (v["invariant"], v["ops"], v["minimize_error"]) == ("LOST", ["bump", "bump"], None)
    assert report["pairs"] == 1
    assert cli("replay", case) == 1


def test_zero_pairs_turns_the_sweep_off(target, explore):
    code, report, cases = explore("paired", 2, pairs=0)
    assert (code, cases, report["pairs"]) == (0, [], 0)
    assert set(report["ops"]) == {"noise"}
    assert report["executions"] == target.resets == 2 * ORDERS


def test_pair_violation_in_series_is_reported(target, cli, explore):
    # 둘째가 첫째의 커밋을 봐야 어긋나므로 겹친 실행은 멀쩡하다. 문장을 세려고 차례로 돌린 실행만 깨진다
    code, report, [case] = explore("ordered", 1, pairs=1)
    assert code == 1
    assert [(v["invariant"], v["ops"]) for v in report["violations"]] == [("HALF", ["bump", "after"])]
    assert cli("replay", case) == 1


def test_executions_count_every_run(target, explore):
    code, report, _ = explore("atomic", 3, pairs=2)  # 위반이 없어 줄이느라 더 돌린 것이 없다
    assert code == 0
    # 세계마다 쌍 셋을 차례로 한 번, 겹쳐 한 번
    assert report["executions"] == target.resets == 3 * ORDERS + 2 * 3 * 2
    assert sum(c["run"] for c in report["ops"].values()) > 0
    assert report["overlaps"]["bump + bump"] > 0


@pytest.mark.parametrize("args", [("--pairs", -1), ("--runs", 0)])
def test_nothing_to_run_is_a_usage_error(target, cli, args):
    with pytest.raises(SystemExit) as e:
        cli("explore", "--target", "fake", "--impl", "atomic", *args)
    assert e.value.code == 2


POST = {"op": "create_post", "me": 1, "club_id": 1, "visibility": "PRIVATE", "content": "new"}


@pytest.mark.parametrize("ops, code, said", [
    ([POST, POST], 0, "I3"),  # 결정 대기는 보고만 한다
    ([{"op": "like", "me": 1}], 2, ""),  # 인자가 빠져 난 TypeError 는 대상의 결함이 아니다
])
def test_replay_exit_code(tmp_path, ops, code, said):
    path = tmp_path / "case.json"
    Case("newsfeed", "fanout", 1, ops, [0], world=load_target("newsfeed").make_world(1)).save(path)
    r = harness("replay", path)
    assert r.returncode == code, r.stderr
    assert said in r.stdout


def test_case_without_world_is_not_replayed(tmp_path):
    # 시드로 세계를 다시 만들면 세계를 만드는 코드가 바뀌었을 때 조용히 「위반 없음」이 된다
    saved = json.loads((REPO / "targets" / "newsfeed" / "cases" / "create_post-approve-I1.json").read_text("utf-8"))
    del saved["world"]
    path = tmp_path / "old.json"
    path.write_text(json.dumps(saved), encoding="utf-8")
    r = harness("replay", path)
    assert r.returncode == 2, r.stdout
    assert "world" in r.stderr
