"""발자국 기록과 짝 고르기(구현 계획 4-1 harness/footprint.py)."""
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from harness.footprint import Footprint, _roots, partners, record, record_all, related
from harness.target import load_target


def fp(op, reads=(), writes=(), opaque=0):
    return Footprint(op, list(reads), list(writes), 1, opaque)


@pytest.mark.parametrize("a, b, expected", [
    (fp("a", writes=["t"]), fp("b", writes=["t"]), True),  # 쓰기와 쓰기
    (fp("a", writes=["t"]), fp("b", reads=["t"]), True),  # 내 쓰기와 남의 읽기
    (fp("a", reads=["t"]), fp("b", writes=["t"]), True),  # 내 읽기와 남의 쓰기
    (fp("a", reads=["t"]), fp("b", reads=["t"]), False),  # 읽기끼리는 겹치지 않는다
    (fp("a", writes=["x"]), fp("b", writes=["y"], reads=["z"]), False),  # 테이블이 다르다
    (fp("a", opaque=1), fp("b", writes=["y"]), True),  # 보이지 않는 것은 겹친다고 본다
    (fp("a", writes=["y"]), fp("b", opaque=2), True),
])
def test_related_by_tables(a, b, expected):
    assert related(a, b) is expected


def test_partners_include_changed_op_itself_even_when_nothing_overlaps():
    fps = {"a": fp("a", writes=["x"]), "b": fp("b", writes=["y"])}
    assert partners(fps, {"a"}) == ["a"]


def test_partners_are_sorted_by_name():
    fps = {n: fp(n, writes=["t"]) for n in ["c", "a", "b"]}
    assert partners(fps, {"c"}) == ["a", "b", "c"]


def test_partners_of_several_changed_ops_are_the_union():
    fps = {"a": fp("a", writes=["x"]), "b": fp("b", reads=["x"]), "c": fp("c", writes=["y"]),
           "d": fp("d", reads=["y"]), "e": fp("e", reads=["z"])}
    assert partners(fps, {"a", "c"}) == ["a", "b", "c", "d"]


# 아래는 DB 를 쓴다

async def test_record_finds_the_table_an_op_writes(engine, fake, fake_target):
    got = await record(fake_target, engine, "atomic", "bump")
    assert got.writes == ["tch_test"]


async def test_record_counts_statements_without_tables_as_opaque(engine, fake, fake_target):
    got = await record(fake_target, engine, "atomic", "noise")  # SELECT 1
    assert got.opaque > 0 and got.writes == []


async def test_record_stops_with_value_error_when_op_never_succeeds(engine, fake, fake_target):
    with pytest.raises(ValueError):
        await record(fake_target, engine, "atomic", "fail", tries=3)


async def test_record_uses_want_successful_runs(engine, fake, fake_target):
    got = await record(fake_target, engine, "atomic", "bump", want=3)
    assert got.runs == 3


async def test_record_keeps_writes_after_a_statement_explain_cannot_plan(engine, fake, fake_target):
    got = await record(fake_target, engine, "atomic", "locked", want=3)  # LOCK 은 EXPLAIN 이 안 된다
    assert (got.writes, got.runs) == (["tch_test"], 3) and got.opaque >= 1


async def test_record_survives_a_commit_in_the_middle_of_an_op(engine, fake, fake_target):
    got = await record(fake_target, engine, "atomic", "half", want=3)
    assert (got.writes, got.runs) == (["tch_test"], 3)


async def test_record_all_does_not_stop_at_an_op_that_never_succeeds(engine, fake, fake_target):
    got = await record_all(fake_target, engine, "atomic")
    assert got["fail"] == Footprint("fail", [], [], 0, 1)
    assert got["bump"].writes == ["tch_test"]  # 뒤의 작업도 기록한다


@pytest.fixture
async def partitions(engine):
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE tch_part (id int) PARTITION BY RANGE (id)"))
        await conn.execute(text("CREATE TABLE tch_part_1 PARTITION OF tch_part FOR VALUES FROM (0) TO (10)"))
    yield
    async with engine.begin() as conn:
        await conn.execute(text("DROP TABLE IF EXISTS tch_part CASCADE"))


async def test_roots_turn_a_partition_into_its_parent(engine, partitions):
    assert await _roots(engine, {"tch_part_1", "tch_part"}) == {"tch_part_1": "tch_part", "tch_part": "tch_part"}


