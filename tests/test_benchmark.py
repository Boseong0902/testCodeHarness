"""효과 측정의 변이 · 집계 · 통계(구현 계획 2-5). 전체 측정은 하지 않는다."""
import ast
import asyncio
import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from benchmark import gather, report, run
from benchmark.variants import BASELINES, LOCKS, MUTANTS, Variant, make_copy, patch
from harness.target import load_target

# 구현 계획 2-5 의 표. 결과를 본 뒤 빼거나 바꾸지 않는다
AGREED = {
    **{f"R{n}": "fanout" for n in range(1, 6)},
    **{f"C{n}": "fanout" for n in range(1, 5)}, "C5": "live_rank", "C6": "live_rank",
    **{f"A{n}": "fanout" for n in range(1, 8)}, "A8": "live_rank", "A9": "live_rank",
    **{f"S{n}": "fanout" for n in range(1, 5)}, "S5": "live_rank",
    "P1": "fanout", "P2": "fanout",
    "N1": "fanout", "N2": "fanout", "N3": "fanout", "N4": "live_rank", "N5": "live_rank",
}


@pytest.fixture(scope="module")
def target() -> Path:
    return load_target("newsfeed").NEWSFEED_PATH


@pytest.fixture(scope="module")
def source(target) -> str:
    return (target / "app" / "writes.py").read_text(encoding="utf-8")


def locks(code: str) -> set[str]:
    """맨 바깥의 `이름 = _locked(이름, …)` 가 감싼 함수들."""
    return {n.targets[0].id for n in ast.parse(code).body if isinstance(n, ast.Assign)
            and isinstance(n.value, ast.Call) and getattr(n.value.func, "id", "") == "_locked"
            and n.targets[0].id == n.value.args[0].id}


def test_the_list_is_the_agreed_one():
    assert Counter({v.id: 1 for v in MUTANTS}) == Counter(v.id for v in MUTANTS)
    assert {v.id: v.impl for v in MUTANTS} == AGREED
    assert {v.impl for v in BASELINES} == {"fanout", "live_rank"}


def test_baseline_only_adds_the_agreed_locks(source):
    fixed = {patch(source, v) for v in BASELINES}
    assert len(fixed) == 1
    [code] = fixed
    assert code.startswith(source)  # 원래 문장은 그대로다
    assert locks(code) == set(LOCKS) == {"create_post", "update_post", "delete_post", "approve", "leave", "follow",
                                         "unfollow", "reconcile_like_counts"}


@pytest.mark.parametrize("variant", MUTANTS, ids=lambda v: v.id)
def test_mutant_applies_once_and_compiles(source, variant):
    for old, _ in variant.edits:
        assert source.count(old) == 1
    code = patch(source, variant)
    compile(code, variant.id, "exec")
    base = patch(source, BASELINES[0])
    assert ast.dump(ast.parse(code)) != ast.dump(ast.parse(base))  # 주석이나 빈칸만 바뀐 것이 아니다
    # R 은 잠금 하나만, 나머지는 본문만 다르다
    assert locks(base) - locks(code) == ({variant.unlocked} if variant.group == "R" else set())
    assert bool(variant.edits) == (variant.group != "R")


@pytest.mark.parametrize("text_in, edit", [
    ("a b", ("c", "d")),  # 없다
    ("a b a", ("a", "d")),  # 두 번이다
])
def test_wrong_number_of_places_fails(text_in, edit):
    with pytest.raises(ValueError):
        patch(text_in, Variant("X1", "fanout", "", (edit,)))


def test_unlocking_an_unknown_function_fails(source):
    with pytest.raises(ValueError):
        patch(source, Variant("X1", "fanout", "", unlocked="like"))


def digest(root: Path) -> dict:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for name in ("app", "db", "seed", "tests") for p in (root / name).rglob("*") if p.is_file()}


