"""저장한 사례 · 처음 세계 · 쌍 만들기(구현 계획 2-1, 2-6)."""
import json
import shutil
from itertools import product
from pathlib import Path
from random import Random

import pytest

from harness.explore import Case, run_case
from harness.target import load_target

CASES = sorted((Path(__file__).parents[1] / "targets" / "newsfeed" / "cases").glob("*.json"))
NAMES = {p.stem for p in CASES}


@pytest.fixture
def newsfeed():
    return load_target("newsfeed")


def test_every_agreed_case_is_there():
    assert {"update_post-follow-I1", "approve-unfollow-create_post-I1", "create_post-approve-I1", "leave-follow-I1",
            "like-reconcile-I2", "unlike-reconcile-I2", "update_post-leave-I1"} <= NAMES


@pytest.mark.parametrize("path", CASES, ids=lambda p: p.stem)
async def test_saved_case_breaks_the_invariant_in_its_name(engine, newsfeed, monkeypatch, path):
    case = Case.load(path)
    out = await run_case(newsfeed, engine, case)
    assert path.stem.rsplit("-", 1)[1] in {v.invariant for v in out.violations}

    # 세계를 만드는 코드가 바뀐 것처럼 한다. 저장한 세계만 쓰면 글자까지 같은 위반이 나온다
    real = newsfeed.make_world
    monkeypatch.setattr(newsfeed, "make_world", lambda seed: {
        **real(seed), "users": 6, "members": [], "follows": [], "posts": []})
    again = await run_case(newsfeed, engine, Case.load(path))
    assert (again.violations, again.schedule) == (out.violations, out.schedule)


def test_case_file_without_world_is_refused(tmp_path):
    saved = json.loads(CASES[0].read_text(encoding="utf-8"))
    del saved["world"]
    path = tmp_path / "old.json"
    path.write_text(json.dumps(saved), encoding="utf-8")
    with pytest.raises(ValueError):
        Case.load(path)


def test_world_survives_json(newsfeed):
    worlds = [newsfeed.make_world(s) for s in range(50)]
    assert json.loads(json.dumps(worlds)) == worlds
    assert worlds == [newsfeed.make_world(s) for s in range(50)]


@pytest.mark.parametrize("impl, kinds", [("fanout", 11), ("live_rank", 12)])
def test_pairs_cover_every_ordered_pair_once(newsfeed, impl, kinds):
    covered = set()
    for seed in range(1, 11):
        world = newsfeed.make_world(seed)
        pairs = newsfeed.gen_pairs(Random(seed), impl, world)
        assert pairs == newsfeed.gen_pairs(Random(seed), impl, world)
        names = [tuple(op["op"] for op in ops) for ops in pairs]
        here = {a for a, _ in names}
        # 성공할 인자가 없는 종류만 빠지고, 남은 종류의 순서 있는 쌍은 빠짐없이 한 번씩이다
        assert sorted(names) == sorted(product(here, repeat=2))
        covered |= here
    assert len(covered) == kinds


def test_harness_db_picks_the_database(cli, temp_db, query, tmp_path):
    assert cli("explore", "--target", "newsfeed", "--impl", "fanout", "--runs", 1, "--pairs", 0, "--seed", 1,
               "--out", tmp_path) in (0, 1)
    assert query("SELECT current_database()") == [temp_db]
    assert query("SELECT count(*) FROM users") == [5]


def test_other_database_is_not_touched(cli, monkeypatch, query, tmp_path):
    monkeypatch.setenv("HARNESS_DB", "postgres")
    assert cli("explore", "--target", "newsfeed", "--impl", "fanout", "--runs", 1, "--pairs", 0,
               "--out", tmp_path) == 2
    assert query("SELECT to_regclass('harness_schema')::text") == [None]
    assert list(tmp_path.glob("*/report.json")) == []


@pytest.fixture
def copied(newsfeed, monkeypatch, tmp_path):
    """대상의 app · db 사본. newsfeed 가 원본 대신 이것의 판본을 본다."""
    root = tmp_path / "copy"
    for rel in ("app", "db"):
        shutil.copytree(newsfeed.NEWSFEED_PATH / rel, root / rel, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(newsfeed, "NEWSFEED_PATH", root)
    return root


def test_changed_schema_stops_the_run(cli, temp_db, query, copied, capsys):
    case = CASES[0]
    assert cli("replay", case) == 1  # 처음에는 해시를 적고 돈다
    [noted] = query("SELECT hash FROM harness_schema")
    assert cli("replay", case) == 1
    (copied / "db" / "init" / "99_new.sql").write_text("CREATE TABLE extra (id int);\n", encoding="utf-8")
    query("UPDATE users SET username = 'keep' WHERE id = 1")
    capsys.readouterr()
    assert cli("replay", case) == 2
    assert "다시 만든다" in capsys.readouterr().err
    assert cli("flows", "--target", "newsfeed") == 2
    assert query("SELECT hash FROM harness_schema") == [noted]  # 다른 해시로 덮으면 다음부터 조용히 지나간다
    assert query("SELECT username FROM users WHERE id = 1") == ["keep"]


def test_target_version_follows_the_contents(newsfeed, copied):
    first = newsfeed.target_version()
    assert len(first) == 12 and int(first, 16) >= 0
    seen = {first}
    for rel in ("app/writes.py", "app/feed/fanout.py", "db/init/02_schema.sql"):
        path = copied / rel
        before = path.read_bytes()
        path.write_bytes(before + b"\n")
        seen.add(newsfeed.target_version())
        path.write_bytes(before)
        assert newsfeed.target_version() == first
    assert len(seen) == 4
    (copied / "app" / "more.py").write_text("", encoding="utf-8")
    assert newsfeed.target_version() not in seen


def test_report_names_the_target_version(cli, temp_db, newsfeed, tmp_path):
    cli("explore", "--target", "newsfeed", "--impl", "live_rank", "--runs", 1, "--pairs", 0, "--out", tmp_path)
    [path] = tmp_path.glob("*/report.json")
    assert json.loads(path.read_text(encoding="utf-8"))["target_version"] == newsfeed.target_version()
    assert newsfeed.target_version() in path.with_name("report.md").read_text(encoding="utf-8")
