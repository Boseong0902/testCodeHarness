"""기준판과 변이. 대상 폴더는 읽기만 하고, 임시 폴더의 사본에 바꾸기를 넣는다.

변이 목록은 결과를 보기 전에 정한 것이다(docs/구현 계획.md 2-5). 빼거나 바꾸지 않는다.
"""
import shutil
from dataclasses import dataclass
from pathlib import Path

# test_bench · test_db_settings 는 쓰기 코드와 무관하고 Docker 가 필요하다
SKIPPED_TESTS = ("test_bench.py", "test_db_settings.py")

# 기준판: 원래 코드의 동시성 결함을 함수 감싸기로 고친다. 잠금이 첫 문장이라 뒤의 문장은 앞선 쓰기의 커밋을 본다.
# 대조는 카운터 행을 먼저 잠가야, 좋아요가 카운터를 고치고 커밋하기를 기다린 다음 문장에서 센다
SERIAL = "SELECT pg_advisory_xact_lock(7310)"
LOCKS = {
    **dict.fromkeys(("create_post", "update_post", "delete_post", "approve", "leave", "follow", "unfollow"), SERIAL),
    "reconcile_like_counts": "SELECT 1 FROM post_counters ORDER BY post_id FOR UPDATE",
}
LOCKED = '''

def _locked(fn, sql):
    from functools import wraps

    @wraps(fn)
    async def run(conn, *args, **kwargs):
        await conn.execute(text(sql))
        return await fn(conn, *args, **kwargs)
    return run


'''


@dataclass(frozen=True)
class Variant:
    id: str
    impl: str
    what: str
    edits: tuple[tuple[str, str], ...] = ()
    unlocked: str | None = None  # 기준판의 잠금을 뺄 함수

    @property
    def group(self) -> str:
        return self.id[0]


def _before(old: str, new: str) -> tuple[tuple[str, str], ...]:
    return ((old, new + old),)


COMMIT = "await conn.commit()\n"
ADD_ONE = '''await conn.execute(text(
            "UPDATE post_counters SET like_count = like_count + 1 WHERE post_id = :p"
        ), {"p": post_id})'''
SUB_ONE = ADD_ONE.replace("+ 1", "- 1")
LIVE_ADD = 'await conn.execute(LIVE_SQL["like"], {"d": 1, "p": post_id})'
LIVE_SUB = 'await conn.execute(LIVE_SQL["like"], {"d": -1, "p": post_id})'
LIVE_DELETE = 'await conn.execute(LIVE_SQL["delete"], {"p": post_id})'
COUNTED_LIKE = "    if inserted and impl in COUNTED:\n"
COUNTED_UNLIKE = "    if deleted and impl in COUNTED:\n"
NEW_POST = "    post_id = (await conn.execute(text(\n"


def _read_then_write(table: str, change: str, lock: str = "") -> str:
    """읽은 값으로 쓴다. 순위표에는 30일이 지난 글의 줄이 없으므로 없으면 0줄을 고치고 끝난다."""
    return (f'n = (await conn.execute(text("SELECT like_count FROM {table} WHERE post_id = :p{lock}"),'
            ' {"p": post_id})).scalar() or 0\n'
            f'        await conn.execute(text("UPDATE {table} SET like_count = :n WHERE post_id = :p"),'
            f' {{"n": n {change}, "p": post_id}})')


ONE_MORE_QUERY = _before(NEW_POST, '    await _exists(conn, "SELECT 1 FROM clubs WHERE id = :c", c=club_id)\n')

