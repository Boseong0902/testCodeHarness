"""흐름 지도(targets/<이름>/flows.json)를 대상과 견주고, 흐름마다 보내는 문장을 찍는다."""
import json
import re
from random import Random

from sqlalchemy import text

from harness.explore import LOCK_KEY
from harness.known import TARGETS

TABLE = re.compile(r"\b(?:FROM|JOIN|INTO|UPDATE(?!\s+SET\b))\s+([a-z_]\w*)", re.I)
SEEDS = range(1, 21)  # 작업마다 성공할 인자가 있는 세계를 찾는 범위


def load_flows(name: str) -> list[dict]:
    flows = json.loads((TARGETS / name / "flows.json").read_text(encoding="utf-8"))
    for f in flows:
        if not f["op"] and not f.get("reason"):
            raise ValueError(f"탐색하지 않는 이유가 없다: {f['trigger']}")
    return flows


def describe(sql: str) -> str:
    """첫 낱말과 표 이름. 표가 없으면 부르는 함수 이름을 적는다."""
    tables = dict.fromkeys(TABLE.findall(sql)) or re.findall(r"\b(\w+)\(", sql)[:1]
    return " ".join([sql.split()[0].upper(), ", ".join(tables)]).strip()


class _Recorder:
    def __init__(self, conn):
        self._conn, self.steps = conn, []

    async def execute(self, sql, params=None):
        self.steps.append(describe(str(sql)))
        return await self._conn.execute(sql, params)

    async def commit(self):
        self.steps.append("COMMIT")
        await self._conn.commit()

    async def rollback(self):
        self.steps.append("ROLLBACK")
        await self._conn.rollback()


async def _trace(target, engine, impl: str, name: str) -> list[str] | None:
    """작업 하나를 성공할 인자로 한 번 돌려 문장 순서를 얻는다. 이 구현체에 없는 작업이면 None."""
    for seed in SEEDS:
        world = target.make_world(seed)
        op = next((ops[0] for ops in target.gen_pairs(Random(seed), impl, world) if ops[0]["op"] == name), None)
        if op is None:
            continue
        async with engine.connect() as guard:
            await guard.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK_KEY})
            await target.reset(engine, impl, world)
            async with engine.connect() as conn:
                recorder = _Recorder(conn)
                await target.bind(op, impl)(recorder)
        return recorder.steps
    return None


async def run_flows(target, engine, name: str) -> int:
    flows = load_flows(name)
    mapped, actual = {f["trigger"] for f in flows}, target.triggers()
    for trigger in sorted(actual - mapped):
        print(f"지도에 없는 흐름: {trigger}")
    for trigger in sorted(mapped - actual):
        print(f"대상에서 없어진 흐름: {trigger}")
    if mapped - actual:  # 쓰기 함수도 같이 없어졌으면 문장을 찍다가 실행 실패(2)가 된다
        return 1
    if actual == mapped:
        print(f"지도와 대상이 같다. 흐름 {len(actual)}개")
    for f in flows:
        print(f"\n{f['trigger']}")
        if not f["op"]:
            print(f"  탐색하지 않는다: {f['reason']}")
            continue
        traces = {impl: await _trace(target, engine, impl, f["op"]) for impl in target.impls}
        if not any(traces.values()):
            raise RuntimeError(f"작업 {f['op']} 을 돌려 볼 수 없다")
        for impl, steps in traces.items():
            print(f"  {impl} {f['op']}: {' -> '.join(steps) if steps else '이 구현체에 없다'}")
    return int(actual != mapped)
