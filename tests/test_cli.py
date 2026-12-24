"""종료 코드와 보고서(구현 계획 1-2 harness/__main__.py, 1-6)."""
import asyncio
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text

from harness import known
from harness.__main__ import main
from harness.db import make_engine
from harness.explore import ORDERS, Case, make_case
from test_changes import commit_all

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
def since_repo(tmp_path, target):
    """대상 폴더가 git 저장소의 하위 폴더다(뉴스피드가 tset 저장소 안에 있는 것과 같다)."""
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    src = root / "sub" / "ops.py"
    src.write_text("def bump():\n    return 1\n\n\ndef noise():\n    return 2\n", encoding="utf-8")
    commit_all(root)
    (root / ".git" / "info" / "exclude").write_text("__pycache__/\n", encoding="utf-8")
    spec = importlib.util.spec_from_file_location(f"tch_since_{id(tmp_path)}", src)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    target.repo = root / "sub"
    target.functions = {"bump": mod.bump, "noise": mod.noise}
    return src


@pytest.fixture
def write_known(monkeypatch, tmp_path):
    def write(**entry):
        (tmp_path / "targets" / "fake").mkdir(parents=True)
        (tmp_path / "targets" / "fake" / "known.json").write_text(
            json.dumps([{"id": "k", "reason": "r", **entry}]), encoding="utf-8")
        monkeypatch.setattr(known, "TARGETS", tmp_path / "targets")
    return write


@pytest.fixture
def cli(monkeypatch):
    def run(*args):
        monkeypatch.setattr(sys, "argv", ["harness", *map(str, args)])
        return main()
    return run


@pytest.fixture
def explore(cli, tmp_path):
    """종료 코드, 보고서(없으면 None), 저장한 사례 파일들을 돌려준다."""
    def run(impl, runs, seed=1):
        out = tmp_path / "out"
        code = cli("explore", "--target", "fake", "--impl", impl, "--runs", runs, "--seed", seed, "--out", out)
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


def harness(*args, python=(), timeout=60, **env):
    return subprocess.run([sys.executable, *python, "-m", "harness", *map(str, args)], cwd=REPO,
                          env={**os.environ, "PYTHONUTF8": "1", **env}, capture_output=True, encoding="utf-8",
                          timeout=timeout)


@pytest.mark.parametrize("impl, python, env", [
    ("fanout", (), {"POSTGRES_PASSWORD": "wrong"}),  # DB 에 못 붙는다
    ("no_such_impl", (), {}),
    ("fanout", ("-S",), {}),  # site-packages 가 없어 의존성을 import 하지 못한다
])
def test_failure_to_run_is_2_not_pass(tmp_path, impl, python, env):
    r = harness("explore", "--target", "newsfeed", "--impl", impl, "--runs", 1, "--out", tmp_path / "out",
                python=python, **env)
    assert r.returncode == 2, r.stderr
    assert list(tmp_path.glob("out/*/report.json")) == []  # 통과로 읽힐 보고서도 남지 않는다


POST = {"op": "create_post", "me": 1, "club_id": 1, "visibility": "PRIVATE", "content": "new"}


@pytest.mark.parametrize("ops, code, said", [
    ([POST, POST], 0, "I3"),  # 결정 대기는 보고만 한다
    ([{"op": "like", "me": 1}], 2, ""),  # 인자가 빠져 난 TypeError 는 대상의 결함이 아니다
])
def test_replay_exit_code(tmp_path, ops, code, said):
    path = tmp_path / "case.json"
    Case("newsfeed", "fanout", 1, ops, [0]).save(path)
    r = harness("replay", path)
    assert r.returncode == code, r.stderr
    assert said in r.stdout


def _footprint_files():
    return set(REPO.glob("reports/*/footprint.json"))


def test_footprint_command_lists_tables_per_op():
    before = _footprint_files()
    r = harness("footprint", "--target", "newsfeed", "--impl", "fanout", timeout=600)
    assert r.returncode == 0, r.stderr
    [row] = [x for x in r.stdout.splitlines() if x.startswith("| create_post |")]
    assert "feed_items" in row
    assert _footprint_files() - before  # reports/<시각>/footprint.json 이 새로 생긴다


def _partners_of(stdout, op):
    """「### <op> 의 짝」 절의 줄들."""
    lines = stdout.splitlines()
    start = lines.index(f"### {op} 의 짝") + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("#")), len(lines))
    return lines[start:end]


