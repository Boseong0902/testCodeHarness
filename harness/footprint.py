"""작업마다 읽고 쓰는 테이블(발자국)과, 바뀐 작업과 겹치는 짝(구현 계획 4-1)."""
import json
import os
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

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
    steps: int = 0  # 성공한 실행 가운데 가장 긴 것의 문장 수(커밋 · 되돌리기 포함)
    code: list[tuple[str, int]] = field(default_factory=list)  # 실제로 지나간 대상 함수의 (파일, 첫 줄)


class _Recorder:
    """작업이 보내는 문장마다 같은 인자로 EXPLAIN 을 먼저 보내 계획에 나온 테이블을 모은다."""

    def __init__(self, conn):
        self.conn, self.reads, self.writes, self.deletes, self.opaque = conn, set(), set(), set(), 0
        self.steps = 0

    async def execute(self, sql, params=None):
        self.steps += 1
        try:
            # 계획 확인이 실패해도 작업의 트랜잭션이 깨지지 않게 SAVEPOINT 안에서 한다
            async with self.conn.begin_nested():
                # VERBOSE 여야 계획에 Schema 가 나온다
                explain = text("EXPLAIN (VERBOSE, FORMAT JSON) " + sql.text)
                # 문장에 붙은 bindparam(형 · 기본값, 예: JSONB)을 잇는다. 공개 API 가 없어 비공개 속성을 읽는다
                explain = explain.bindparams(*sql._bindparams.values())
                plan = (await self.conn.execute(explain, params)).scalar_one()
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
        self.steps += 1
        await self.conn.commit()

    async def rollback(self):
        self.steps += 1
        await self.conn.rollback()


def _walk(node, reads: set, writes: set, deletes: set) -> tuple[set, set, set]:
    if isinstance(node, list):
        for n in node:
            _walk(n, reads, writes, deletes)
    elif isinstance(node, dict):
        name = node.get("Relation Name")
        if name and node.get("Schema") not in (None, "public"):
            name = f"{node['Schema']}.{name}"  # regclass::text 와 같은 꼴. public 은 search_path 에 있어 이름만 둔다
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
    """파티션 이름을 부모 테이블 이름으로 바꾸고, _hidden 이 견주는 regclass::text 꼴(search_path 에 있으면 이름만)로 맞춘다."""
    async with engine.connect() as conn:
        return {n: (await conn.execute(text("SELECT coalesce(pg_partition_root(CAST(:n AS regclass)), CAST(:n AS regclass))::text"),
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


@contextmanager
def _calls(repo: Path | None):
    """대상 저장소의 함수 가운데 실제로 불린 것을 (파일, 첫 줄)로 모은다."""
    seen: set[tuple[str, int]] = set()
    if repo is None:
        yield seen
        return
    root = os.path.normcase(str(Path(repo).resolve())) + os.sep

    def hook(frame, event, _arg):
        if event == "call":
            code = frame.f_code
            if os.path.normcase(code.co_filename).startswith(root) and "site-packages" not in code.co_filename:
                seen.add((code.co_filename, code.co_firstlineno))
    before = sys.getprofile()
    sys.setprofile(hook)
    try:
        yield seen
    finally:
        sys.setprofile(before)


async def record(target, engine: AsyncEngine, impl: str, op_name: str, tries: int = 50, want: int = 5) -> Footprint:
    reads, writes, deletes, opaque, ok = set(), set(), set(), 0, 0
    steps, code = 0, set()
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
                    with _calls(getattr(target, "repo", None)) as called:
                        await target.bind(case.ops[0], impl)(rec)
                except (PermissionError, ValueError, DBAPIError):
                    continue  # 성공한 실행만 센다. 거절된 실행은 도중까지의 테이블만 보여 준다
        reads |= rec.reads
        writes |= rec.writes
        deletes |= rec.deletes
        opaque += rec.opaque
        steps = max(steps, rec.steps)
        code |= called
        ok += 1
        if ok == want:
            break
    if not ok:
        raise ValueError(f"{op_name} 이 {tries}번 안에 한 번도 성공하지 않았다")
    roots = await _roots(engine, reads | writes)
    reads, writes, deletes = ({roots[n] for n in group} for group in (reads, writes, deletes))
    parents, children, triggers = await _hidden(engine, writes, deletes)
    return Footprint(op_name, sorted(reads | parents), sorted(writes | children), ok, opaque + triggers,
                     steps, sorted(code))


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