def test_copy_leaves_the_target_alone(target, source, tmp_path):
    before = digest(target)
    variant = next(v for v in MUTANTS if v.id == "S1")
    make_copy(target, tmp_path, variant)
    assert digest(target) == before
    assert (tmp_path / "app" / "writes.py").read_text(encoding="utf-8") == patch(source, variant)
    changed = {p for p, h in digest(tmp_path).items() if before[p] != h}
    assert changed == {str(Path("app") / "writes.py")}
    missing = {Path(p).name for p in before if p.endswith(".py")} - {Path(p).name for p in digest(tmp_path)}
    assert missing == {"test_bench.py", "test_db_settings.py"}


# 손으로 계산한 값. 윌슨: (p + z²/2n ± z√(p(1-p)/n + z²/4n²)) / (1 + z²/n), z = 1.959964
@pytest.mark.parametrize("k, n, low, high", [
    (8, 10, 0.49016, 0.94332),
    (5, 10, 0.23659, 0.76341),
    (0, 10, 0.0, 0.27753),  # z²/(n + z²) = 3.84146 / 13.84146
    (27, 27, 0.87544, 1.0),  # n/(n + z²) = 27 / 30.84146
])
def test_wilson(k, n, low, high):
    assert report.wilson(k, n) == pytest.approx((low, high), abs=1e-5)


@pytest.mark.parametrize("b, c, p", [
    (0, 5, 2 / 32),
    (1, 9, 2 * (1 + 10) / 1024),
    (8, 2, 2 * (1 + 10 + 45) / 1024),  # 방향은 상관없다
    (3, 3, 1),  # 2 * 42/64 은 1 을 넘는다
    (0, 0, 1),
])
def test_mcnemar(b, c, p):
    assert report.mcnemar_exact(b, c) == pytest.approx(p, abs=1e-12)


YES, NO = {"status": "done", "found": True}, {"status": "done", "found": False}
BROKE = {"status": "failed", "found": True}  # found 가 남아 있어도 실패는 세지 않는다


@pytest.mark.parametrize("records, found", [
    ([YES, YES, NO], True),
    ([YES, NO, NO], False),
    ([YES, YES, BROKE], True),  # 남은 하나가 무엇이든 과반이다
    ([YES, NO, BROKE], None),
    ([NO, BROKE, BROKE], None),
    ([NO, NO, None], False),
    ([BROKE], None),
    ([None], None),
    ([YES], True),
    ([NO], False),
])
def test_failure_is_not_counted_as_not_found(records, found):
    assert report.verdict(records) is found


SEEDS = [1, 2, 3]


def data(found: dict[str, set[str]], **replaced) -> dict:
    """방법마다 찾은 변이. 나머지는 못 찾은 것이다."""
    def record(method, vid):
        hit = vid in found[method]
        r = {"status": "done", "found": hit, "seconds": 2.0, "failures": 0, "tests": 336, "executions": 100}
        if method == "H" and hit:
            r |= {"first_execution": 7, "violations": [{"invariant": "I2"}],
                  "replay": {"runs": 10, "reproduced": 9, "failed": 0}}
        return r
    ids = [v.id for v in [*BASELINES, *MUTANTS]]
    results = {f"{i}/T": record("T", i) for i in ids}
    results |= {f"{i}/{m}/{s}": record(m, i) for i in ids for m in "GH" for s in SEEDS}
    meta = {"runs": 200, "pairs": 2, "seeds": SEEDS, "target_version": "v", "measuring_code": "m",
            "harness_commit": "c" * 40, "uncommitted": False, "db_version": "15", "python": "3.12", "cpu": "cpu",
            "cpus": 8, "jobs": 4}
    return {"meta": meta, "results": results | {k.replace("_", "/"): v for k, v in replaced.items()}}


def rows(markdown: str) -> dict[str, list[str]]:
    cells = [[c.strip() for c in line.strip("|").split("|")] for line in markdown.splitlines() if line.startswith("|")]
    return {c[0]: c[1:] for c in cells}