class FkTarget:
    """부모 표 하나, 지우면 따라 지워지는 자식, 지우면 NULL 이 되는 자식, 사용자 트리거가 있는 표."""

    name = "fk"
    impls = ["x"]
    tables = ["tch_fk_cascade", "tch_fk_setnull", "tch_fk_trig", "tch_fk_parent"]

    def op_names(self, impl):
        return ["insert_child", "delete_parent", "insert_trig"]

    def gen_ops(self, rng, impl, seed, only=None):
        return [{"op": name} for name in sorted(only or self.op_names(impl))[:1]]

    async def reset(self, engine, impl, seed):
        async with engine.begin() as conn:
            if not (await conn.execute(text("SELECT current_database()"))).scalar_one().endswith("_harness"):
                raise RuntimeError("시험용 DB 가 아니다")
            for stmt in [
                *(f"DROP TABLE IF EXISTS {t} CASCADE" for t in self.tables),
                "CREATE TABLE tch_fk_parent (id int PRIMARY KEY)",
                "CREATE TABLE tch_fk_cascade (id int, pid int REFERENCES tch_fk_parent ON DELETE CASCADE)",
                "CREATE TABLE tch_fk_setnull (id int, pid int REFERENCES tch_fk_parent ON DELETE SET NULL)",
                "CREATE TABLE tch_fk_trig (id int)",
                "CREATE OR REPLACE FUNCTION tch_fk_noop() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$",
                "CREATE TRIGGER t BEFORE INSERT ON tch_fk_trig FOR EACH ROW EXECUTE FUNCTION tch_fk_noop()",
                "INSERT INTO tch_fk_parent VALUES (1)",
            ]:
                await conn.execute(text(stmt))

    def bind(self, op, impl):
        sql = {"insert_child": "INSERT INTO tch_fk_cascade VALUES (1, 1)",
               "delete_parent": "DELETE FROM tch_fk_parent WHERE id = 1",
               "insert_trig": "INSERT INTO tch_fk_trig VALUES (1)"}[op["op"]]

        async def run(conn):
            await conn.execute(text(sql))
            await conn.commit()
        return run


@pytest.fixture
async def fk(engine):
    target = FkTarget()
    await target.reset(engine, "x", 0)
    yield target
    async with engine.begin() as conn:
        for t in target.tables:
            await conn.execute(text(f"DROP TABLE IF EXISTS {t} CASCADE"))
        await conn.execute(text("DROP FUNCTION IF EXISTS tch_fk_noop()"))


async def test_record_adds_the_parent_of_a_foreign_key_to_reads(engine, fk):
    got = await record(fk, engine, "x", "insert_child", want=1)
    assert ("tch_fk_parent" in got.reads, got.writes, got.opaque) == (True, ["tch_fk_cascade"], 0)


async def test_record_adds_cascade_and_set_null_children_to_writes_on_delete(engine, fk):
    got = await record(fk, engine, "x", "delete_parent", want=1)
    assert {"tch_fk_parent", "tch_fk_cascade", "tch_fk_setnull"} <= set(got.writes)


async def test_record_counts_a_user_trigger_as_opaque(engine, fk):
    got = await record(fk, engine, "x", "insert_trig", want=1)
    assert got.writes == ["tch_fk_trig"] and got.opaque >= 1


@pytest.fixture(scope="module")
def _cache():
    return {}


@pytest.fixture
async def newsfeed_fps(engine, _cache):
    if "fps" not in _cache:  # 모든 작업을 기록하는 데 오래 걸려 한 번만 한다
        _cache["fps"] = await record_all(load_target("newsfeed"), engine, "fanout")
    return _cache["fps"]


def test_create_post_writes_posts_and_feed_items(newsfeed_fps):
    assert {"posts", "feed_items"} <= set(newsfeed_fps["create_post"].writes)


def test_reconcile_like_counts_writes_counters_and_reads_likes(newsfeed_fps):
    got = newsfeed_fps["reconcile_like_counts"]
    assert "post_counters" in got.writes and "likes" in got.reads


def test_approve_is_paired_with_create_post(newsfeed_fps):
    assert "create_post" in partners(newsfeed_fps, {"approve"})


def test_reconcile_like_counts_is_paired_with_like_and_unlike(newsfeed_fps):
    assert {"like", "unlike"} <= set(partners(newsfeed_fps, {"reconcile_like_counts"}))


async def test_record_counts_the_statements_of_an_op_with_commits(engine, fake, fake_target):
    assert (await record(fake_target, engine, "atomic", "half")).steps == 4  # 끊을 자리를 고르는 길이


async def test_roots_drop_the_schema_that_is_in_the_search_path(engine):
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA IF EXISTS tch_schema CASCADE"))
        await conn.execute(text("CREATE SCHEMA tch_schema"))
        await conn.execute(text("CREATE TABLE tch_schema.tch_t (id int)"))
    found = create_async_engine(engine.url, connect_args={"server_settings": {"search_path": "tch_schema,public"}})
    try:
        # 발자국의 계획은 「tch_schema.tch_t」 를, regclass::text 는 search_path 에 있으면 「tch_t」 를 낸다
        assert await _roots(found, {"tch_schema.tch_t"}) == {"tch_schema.tch_t": "tch_t"}
        assert await _roots(engine, {"tch_schema.tch_t"}) == {"tch_schema.tch_t": "tch_schema.tch_t"}
    finally:
        await found.dispose()
        async with engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA tch_schema CASCADE"))