def test_changed_report_names_the_partners():
    r = harness("changed", "--target", "newsfeed", "--impl", "fanout", "--ops", "approve", "--runs", 2, timeout=900)
    assert r.returncode in (0, 1), r.stderr
    assert any(x.startswith("- create_post:") for x in _partners_of(r.stdout, "approve"))


def test_changed_strips_spaces_around_op_names():
    r = harness("changed", "--target", "newsfeed", "--impl", "fanout", "--ops", " approve ", "--runs", 1, timeout=900)
    assert r.returncode in (0, 1), r.stderr
    assert _partners_of(r.stdout, "approve")


def test_changed_with_empty_ops_is_2_not_pass():
    r = harness("changed", "--target", "newsfeed", "--impl", "fanout", "--ops", "", "--runs", 1)
    assert r.returncode == 2, r.stderr


@pytest.mark.parametrize("given", [(), ("--ops", "approve", "--since", "HEAD")])
def test_changed_needs_exactly_one_of_ops_and_since(given):
    r = harness("changed", "--target", "newsfeed", "--impl", "fanout", *given, "--runs", 1)
    assert r.returncode == 2, r.stderr


@pytest.fixture
def changed(cli, tmp_path):
    """종료 코드, 보고서, 마크다운 보고서."""
    def run(ops, runs, impl="racy"):
        out = tmp_path / "out"
        code = cli("changed", "--target", "fake", "--impl", impl, "--ops", ops, "--runs", runs, "--seed", 1, "--out", out)
        [report] = out.glob("*/report.json")
        return code, json.loads(report.read_text(encoding="utf-8")), (report.parent / "report.md").read_text(encoding="utf-8")
    return run


def test_changed_fails_on_a_new_violation_with_the_changed_op(target, changed):
    code, report, _ = changed("bump", 6)
    assert code == 1
    assert any(v["has_changed"] for v in report["violations"] if v["invariant"] == "LOST")


def test_changed_passes_when_new_violations_lack_the_changed_op(target, changed):
    code, report, md = changed("noise", 6)
    new = [v for v in report["violations"] if v["status"] == "new"]
    assert code == 0
    assert new and not any(v["has_changed"] for v in new)  # 보고서에는 남는다
    assert f"## 바뀐 작업이 빠진 새 위반 {len(new)}건" in md.splitlines()


def _section(md, title):
    lines = md.splitlines()
    start = lines.index(title) + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("#")), len(lines))
    return lines[start:end]


@pytest.mark.parametrize("watched, said", [
    ({"LOST": ("tch_test",)}, "- bump: 없음"),
    ({"LOST": ("other",)}, "- bump: tch_test"),  # bump 가 쓰는 표를 어느 불변식도 보지 않는다
    (None, "확인하지 못했다"),  # 대상에 watched 가 없다
])
def test_changed_reports_tables_without_rules(target, changed, monkeypatch, watched, said):
    if watched is None:
        monkeypatch.delattr(type(target), "watched")
    else:
        target.watched = watched
    _, _, md = changed("bump", 1, impl="atomic")
    assert any(said in x for x in _section(md, "## 규칙 없음"))


@pytest.mark.parametrize("op", [
    "locked",  # tch_test 를 쓰지만 EXPLAIN 이 안 되는 문장이 있어 다 보지 못했다
    "fail",  # 한 번도 성공하지 못해 발자국이 없다
])
def test_changed_does_not_say_no_tables_for_an_op_it_could_not_see(target, changed, op):
    _, _, md = changed(op, 1, impl="atomic")
    [line] = [x for x in _section(md, "## 규칙 없음") if x.startswith(f"- {op}:")]
    assert "확인하지 못했다" in line


def test_changed_since_runs_from_the_cli(target, since_repo, cli, tmp_path):
    since_repo.write_text(since_repo.read_text(encoding="utf-8").replace("return 1", "return 3"), encoding="utf-8")
    out = tmp_path / "out"
    code = cli("changed", "--target", "fake", "--impl", "racy", "--since", "HEAD", "--runs", 6, "--seed", 1, "--out", out)
    [report] = out.glob("*/report.json")
    assert (code, json.loads(report.read_text(encoding="utf-8"))["ops_changed"]) == (1, ["bump"])


def test_changed_since_a_range_is_2(target, since_repo, cli, tmp_path):
    code = cli("changed", "--target", "fake", "--impl", "racy", "--since", "HEAD..HEAD", "--out", tmp_path / "out")
    assert code == 2


