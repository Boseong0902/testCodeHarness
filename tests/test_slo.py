"""비기능 판정(구현 계획 2-2)."""
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness.slo import judge

REPO = Path(__file__).parents[1]
SLO = {"vus": 100, "p95_ms": 300, "error_rate": 0.001, "recovery_s": 10, "confirmed": False}


def runs(p95=(1,), errors=(0,), recovery=(1,)):
    n = max(len(p95), len(errors), len(recovery))
    return [{"p95_ms": p95[i % len(p95)], "error_rate": errors[i % len(errors)],
             "recovery_s": recovery[i % len(recovery)], "dropped": 0, "dropped_after_cut": 0} for i in range(n)]


@pytest.mark.parametrize("measured, i2, failed", [
    (runs(p95=[300], errors=[0.001], recovery=[10]), 0, []),  # 기준과 같으면 안이다
    (runs(p95=[300.01]), 0, ["p95_ms"]),
    (runs(errors=[0.0011]), 0, ["error_rate"]),
    (runs(recovery=[10.01]), 0, ["recovery_s"]),
    (runs(p95=[900, 100, 200]), 0, []),  # 평균(400)이 아니라 중앙값(200)이다
    (runs(p95=[100, 400, 900]), 0, ["p95_ms"]),
    (runs(p95=[290, 320]), 0, ["p95_ms"]),  # 짝수면 가운데 둘의 평균 305
    (runs(recovery=[1, None, 2]), 0, []),  # 한 번 회복하지 않은 것은 가장 나쁜 값으로 센다
    (runs(recovery=[1, None, None]), 0, ["recovery_s"]),
    (runs(), 1, ["I2"]),
    ([*runs(), {**runs()[0], "dropped": 1}, *runs()], 0, ["dropped"]),  # 중앙값이 아니라 한 번이라도 있으면 밖이다
    ([{**runs()[0], "dropped_after_cut": 2}], 0, ["dropped"]),
    (runs(), None, []),  # 좋아요 수를 따로 두지 않는 구현체
    (runs(p95=[301], errors=[1], recovery=[None]), 3, ["p95_ms", "error_rate", "recovery_s", "I2"]),
])
def test_judge(measured, i2, failed):
    assert judge(SLO, measured, i2)["failed"] == failed


@pytest.mark.parametrize("key", ["dropped", "dropped_after_cut"])
def test_judge_needs_the_dropped_counts(key):
    # 세지 않은 것을 0건으로 읽으면 부하가 덜 걸린 측정이 조용히 기준 안이 된다
    [measured] = runs()
    del measured[key]
    with pytest.raises(KeyError):
        judge(SLO, [measured], 0)


def test_judge_reports_the_medians():
    got = judge(SLO, runs(p95=[30, 10, 20], errors=[0, 0.5, 0.1], recovery=[None, None, 1]), 0)["medians"]
    assert got == {"p95_ms": 20, "error_rate": 0.1, "recovery_s": None}


@pytest.fixture
def stubbed(monkeypatch, temp_db):
    """앱 · k6 · 시드만 가짜로 바꾼다. 요약 읽기 · I2 검사 · 판정 · 종료 코드는 진짜다."""
    from sqlalchemy import text

    from targets.newsfeed import load
    given = SimpleNamespace(requests=50, p95=10.0, like_count=0, recovery=0.5, dropped={})

    async def seed(engine, impl, out):
        (out / "users.json").write_text('[{"id": 1}]', encoding="utf-8")
        async with engine.begin() as conn:
            for sql in ("INSERT INTO users (username) VALUES ('u')",
                        "INSERT INTO clubs (name, president_id) VALUES ('c', 1)",
                        "INSERT INTO posts (club_id, sender_id, visibility, content) VALUES (1, 1, 'PUBLIC', 't')",
                        f"INSERT INTO post_counters (post_id, like_count) VALUES (1, {given.like_count})"):
                await conn.execute(text(sql))

    @asynccontextmanager
    async def app(engine, impl, out):
        yield SimpleNamespace(returncode=None), None, "http://127.0.0.1:1"

    @asynccontextmanager
    async def k6(base, vus, seconds, out, name):
        yield
        metrics = {"http_reqs{name:GET /feed}": {"values": {"count": given.requests}},
                   "http_req_duration{name:GET /feed}": {"values": {"p(95)": given.p95}},
                   "errors": {"values": {"rate": 0, "passes": 0}}}
        if name in given.dropped:  # k6 는 못 보낸 것이 없으면 이 지표를 아예 적지 않는다
            metrics["dropped_iterations"] = {"values": {"count": given.dropped[name]}}
        (out / f"{name}.json").write_text(json.dumps({"metrics": metrics}), encoding="utf-8")

    async def recovery(engine, client, me, after_s):
        return 1, given.recovery

    for name, fn in (("_seed", seed), ("_app", app), ("_k6", k6), ("_recovery", recovery)):
        getattr(load, name)
        monkeypatch.setattr(load, name, fn)
    return given