FOUND = {"T": {"S1", "S2", "R1"}, "G": {"S1"}, "H": {"S1", "S2", "S3", "S4", "S5", "C1", "C2", "N1"}}


def test_report_counts():
    md = report.markdown(data(FOUND))
    table = rows(md)
    # S 다섯 개 중 T 2, G 1, H 5. R 다섯 개 중 T 만 1
    assert [c.split(" (")[0] for c in table["S 차례로도 틀림"]] == ["2/5 = 40%", "1/5 = 20%", "5/5 = 100%", "5/5 = 100%"]
    assert [c.split(" =")[0] for c in table["R 원래 있던 결함"]] == ["1/5", "0/5", "0/5", "1/5"]
    # 미리 정한 27개: T 3, G 1, H 7, 둘을 합치면 8
    [listed] = [c for title, c in table.items() if title.startswith("미리 정한 목록 27개")]
    assert [c.split(" =")[0] for c in listed] == ["3/27", "1/27", "7/27", "8/27"]
    # H 만 5(S3 S4 S5 C1 C2), T 만 1(R1): 2 * (1 + 6) / 64
    assert "H 만 찾은 것 5개, T 만 찾은 것 1개" in md and "p = 0.2188" in md
    assert table["무해한 변경"] == ["0/5", "0/15", "3/15"]  # N1 을 세 시드에서 잘못 잡았다
    assert table["기준판"] == ["0/2", "0/6", "0/6"]
    assert table["C1"][2:] == ["못 찾음", "못 찾음 0/3", "찾음 3/3", "I2"]


def test_report_keeps_failures_apart():
    failed = {"status": "failed", "seconds": 1.0, "failures": 2}
    md = report.markdown(data(FOUND, S1_T=failed, S5_H_1=failed, S5_H_2=failed))
    table = rows(md)
    s = table["S 차례로도 틀림"]
    assert s[0].startswith("1/4 =") and "실패 · 빈칸 1" in s[0]  # 분모에서 빠지고 따로 적힌다
    assert s[2].startswith("4/4 =") and "실패 · 빈칸 1" in s[2]
    assert table["S1"][2] == "정하지 못함, 실패 1"
    # 지금 실패로 남은 건수와, 다시 잰 것까지 실패한 횟수
    assert [re.findall(r"\d+", c) for c in table["실행 실패"]] == [["1", "2"], ["0", "0"], ["2", "4"]]
    assert "H 만 찾은 것 4개, T 만 찾은 것 1개" in md  # S5 는 H 를 못 정했다. S1 도 T 를 못 정했다


def test_report_says_what_is_fixed_by_design():
    md = report.markdown(data(FOUND))
    # R 을 뺀 21개: T 2, G 1, H 7, 합쳐 7
    counts = [[c.split(" =")[0] for c in cells] for cells in rows(md).values()]
    assert ["2/21", "1/21", "7/21", "7/21"] in counts
    assert any("G" in line and "스케줄러와 끊기" in line for line in md.splitlines())
    caution = md.split("## 읽을 때 조심할 것")[1]
    assert "A8" in caution and "S5" in caution  # P 말고도 불변식 밖이다
    assert any("R" in line and "T" in line and "0" in line for line in caution.splitlines())
    assert any("기준판" in line and "0" in line for line in caution.splitlines())


