"""두 상태 견주기(구현 계획 7-1 harness/state.py)."""
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from harness.state import Compare

DROP = "DROP TABLE IF EXISTS tch_child, tch_note, tch_plain, tch_parent, tch_linked, tch_loose, tch_elsewhere, tch_post, tch_reply, tch_inbox"


@pytest.fixture
async def schema(engine):
    async with engine.begin() as conn:
        for sql in (
            DROP,
            "CREATE TABLE tch_parent (tch_parent_id serial PRIMARY KEY, sub serial, UNIQUE (tch_parent_id, sub))",
            "CREATE TABLE tch_child (x int, y int, FOREIGN KEY (x, y) REFERENCES tch_parent (tch_parent_id, sub))",
            "CREATE TABLE tch_plain (tch_parent_id int, amount int)",  # 외래 키 없이 이름만 같다
            "CREATE TABLE tch_note (seq int, link text, data jsonb, at timestamptz)",
            "CREATE TABLE tch_post (id serial PRIMARY KEY)",
            "CREATE TABLE tch_reply (id serial PRIMARY KEY)",
            "CREATE TABLE tch_linked (tch_ref_id int REFERENCES tch_post (id))",
            "CREATE TABLE tch_loose (tch_ref_id int)",
            "CREATE TABLE tch_inbox (id int PRIMARY KEY, read boolean, link text)",
        ):
            await conn.execute(text(sql))
    yield engine
    async with engine.begin() as conn:
        await conn.execute(text(DROP))


BASE = {"tch_parent": [{"tch_parent_id": 1, "sub": 1}, {"tch_parent_id": 2, "sub": 2}]}
NOTE = {"seq": 1, "link": None, "data": None, "at": None}


def after(new, **tables):
    """처음 두 줄에 번호 new 인 부모 하나가 는 상태."""
    return {"tch_parent": [*BASE["tch_parent"], {"tch_parent_id": new, "sub": new + 10}], **tables}


async def diff(engine, got, want, order_columns=()):
    compare = await Compare.create(SimpleNamespace(order_columns=order_columns), engine)
    return compare.diff(got, want, BASE)


def refs(n):
    """새 번호 n 을 가리키는 여러 칸 외래 키, 같은 이름의 칸, 링크 글, JSON 속 id."""
    return after(n, tch_child=[{"x": n, "y": n + 10}], tch_plain=[{"tch_parent_id": n, "amount": 7}],
                 tch_note=[{**NOTE, "link": f"/posts/{n}", "data": {"postId": n, "items": [{"id": n}], "url": f"/p/{n}"}}])


async def test_new_numbers_are_equal_wherever_they_appear(schema):
    assert await diff(schema, refs(3), refs(8)) == []


@pytest.mark.parametrize("table, row", [
    ("tch_child", lambda n: {"x": n, "y": n}),
    ("tch_plain", lambda n: {"tch_parent_id": n, "amount": 7}),
    ("tch_note", lambda n: {**NOTE, "link": f"/posts/{n}"}),
    ("tch_note", lambda n: {**NOTE, "data": {"postId": n}}),
])
async def test_difference_in_a_number_that_was_there_at_the_start_is_kept(schema, table, row):
    lines = await diff(schema, after(3, **{table: [row(1)]}), after(3, **{table: [row(2)]}))
    assert [x.split(" ")[:2] for x in lines] == [["+", table], ["-", table]]


@pytest.mark.parametrize("got, want", [
    ({"data": {"count": 3}}, {"data": {"count": 8}}),  # id 가 아닌 수는 새 번호와 같아도 값을 본다
    ({"link": "3 posts"}, {"link": "8 posts"}),
])
async def test_other_numbers_are_compared_by_value(schema, got, want):
    assert await diff(schema, after(3, tch_note=[{**NOTE, **got}]), after(8, tch_note=[{**NOTE, **want}]))


async def test_times_are_equal_but_missing_time_is_not(schema):
    def at(value):
        return after(3, tch_note=[{**NOTE, "at": value}])
    assert await diff(schema, at("2026-01-01T00:00:00+00:00"), at("2026-02-02T00:00:00+00:00")) == []
    assert await diff(schema, at("2026-01-01T00:00:00+00:00"), at(None))


@pytest.mark.parametrize("order_columns, same", [((), False), (("tch_note.seq",), True)])
async def test_order_columns_are_ignored(schema, order_columns, same):
    got, want = (after(3, tch_note=[{**NOTE, "seq": n}]) for n in (1, 2))
    assert (await diff(schema, got, want, order_columns) == []) is same


async def test_row_count_difference_is_reported(schema):
    assert len(await diff(schema, after(3, tch_plain=[{"tch_parent_id": 3, "amount": 1}] * 2),
                          after(3, tch_plain=[{"tch_parent_id": 3, "amount": 1}]))) == 1


async def test_id_column_without_foreign_key_follows_the_same_name(schema):
    assert await diff(schema, after(3, tch_loose=[{"tch_ref_id": 7}]), after(3, tch_loose=[{"tch_ref_id": 8}])) == []


async def test_id_column_is_compared_by_value_when_the_name_points_to_two_numbers(schema):
    async with schema.begin() as conn:  # 같은 이름이 다른 번호를 가리켜 어느 것인지 알 수 없다
        await conn.execute(text("CREATE TABLE tch_elsewhere (tch_ref_id int REFERENCES tch_reply (id))"))
    assert await diff(schema, after(3, tch_loose=[{"tch_ref_id": 7}]), after(3, tch_loose=[{"tch_ref_id": 8}]))


async def test_new_number_does_not_touch_text_that_was_there_at_the_start(schema):
    # 새 글 번호 3 이 원래 있던 다른 표의 「문서 3」 기록과 우연히 같다. 한쪽만 바뀌어 보이면 거짓 경보다
    old = {**NOTE, "link": "/documents/3", "data": {"docId": 3}}
    compare = await Compare.create(SimpleNamespace(), schema)
    base = {**BASE, "tch_note": [old]}
    assert compare.diff(after(3, tch_note=[old]), after(4, tch_note=[old]), base) == []
    assert compare.diff(after(3, tch_note=[]), after(4, tch_note=[old]), base) != []


async def test_marking_an_old_row_read_keeps_its_old_link(schema):
    row = {"id": 1, "read": False, "link": "/documents/3"}
    compare = await Compare.create(SimpleNamespace(), schema)
    base = {**BASE, "tch_inbox": [row]}
    read = {**row, "read": True}
    # 한쪽만 새 번호가 3 이다. 바뀐 것은 읽음 표시뿐이라 두 상태는 같다
    assert compare.diff(after(3, tch_inbox=[read]), after(4, tch_inbox=[read]), base) == []
