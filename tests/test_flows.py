"""흐름 지도(구현 계획 2-3)."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from harness import flows
from harness.target import load_target

REPO = Path(__file__).parents[1]
FLOWS = json.loads((REPO / "targets" / "newsfeed" / "flows.json").read_text(encoding="utf-8"))


@pytest.fixture
def run(cli, monkeypatch, tmp_path, capsys):
    """고친 지도로 flows 를 돌린다. (종료 코드, 출력)"""
    # triggers 가 대상의 앱을 import 하며 채우는 값이 다른 시험에 남지 않게 한다
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://127.0.0.1/none")
    monkeypatch.setenv("FEED_IMPL", "fanout")

    def go(mapped):
        (tmp_path / "newsfeed").mkdir(exist_ok=True)
        (tmp_path / "newsfeed" / "flows.json").write_text(json.dumps(mapped), encoding="utf-8")
        monkeypatch.setattr(flows, "TARGETS", tmp_path)
        code = cli("flows", "--target", "newsfeed")
        return code, capsys.readouterr().out
    return go


def test_current_map_matches_and_prints_the_statements(cli, capsys):
    assert cli("flows", "--target", "newsfeed") == 0
    out = capsys.readouterr().out
    for f in FLOWS:
        assert f["trigger"] in out
    [like] = [line for line in out.splitlines() if line.strip().startswith("fanout like:")]
    steps = like.split(": ", 1)[1].split(" -> ")
    assert [s.split()[0] for s in steps] == ["SELECT", "INSERT", "UPDATE", "COMMIT"]
    assert [t in s for t, s in zip(("posts", "likes", "post_counters"), steps)] == [True] * 3


@pytest.mark.parametrize("trigger", ["POST /posts", "GET /feed", "periodic:tick_feed_rank_live"])
def test_flow_missing_from_the_map_is_1(run, trigger):
    code, out = run([f for f in FLOWS if f["trigger"] != trigger])
    assert code == 1
    assert [line for line in out.splitlines() if "흐름:" in line] == [f"지도에 없는 흐름: {trigger}"]


@pytest.mark.parametrize("trigger", ["POST /gone", "periodic:gone"])
def test_flow_gone_from_the_target_is_1(run, trigger):
    code, out = run([*FLOWS, {"trigger": trigger, "op": None, "reason": "시험"}])
    assert code == 1
    assert f"없어진 흐름: {trigger}" in out


@pytest.mark.parametrize("flow", [
    {"trigger": "GET /feed", "op": None},  # 탐색하지 않는 까닭이 없다
    {"trigger": "POST /posts", "op": "no_such_op"},
])
def test_broken_map_is_2(run, flow):
    assert run([*(f for f in FLOWS if f["trigger"] != flow["trigger"]), flow])[0] == 2


@pytest.fixture
def copy(tmp_path):
    """대상의 app · db 사본."""
    root = tmp_path / "copy"
    for rel in ("app", "db"):
        shutil.copytree(load_target("newsfeed").NEWSFEED_PATH / rel, root / rel,
                        ignore=shutil.ignore_patterns("__pycache__"))
    return root


def flows_of(copy):
    return subprocess.run([sys.executable, "-m", "harness", "flows", "--target", "newsfeed"], cwd=REPO,
                          env={**os.environ, "PYTHONUTF8": "1", "NEWSFEED_PATH": str(copy)}, capture_output=True,
                          encoding="utf-8", timeout=60)


def edit(path, old, new):
    source = path.read_text(encoding="utf-8")
    assert source.count(old) == 1
    path.write_text(source.replace(old, new), encoding="utf-8")


def test_flow_gone_with_its_function_is_1(copy):
    # 라우트와 쓰기 함수가 같이 사라지면 문장을 찍을 수 없다. 그래도 실행 실패가 아니라 없어진 흐름이다
    edit(copy / "app" / "main.py", '@app.post("/users/{user_id}/follow", status_code=204)\n', "")
    edit(copy / "app" / "writes.py", "async def follow(", "async def follow_user(")
    r = flows_of(copy)
    assert r.returncode == 1, r.stderr
    assert "없어진 흐름: POST /users/{user_id}/follow" in r.stdout
    assert " -> " not in r.stdout  # 문장을 찍기 전에 끝난다


def test_new_route_and_job_in_the_target_are_1(copy):
    main = copy / "app" / "main.py"
    edit(main, "    tasks = []\n", "    tasks = []\n    if settings.feed_impl == 'no':\n"
                                   "        tasks.append(asyncio.create_task(new_job()))\n")
    main.write_text(main.read_text(encoding="utf-8") + "\n\nasync def new_job():\n    pass\n\n\n@app.put('/new')\nasync def new():\n    pass\n",
                    encoding="utf-8")
    r = flows_of(copy)
    assert r.returncode == 1, r.stderr
    assert {line.split(": ", 1)[1] for line in r.stdout.splitlines() if line.startswith("지도에 없는")} == {
        "PUT /new", "periodic:new_job"}