@pytest.fixture
def pin(cli, explore, monkeypatch, tmp_path):
    """racy 의 최소 사례 하나와, 임시 targets 폴더에 고정하는 함수."""
    import harness.__main__ as cli_module
    monkeypatch.setattr(cli_module, "TARGETS", tmp_path / "targets")
    (tmp_path / "targets" / "fake" / "cases").mkdir(parents=True)
    _, _, [case] = explore("racy", 6)
    return case, tmp_path / "targets" / "fake" / "cases"


def test_pin_copies_a_breaking_case_under_its_ops_and_invariant(target, cli, pin):
    case, cases = pin
    assert cli("pin", case) == 0
    assert (cases / "bump-LOST.json").read_text(encoding="utf-8") == case.read_text(encoding="utf-8")


def test_pin_does_not_overwrite_the_same_name(target, cli, pin):
    case, cases = pin
    (cases / "bump-LOST.json").write_text("{}", encoding="utf-8")
    assert cli("pin", case) == 2
    assert (cases / "bump-LOST.json").read_text(encoding="utf-8") == "{}"


def half(*names):
    """끊겨 a 만 커밋되는 half 와 다른 작업들. HALF 가 깨진다."""
    ops = [{"op": n} for n in names]
    return Case("fake", "atomic", 1, ops, [], [[names.index("half"), 3]])


def test_pin_names_ops_once_in_name_order(target, cli, pin, tmp_path):
    _, cases = pin
    path = tmp_path / "half.json"
    half("noise", "half", "noise").save(path)
    assert cli("pin", path) == 0
    assert [p.name for p in cases.iterdir()] == ["half-noise-HALF.json"]


def test_pin_of_the_same_bug_in_another_order_is_2(target, cli, pin, tmp_path):
    _, cases = pin
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    half("noise", "half").save(first)
    half("half", "noise").save(second)
    assert cli("pin", first) == 0
    assert cli("pin", second) == 2
    assert (cases / "half-noise-HALF.json").read_text(encoding="utf-8") == first.read_text(encoding="utf-8")


def test_pin_makes_the_cases_folder(target, cli, pin):
    case, cases = pin
    cases.rmdir()
    assert cli("pin", case) == 0
    assert [p.name for p in cases.iterdir()] == ["bump-LOST.json"]


def test_pin_without_violation_is_2_and_copies_nothing(target, cli, pin, tmp_path):
    _, cases = pin
    path = tmp_path / "clean.json"
    Case("fake", "atomic", 1, [{"op": "bump", "row": 1}, {"op": "bump", "row": 1}]).save(path)
    assert cli("replay", path) == 0  # 실행은 되고 위반만 없다
    assert cli("pin", path) == 2
    assert list(cases.iterdir()) == []


@pytest.mark.parametrize("files, code", [
    ({"other.py": "x = 1\n"}, 4),  # 바뀐 코드가 있는데 닿는 작업이 없다
    ({"notes.md": "x\n", "a.TXT": "x\n", "b.rst": "x\n"}, 0),  # 문서만 바뀌었다
    ({"ops.py": "def bump():\n    return 1\n\n\ndef noise():\n    return 2\n\n\ndef lonely():\n    return 3\n"}, 4),
    ({}, 0),
])
def test_changed_since_is_4_when_changed_code_was_not_seen(target, since_repo, cli, tmp_path, files, code):
    for name, body in files.items():
        (since_repo.parent / name).write_text(body, encoding="utf-8")
    assert cli("changed", "--target", "fake", "--impl", "atomic", "--since", "HEAD", "--out", tmp_path / "out") == code


def test_changed_since_picks_the_op_that_ran_through_a_changed_file(target, since_repo, cli, tmp_path, monkeypatch):
    helper = since_repo.parent / "helper.py"
    helper.write_text("def far():\n    return 1\n", encoding="utf-8")
    commit_all(since_repo.parent.parent)
    spec = importlib.util.spec_from_file_location(f"tch_helper_{id(tmp_path)}", helper)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    bind = type(target).bind

    def through_helper(op, impl):
        run = bind(target, op, impl)

        async def wrapped(conn):
            if op["op"] == "bump":
                mod.far()
            await run(conn)
        return wrapped
    monkeypatch.setattr(target, "bind", through_helper)
    helper.write_text("def far():\n    return 2\n", encoding="utf-8")
    out = tmp_path / "out"
    code = cli("changed", "--target", "fake", "--impl", "atomic", "--since", "HEAD", "--runs", 1, "--out", out)
    [report] = out.glob("*/report.json")
    assert (code, json.loads(report.read_text(encoding="utf-8"))["ops_changed"]) == (0, ["bump"])