BASELINES = [
    Variant("B1", "fanout", "기준판"),
    Variant("B2", "live_rank", "기준판"),
]
MUTANTS = [
    Variant("R1", "fanout", "글 작성의 잠금 없음", unlocked="create_post"),
    Variant("R2", "fanout", "글 수정의 잠금 없음", unlocked="update_post"),
    Variant("R3", "fanout", "탈퇴의 잠금 없음", unlocked="leave"),
    Variant("R4", "fanout", "팔로우의 잠금 없음", unlocked="follow"),
    Variant("R5", "fanout", "좋아요 대조가 원래 코드", unlocked="reconcile_like_counts"),

    Variant("C1", "fanout", "좋아요 수를 읽은 값 + 1 로 쓰기", ((ADD_ONE, _read_then_write("post_counters", "+ 1")),)),
    Variant("C2", "fanout", "취소 수를 읽은 값 - 1 로 쓰기", ((SUB_ONE, _read_then_write("post_counters", "- 1")),)),
    Variant("C3", "fanout", "좋아요를 「있나 보고 넣기」", (
        ('inserted = await _exists(conn, "INSERT INTO likes (post_id, user_id) VALUES (:p, :me)"\n'
         '                             " ON CONFLICT DO NOTHING RETURNING 1", p=post_id, me=me)',
         'inserted = not await _exists(conn, "SELECT 1 FROM likes WHERE post_id = :p AND user_id = :me",'
         ' p=post_id, me=me)\n'
         '    if inserted:\n'
         '        await conn.execute(text("INSERT INTO likes (post_id, user_id) VALUES (:p, :me)"),'
         ' {"p": post_id, "me": me})'),)),
    Variant("C4", "fanout", "취소를 「있나 보고 지우고」 지운 수와 상관없이 - 1", (
        ('deleted = await _exists(conn, "DELETE FROM likes WHERE post_id = :p AND user_id = :me"\n'
         '                            " RETURNING 1", p=post_id, me=me)',
         'deleted = await _exists(conn, "SELECT 1 FROM likes WHERE post_id = :p AND user_id = :me",'
         ' p=post_id, me=me)\n'
         '    if deleted:\n'
         '        await conn.execute(text("DELETE FROM likes WHERE post_id = :p AND user_id = :me"),'
         ' {"p": post_id, "me": me})'),)),
    Variant("C5", "live_rank", "순위표 좋아요를 읽은 값 + 1 로 쓰기", (
        (LIVE_ADD, _read_then_write("feed_rank_live", "+ 1")),)),
    Variant("C6", "live_rank", "취소가 순위표를 카운터보다 먼저 고침(잠금 순서 반대)", (
        (f"    if deleted and impl == LIVE:\n        {LIVE_SUB}\n", ""),
        (COUNTED_UNLIKE, f"    if deleted and impl == LIVE:\n        {LIVE_SUB}\n{COUNTED_UNLIKE}"))),

    Variant("A1", "fanout", "글 작성이 카운터 행 전에 커밋", _before(
        'await conn.execute(text("INSERT INTO post_counters', COMMIT + "    ")),
    Variant("A2", "fanout", "글 작성이 우편함 전에 커밋", _before(
        'await conn.execute(MAILBOX[impl]["tier1"]', COMMIT + "        ")),
    Variant("A3", "fanout", "좋아요가 카운터 전에 커밋", _before(COUNTED_LIKE, "    " + COMMIT)),
    Variant("A4", "fanout", "취소가 카운터 전에 커밋", _before(COUNTED_UNLIKE, "    " + COMMIT)),
    Variant("A5", "fanout", "승인이 우편함 전에 커밋", _before('for sql in MAILBOX[impl]["join"]:', COMMIT + "        ")),
    Variant("A6", "fanout", "탈퇴가 우편함 전에 커밋", _before('for sql in MAILBOX[impl]["leave"]:', COMMIT + "        ")),
    Variant("A7", "fanout", "팔로우가 우편함 전에 커밋", _before(
        'await conn.execute(MAILBOX[impl]["follow"]', COMMIT + "        ")),
    Variant("A8", "live_rank", "삭제가 순위표 전에 커밋", _before(LIVE_DELETE, COMMIT + "        ")),
    Variant("A9", "live_rank", "좋아요가 순위표 전에 커밋", _before(LIVE_ADD, COMMIT + "        ")),

    Variant("S1", "fanout", "취소가 카운터를 안 고침", ((SUB_ONE, "pass"),)),
    Variant("S2", "fanout", "승인이 우편함을 안 채움", (('MAILBOX[impl]["join"]', 'MAILBOX[impl]["join"][1:]'),)),
    Variant("S3", "fanout", "탈퇴가 2단계를 다시 안 넣음", (('MAILBOX[impl]["leave"]', 'MAILBOX[impl]["leave"][:1]'),)),
    Variant("S4", "fanout", "공개로 수정해도 팔로워에게 안 넣음", (
        ('if impl in MAILBOX and visibility == "PUBLIC":', "if False:"),)),
    Variant("S5", "live_rank", "삭제가 순위표를 안 지움", ((LIVE_DELETE, "pass"),)),

    Variant("P1", "fanout", "좋아요가 볼 수 있는지 안 봄", (
        ("\n  AND (p.visibility = 'PUBLIC' OR m.user_id IS NOT NULL)", ""),)),
    Variant("P2", "fanout", "승인이 회장인지 안 봄", (("c.id = m.club_id AND c.president_id = :me", "c.id = m.club_id"),)),

    Variant("N1", "fanout", "좋아요 수를 FOR UPDATE 로 읽고 + 1", (
        (ADD_ONE, _read_then_write("post_counters", "+ 1", " FOR UPDATE")),)),
    Variant("N2", "fanout", "글 작성에 조회 하나 더", ONE_MORE_QUERY),
    Variant("N3", "fanout", "좋아요 끝에 커밋 한 번 더", (
        (f"{LIVE_ADD}\n    {COMMIT}", f"{LIVE_ADD}\n    {COMMIT}    {COMMIT}"),)),
    Variant("N4", "live_rank", "순위표 좋아요 수를 FOR UPDATE 로 읽고 + 1", (
        (LIVE_ADD, _read_then_write("feed_rank_live", "+ 1", " FOR UPDATE")),)),
    Variant("N5", "live_rank", "글 작성에 조회 하나 더", ONE_MORE_QUERY),
]
# 만들다가(측정 전) 원래 코드와 결과를 구별할 수 없다고 드러난 변이. 빼지 않고 합계에서 따로 센다.
# C5: 좋아요 · 취소가 순위표보다 먼저 같은 글의 post_counters 행을 고쳐, 그 행 잠금이 읽고 쓰기를 차례로 세운다
EQUIVALENT = frozenset({"C5"})


def patch(source: str, variant: Variant) -> str:
    for old, new in variant.edits:
        if (n := source.count(old)) != 1:
            raise ValueError(f"{variant.id}: 바꿀 곳이 한 번이 아니라 {n}번 나온다: {old!r}")
        source = source.replace(old, new)
    if variant.unlocked is not None and variant.unlocked not in LOCKS:
        raise ValueError(f"{variant.id}: 기준판이 잠그지 않는 함수다: {variant.unlocked}")
    return source + LOCKED + "".join(
        f"{fn} = _locked({fn}, {sql!r})\n" for fn, sql in LOCKS.items() if fn != variant.unlocked)


def make_copy(target: Path, dest: Path, variant: Variant) -> None:
    ignore = shutil.ignore_patterns("__pycache__", *SKIPPED_TESTS)
    for name in ("app", "db", "seed", "tests"):
        shutil.copytree(target / name, dest / name, ignore=ignore)
    shutil.copy(target / "pytest.ini", dest)
    writes = dest / "app" / "writes.py"
    writes.write_text(patch(writes.read_text(encoding="utf-8"), variant), encoding="utf-8")
