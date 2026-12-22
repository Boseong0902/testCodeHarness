"""작업마다 읽고 쓰는 테이블(발자국)과, 바뀐 작업과 겹치는 짝(구현 계획 4-1)."""
import json
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, StatementError
from sqlalchemy.ext.asyncio import AsyncEngine

from harness.explore import LOCK_KEY, make_case


@dataclass
class Footprint:
    op: str
    reads: list[str]
    writes: list[str]
    runs: int
    opaque: int


class _Recorder:
    """작업이 보내는 문장마다 같은 인자로 EXPLAIN 을 먼저 보내 계획에 나온 테이블을 모은다."""

    def __init__(self, conn):
        self.conn, self.reads, self.writes, self.deletes, self.opaque = conn, set(), set(), set(), 0

    async def execute(self, sql, params=None):
        try:
            # 계획 확인이 실패해도 작업의 트랜잭션이 깨지지 않게 SAVEPOINT 안에서 한다
            async with self.conn.begin_nested():
                plan = (await self.conn.execute(text("EXPLAIN (FORMAT JSON) " + sql.text), params)).scalar_one()
        except (StatementError, AttributeError):  # DB 오류, 다시 감쌀 수 없는 문장(bindparams 기본값 · text 가 아닌 것)
            self.opaque += 1
        else:
            reads, writes, deletes = _walk(json.loads(plan) if isinstance(plan, str) else plan, set(), set(), set())
            if reads or writes:
                self.reads |= reads
                self.writes |= writes
                self.deletes |= deletes
            else:
                self.opaque += 1
        return await self.conn.execute(sql, params)

    async def commit(self):
        await self.conn.commit()

    async def rollback(self):
        await self.conn.rollback()


def _walk(node, reads: set, writes: set, deletes: set) -> tuple[set, set, set]:
    if isinstance(node, list):
        for n in node:
            _walk(n, reads, writes, deletes)
    elif isinstance(node, dict):
        name = node.get("Relation Name")
        if name and node.get("Node Type") == "ModifyTable":
            writes.add(name)
            if node.get("Operation") == "Delete":
                deletes.add(name)
        elif name:
            reads.add(name)
        for key in ("Plan", "Plans"):
            if key in node:
                _walk(node[key], reads, writes, deletes)
    return reads, writes, deletes


async def _roots(engine: AsyncEngine, names: set[str]) -> dict[str, str]:
    """파티션 이름을 부모 테이블 이름으로 바꾼다."""
    async with engine.connect() as conn:
        return {n: (await conn.execute(text("SELECT coalesce(pg_partition_root(CAST(:n AS regclass))::text, CAST(:n AS text))"),
                                       {"n": n})).scalar_one() for n in names}


async def _hidden(engine: AsyncEngine, writes: set[str], deletes: set[str]) -> tuple[set[str], set[str], int]:
    """계획에 보이지 않는 것: 외래 키 검사가 읽는 부모 표, 지울 때 CASCADE · SET NULL 로 바뀌는 자식 표, 사용자 트리거 수."""
    async with engine.connect() as conn:
        async def names(sql: str, tables: set[str]) -> set[str]:
            return set((await conn.execute(text(sql), {"t": sorted(tables)})).scalars()) if tables else set()
        parents = await names("SELECT DISTINCT confrelid::regclass::text FROM pg_constraint"
                              " WHERE contype = 'f' AND conrelid::regclass::text = ANY(:t)", writes)
        # shortcut: CASCADE 는 한 단계만 따라간다. 자식의 자식까지 지우는 스키마가 생기면 되풀이한다
        children = await names("SELECT DISTINCT conrelid::regclass::text FROM pg_constraint"
                               " WHERE contype = 'f' AND confdeltype IN ('c', 'n', 'd') AND confrelid::regclass::text = ANY(:t)",
                               deletes)
        triggers = (await conn.execute(text("SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal"
                                            " AND tgrelid::regclass::text = ANY(:t)"), {"t": sorted(writes)})).scalar_one()
    return parents, children, triggers


async def record(target, engine: AsyncEngine, impl: str, op_name: str, tries: int = 50, want: int = 5) -> Footprint:
    reads, writes, deletes, opaque, ok = set(), set(), set(), 0, 0
    for seed in range(tries):
        case = make_case(target, impl, seed, only={op_name})
        if not case.ops:
            continue
        async with engine.connect() as guard:
            # 같은 DB 를 쓰는 탐색 · 시험과 겹치지 않게 run_case 와 같은 잠금을 잡는다
            await guard.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK_KEY})
            await target.reset(engine, impl, seed)
            async with engine.connect() as conn:
                rec = _Recorder(conn)
                try:
                    await target.bind(case.ops[0], impl)(rec)
                except (PermissionError, ValueError, DBAPIError):
                    continue  # 성공한 실행만 센다. 거절된 실행은 도중까지의 테이블만 보여 준다
        reads |= rec.reads
        writes |= rec.writes
        deletes |= rec.deletes
        opaque += rec.opaque
        ok += 1
        if ok == want:
            break
    if not ok:
        raise ValueError(f"{op_name} 이 {tries}번 안에 한 번도 성공하지 않았다")
    roots = await _roots(engine, reads | writes)
    reads, writes, deletes = ({roots[n] for n in group} for group in (reads, writes, deletes))
    parents, children, triggers = await _hidden(engine, writes, deletes)
    return Footprint(op_name, sorted(reads | parents), sorted(writes | children), ok, opaque + triggers)


async def record_all(target, engine: AsyncEngine, impl: str) -> dict[str, Footprint]:
    fps = {}
    for name in target.op_names(impl):
        try:
            fps[name] = await record(target, engine, impl, name)
        except ValueError:  # 한 번도 성공하지 못한 작업은 모든 작업과 겹친다고 보고 멈추지 않는다
            fps[name] = Footprint(name, [], [], 0, 1)
    return fps


def related(a: Footprint, b: Footprint) -> bool:
    if a.opaque or b.opaque:
        return True  # 테이블이 보이지 않은 문장은 겹친다고 본다
    return bool(set(a.writes) & (set(b.reads) | set(b.writes)) or set(b.writes) & set(a.reads))


def partners(fps: dict[str, Footprint], changed: set[str]) -> list[str]:
    return sorted(name for name, fp in fps.items()
                  if name in changed or any(related(fp, fps[c]) for c in changed))