@pytest.fixture
def lab(monkeypatch, tmp_path):
    """measure 를 가짜 측정으로 돌린다. 무엇을 잴지와 이어 재기 · 종료 코드는 진짜다."""
    given = SimpleNamespace(called=[], failing=set(), found=set(), no_copy=set(), no_db=set(),
                            results=tmp_path / "results" / "r.json")

    async def meta(target, runs, pairs, jobs):
        return {**data(FOUND)["meta"], "seeds": list(run.SEEDS), "runs": runs, "pairs": pairs, "jobs": jobs}

    async def step(*args):
        key = args[-1].stem.replace("-", "/")  # 로그 이름이 잰 것의 이름이다
        given.called.append(key)
        await asyncio.sleep(0)
        if key in given.failing:
            return {"status": "failed", "exit": 2, "seconds": 1.0}
        return {"status": "done", "found": key in given.found, "exit": 0, "seconds": 1.0, "tests": 336,
                "executions": 9, "violations": []}

    def copy(target, dest, variant):
        if variant.id in given.no_copy:
            raise ValueError("사본을 만들지 못했다")

    async def create(db, init):
        await asyncio.sleep(0)
        if db in {f"b{[*BASELINES, *MUTANTS].index(v):02d}_harness" for v in MUTANTS if v.id in given.no_db}:
            raise OSError("DB 를 만들지 못했다")

    async def admin(*statements):
        pass

    for name, fn in (("_meta", meta), ("_tests", step), ("_explore", step), ("make_copy", copy),
                     ("_create_db", create), ("_admin", admin)):
        getattr(run, name)
        monkeypatch.setattr(run, name, fn)

    async def go(jobs=4):
        given.called.clear()
        code = await run.measure(given.results, jobs, 200, 2, {"S1", "S2"})
        return code, sorted(given.called)
    given.run = go
    given.read = lambda: json.loads(given.results.read_text(encoding="utf-8"))
    return given


def steps(*ids):
    return sorted(k for i in ids for k in (f"{i}/T", *(f"{i}/{m}/{s}" for m in "GH" for s in run.SEEDS)))


async def test_only_the_failed_step_is_measured_again(lab):
    broken = f"S1/H/{run.SEEDS[1]}"
    lab.failing = {broken}
    assert await lab.run() == (2, steps("B1", "B2", "S1", "S2"))  # 하나가 실패해도 나머지는 다 잰다
    assert await lab.run() == (2, [broken])
    lab.failing = set()
    assert await lab.run() == (0, [broken])
    assert await lab.run() == (0, [])
    record = lab.read()["results"][broken]
    assert (record["status"], record["failures"]) == ("done", 2)


@pytest.mark.parametrize("bad", ["failing", "found"])
async def test_unclean_baseline_stops_before_the_mutants(lab, bad):
    setattr(lab, bad, {"B2/T"})
    assert await lab.run() == (2, steps("B1", "B2"))
    setattr(lab, bad, set())
    code, called = await lab.run()
    if bad == "failing":  # 실패한 것만 다시 재고 변이로 넘어간다
        assert (code, called) == (0, sorted(["B2/T", *steps("S1", "S2")]))
    else:  # 위반은 다시 재서 지우지 않는다
        assert (code, called) == (2, [])


@pytest.mark.parametrize("bad", ["no_copy", "no_db"])
async def test_variant_that_cannot_start_does_not_stop_the_others(lab, bad):
    setattr(lab, bad, {"S1"})
    assert await lab.run() == (2, steps("B1", "B2", "S2"))
    results = lab.read()["results"]
    s1 = {k: r["status"] for k, r in results.items() if k.startswith("S1/")}
    assert s1 and set(s1.values()) == {"failed"}  # 빈칸이 아니라 실패로 남는다
    assert {results[k]["status"] for k in steps("S2")} == {"done"}
    assert rows(report.markdown(lab.read()))["S1"][2].startswith("정하지 못함")
    setattr(lab, bad, set())
    assert await lab.run() == (0, steps("S1"))


async def test_other_number_of_jobs_is_not_mixed(lab):
    assert (await lab.run(jobs=4))[0] == 0
    before = lab.read()
    with pytest.raises(RuntimeError, match="jobs"):
        await lab.run(jobs=2)
    assert lab.called == [] and lab.read() == before


def call(monkeypatch, code, write=None):
    async def fake(cmd, cwd, env, log):
        if write:
            write(cmd)
        return code, 1.0, ""
    monkeypatch.setattr(run, "_call", fake)