@pytest.mark.parametrize("change, code, failed", [
    ({}, 0, []),
    ({"p95": 1e9}, 1, ["p95_ms"]),
    ({"recovery": None}, 1, ["recovery_s"]),
    ({"like_count": 1}, 1, ["I2"]),  # 좋아요 행이 없는데 수가 1이다
    ({"dropped": {"steady-2": 13}}, 1, ["dropped"]),
    ({"dropped": {"cut-1": 13}}, 1, ["dropped"]),
    ({"requests": 0}, 2, None),  # 아무것도 재지 못했다
])
def test_exit_code_and_report(stubbed, cli, query, tmp_path, change, code, failed):
    vars(stubbed).update(change)
    assert cli("slo", "--target", "newsfeed", "--impl", "fanout", "--repeats", 2, "--duration", "1s",
               "--out", tmp_path) == code
    reports = list(tmp_path.glob("*-slo/slo.json"))
    if failed is None:
        assert reports == []  # 통과로 읽힐 보고서를 남기지 않는다
    else:
        report = json.loads(reports[0].read_text(encoding="utf-8"))
        assert (report["failed"], len(report["runs"])) == (failed, 2)
        # 못 보낸 수를 반복마다 적는다
        lost = {f"{kind}-{n}": r[key] for n, r in enumerate(report["runs"], 1)
                for kind, key in (("steady", "dropped"), ("cut", "dropped_after_cut"))}
        assert {k: v for k, v in lost.items() if v} == stubbed.dropped
        assert not stubbed.dropped or "13" in reports[0].with_name("slo.md").read_text(encoding="utf-8")
        assert report["cpus"] and report["db_version"]
        assert "확정하지 않았다" in reports[0].with_name("slo.md").read_text(encoding="utf-8")
    assert query("SELECT count(*) FROM users") == [0]  # 어떻게 끝나도 비운다


def test_unknown_impl_is_2(cli, temp_db, tmp_path):
    assert cli("slo", "--target", "newsfeed", "--impl", "no_such", "--out", tmp_path) == 2


def start(tmp_path, duration):
    # 새 세션의 프로세스 묶음이라, 남은 것이 있는지를 다른 실행과 섞이지 않고 볼 수 있다
    return subprocess.Popen(
        [sys.executable, "-m", "harness", "slo", "--target", "newsfeed", "--impl", "fanout", "--repeats", "1",
         "--duration", duration, "--out", str(tmp_path)], cwd=REPO, env={**os.environ, "PYTHONUTF8": "1"},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", start_new_session=True)


def left_behind(group):
    """묶음에 남은 프로세스의 명령. 막 끝난 것이 정리될 틈을 조금 준다."""
    for _ in range(20):
        left = subprocess.run(["pgrep", "-lf", "-g", str(group)], capture_output=True, encoding="utf-8").stdout
        if not left:
            return ""
        time.sleep(0.1)
    return left


def finish(proc, timeout):
    try:
        return proc.communicate(timeout=timeout)[0]
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # 시험이 실패해도 앱을 남기지 않는다
        except ProcessLookupError:
            pass


def test_real_run_measures_and_cleans_up(temp_db, query, tmp_path):
    proc = start(tmp_path, "2s")
    out = proc.communicate(timeout=90)[0]
    left = left_behind(proc.pid)
    finish(proc, 5)
    assert proc.returncode in (0, 1), out  # 기준에 드는지는 이 PC 의 사정이다
    assert left == ""
    [path] = tmp_path.glob("*-slo/slo.json")
    report = json.loads(path.read_text(encoding="utf-8"))
    [run] = report["runs"]
    assert run["feed_requests"] > 0 and run["p95_ms"] > 0 and run["killed"] > 0
    assert run["recovery_s"] is None or run["recovery_s"] >= 0
    assert report["i2"] == 0  # 같은 글을 같은 사람이 겹쳐 눌러도 수가 맞는다
    assert query("SELECT count(*) FROM users") == [0]


def test_stopping_midway_leaves_no_process(temp_db, query, tmp_path):
    proc = start(tmp_path, "60s")
    try:
        deadline = time.monotonic() + 60
        while not list(tmp_path.glob("*-slo/k6.log")):  # 앱이 뜨고 부하가 시작됐다
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.1)
        assert "uvicorn" in subprocess.run(["pgrep", "-lf", "-g", str(proc.pid)], capture_output=True,
                                           encoding="utf-8").stdout
        proc.terminate()
        proc.wait(timeout=30)
        left = left_behind(proc.pid)
    finally:
        finish(proc, 5)
    assert proc.returncode == 2
    assert left == ""
    assert query("SELECT count(*) FROM users") == [0]