@pytest.mark.parametrize("code, counts, status, found", [
    (0, (3, 0, 0), "done", False),
    (1, (3, 1, 0), "done", True),
    (1, (3, 0, 2), "failed", None),  # 준비하다 난 오류뿐이다
    (1, (3, 2, 1), "failed", None),  # DB 가 죽으면 실패와 준비 오류가 섞인다. T 가 찾은 것이 아니다
    (2, None, "failed", None),
    (5, None, "failed", None),  # 모은 시험이 없다
    (-1, None, "failed", None),
])
async def test_pytest_that_did_not_run_is_a_failure(monkeypatch, tmp_path, code, counts, status, found):
    def write(cmd):
        if counts:
            (tmp_path / "junit.xml").write_text('<testsuites><testsuite tests="{}" failures="{}" errors="{}"'
                                                ' skipped="0"/></testsuites>'.format(*counts), encoding="utf-8")
    call(monkeypatch, code, write)
    monkeypatch.setenv("POSTGRES_PASSWORD", "x")
    got = await run._tests(tmp_path, "db", tmp_path / "log")
    assert (got["status"], got.get("found")) == (status, found)


def violation(status, invariant="I1"):
    return {"invariant": invariant, "ops": ["a"], "fault": False, "status": status, "known_id": None, "count": 1,
            "first_seed": 1, "first_execution": 3, "case": "c.json", "minimize_error": "x"}


@pytest.mark.parametrize("code, violations, status, found", [
    (0, [], "done", False),
    (1, [violation("new")], "done", True),
    (0, [violation("known")], "done", True),  # 종료 코드와 상관없이 알려진 것도 찾은 것이다
    (0, [violation("undecided", "I3")], "done", False),
    (2, None, "failed", None),
    (1, None, "failed", None),  # 파이썬이 죽은 1 이다. 보고서가 없다
])
async def test_explore_that_did_not_run_is_a_failure(monkeypatch, tmp_path, code, violations, status, found):
    def write(cmd):
        if violations is not None:
            out = Path(cmd[cmd.index("--out") + 1]) / "now"
            out.mkdir(parents=True)
            (out / "report.json").write_text(json.dumps({
                "target_version": "v", "executions": 9, "violations": violations}), encoding="utf-8")
    call(monkeypatch, code, write)
    got = await run._explore(BASELINES[0], "harness", 1, {"runs": 1, "pairs": 0, "target_version": "original"}, tmp_path, "db", tmp_path / "log")
    assert (got["status"], got.get("found")) == (status, found)


async def test_measuring_the_original_instead_of_the_copy_stops(monkeypatch, tmp_path):
    def write(cmd):
        out = Path(cmd[cmd.index("--out") + 1]) / "now"
        out.mkdir(parents=True)
        (out / "report.json").write_text(json.dumps({
            "target_version": "original", "executions": 9, "violations": []}), encoding="utf-8")
    call(monkeypatch, 0, write)
    with pytest.raises(RuntimeError):
        await run._explore(BASELINES[0], "harness", 1, {"runs": 1, "pairs": 0, "target_version": "original"},
                           tmp_path, "db", tmp_path / "log")


async def test_gather_sends_everything_at_once(engine, fake):
    together = []

    def op(end):
        async def go(conn):
            together.append("start")
            await conn.execute(text("SELECT pg_sleep(0.1)"))
            together.append("end")
            if end:
                raise end
            await conn.commit()
        return go

    async def duplicate(conn):
        await conn.execute(text("INSERT INTO tch_test (id) VALUES (1)"))

    trace = await gather.gather_steps(engine, [op(None), op(PermissionError("no")), duplicate], min, [(0, 1)])
    assert together == ["start", "start", "end", "end"]
    assert [r.status for r in trace.results] == ["ok", "rejected", "error"]  # 끊기는 쓰지 않는다
    assert trace.results[2].detail.startswith("SQLSTATE 23505")
    assert sorted(trace.schedule) == [0, 0, 1, 2]
