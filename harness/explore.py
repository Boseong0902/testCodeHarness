import json
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from itertools import combinations, combinations_with_replacement
from pathlib import Path
from random import Random

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from harness.known import find_known, load_known
from harness.schedule import Result, run_steps

MAX_STATEMENT = 6  # 끊을 자리를 고르는 범위. 작업이 이보다 짧으면 끊기지 않고 끝난다
ORDERS = 3  # 사례 하나를 돌려 보는 순서의 수. 같은 작업이라도 순서가 맞아야 어긋난다
LOCK_KEY = 0x7463_68  # "tch"


@dataclass
class Case:
    target: str
    impl: str
    seed: int
    ops: list[dict]
    schedule: list[int] = field(default_factory=list)
    faults: list[list[int]] = field(default_factory=list)
    world: dict = field(default_factory=dict)

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "Case":
        data = json.loads(path.read_text(encoding="utf-8"))
        if "world" not in data:  # 시드로 다시 만들면 세계를 만드는 코드가 바뀌었을 때 조용히 「위반 없음」이 된다
            raise ValueError(f"처음 세계(world)가 없는 옛 사례다: {path}")
        return cls(**data)


@dataclass
class Violation:
    invariant: str
    detail: str


class NotReproduced(RuntimeError):
    pass


@dataclass
class Outcome:
    violations: list[Violation]
    schedule: list[int]
    results: list[Result]


def make_case(target, impl: str, seed: int) -> Case:
    rng = Random(f"case-{seed}")
    world = target.make_world(seed)
    ops = target.gen_ops(rng, impl, world)
    faults = [[rng.randrange(len(ops)), rng.randint(1, MAX_STATEMENT)]] if rng.random() < 0.5 else []
    return Case(getattr(target, "name", type(target).__name__), impl, seed, ops, [], faults, world)


def _chooser(case: Case):
    if not case.schedule:
        return Random(f"schedule-{case.seed}").choice
    left = iter(case.schedule)

    def choose(ready: list[int]) -> int:
        return next((i for i in left if i in ready), min(ready))
    return choose


async def run_case(target, engine: AsyncEngine, case: Case) -> Outcome:
    async with engine.connect() as guard:
        # 사례마다 DB 를 비운다. 같은 DB 를 쓰는 다른 실행(시험 등)과 겹치지 않게 트랜잭션이 끝날 때까지 잠근다
        await guard.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK_KEY})
        await target.reset(engine, case.impl, case.world)
        trace = await run_steps(engine, [target.bind(op, case.impl) for op in case.ops],
                                _chooser(case), case.faults)
        for op, result in zip(case.ops, trace.results, strict=True):
            # 하네스나 사례의 실수(인자 · 속성 오류 등)를 대상의 결함으로 세지 않는다
            if result.status == "error" and not result.detail.startswith("SQLSTATE"):
                raise RuntimeError(f"DB 오류가 아닌 예외다: {op} -> {result.detail}")
        violations = await target.check(engine, case.impl, case, trace.results)
    return Outcome(violations, trace.schedule, trace.results)


def _orders(case: Case) -> list[Case]:
    """첫째는 사례 그대로(시드로 고른 순서), 나머지는 무작위 순서를 적어 넣은 것이다."""
    n = len(case.ops)
    # 따를 수 없는 차례는 건너뛰므로 넉넉히 적는다
    return [case, *(replace(case, schedule=Random(f"order-{case.seed}-{k}").choices(range(n), k=n * 20))
                    for k in range(1, ORDERS))]


def _without_op(case: Case, i: int) -> Case:
    return replace(
        case, ops=case.ops[:i] + case.ops[i + 1:],
        schedule=[j - (j > i) for j in case.schedule if j != i],
        faults=[[j - (j > i), n] for j, n in case.faults if j != i],
    )


def _smaller(case: Case, part: str, i: int) -> Case:
    if part == "ops":
        return _without_op(case, i)
    items = getattr(case, part)
    return replace(case, **{part: items[:i] + items[i + 1:]})


async def minimize(target, engine: AsyncEngine, case: Case, invariant: str) -> Case:
    async def run(c: Case) -> Outcome | None:
        out = await run_case(target, engine, c)
        return out if any(v.invariant == invariant for v in out.violations) else None

    out = await run(case)
    if out is None:
        raise NotReproduced(f"다시 돌리니 {invariant} 위반이 나오지 않는다")
    case = replace(case, schedule=out.schedule)
    for part in ("ops", "faults", "schedule"):
        shrunk = True
        while shrunk:
            shrunk = False
            for i in reversed(range(len(getattr(case, part)))):
                smaller = _smaller(case, part, i)
                # 빈 순서는 「시드로 고른다」는 뜻이라 하나는 남긴다
                if smaller.ops and smaller.schedule and await run(smaller):
                    case, shrunk = smaller, True
    if await run(case) is None:
        raise NotReproduced(f"최소화한 사례에서 {invariant} 위반이 다시 나오지 않는다")
    return case


def overlapped(case: Case, out: Outcome) -> set[tuple[str, str]]:
    """둘 다 성공했고 첫 문장부터 끝 문장까지의 구간이 겹친 작업 종류의 쌍."""
    spans = []
    for i, (op, result) in enumerate(zip(case.ops, out.results, strict=True)):
        at = [n for n, j in enumerate(out.schedule) if j == i]
        if result.status == "ok" and at:
            spans.append((op["op"], at[0], at[-1]))
    return {tuple(sorted((a, b))) for (a, a0, a1), (b, b0, b1) in combinations(spans, 2) if a0 < b1 and b0 < a1}


def classify(target, known: list[dict], case: Case, invariant: str) -> tuple[str, str | None]:
    if invariant in getattr(target, "report_only", ()):
        return "undecided", None
    hit = find_known(known, case, invariant)
    return ("known", hit["id"]) if hit else ("new", None)


async def explore(target, engine: AsyncEngine, impl: str, seed: int, runs: int, pairs: int, out_dir: Path) -> dict:
    """시드 seed 부터 세계 pairs 개에서 작업 쌍을 훑고 사례 runs 개를 돌린다. 보고서 내용을 돌려준다.

    사례는 찾는 즉시 out_dir 에 쓴다.
    """
    name = getattr(target, "name", type(target).__name__)
    known = load_known(name)
    stats: dict[str, Counter] = {}
    found: dict[tuple, dict] = {}
    overlaps: Counter = Counter()
    executions = 0

    async def run(case: Case, label: str, broken: dict) -> Outcome:
        """한 번 돌려 세고, 처음 깨진 불변식이면 사례를 쓰고 broken 에 넣는다."""
        nonlocal executions
        out = await run_case(target, engine, case)
        executions += 1
        for op, result in zip(case.ops, out.results, strict=True):
            stats.setdefault(op["op"], Counter())[result.status] += 1
        overlaps.update(overlapped(case, out))
        for v in out.violations:
            if v.invariant not in broken:
                # 다음 순서나 줄이는 도중에 실행이 실패해도 찾은 것이 남게 먼저 쓴다
                out_dir.mkdir(parents=True, exist_ok=True)
                path = out_dir / f"case-{label}-{v.invariant}.json"
                original = replace(case, schedule=out.schedule)
                original.save(path)
                broken[v.invariant] = original, v.detail, path, executions
        return out

    async def settle(broken: dict) -> None:
        """사례마다 처음 깨진 순서만 줄여 같은 원인끼리 묶는다."""
        for invariant, (original, detail, path, at) in broken.items():
            error = None
            try:
                small = await minimize(target, engine, original, invariant)
            except NotReproduced as exc:  # 재현되지 않아도 버리지 않고 원래 사례와 실제 순서를 남긴다
                small, error = original, str(exc)
            # 최소화하지 못한 것은 작업 이름이 같아도 원인이 같다고 볼 수 없다
            key = (invariant, frozenset(op["op"] for op in small.ops), bool(small.faults), path.name if error else None)
            if key in found:
                found[key]["count"] += 1
                path.unlink()
                continue
            status, known_id = classify(target, [] if error else known, small, invariant)
            small.save(path)
            found[key] = {"status": status, "known_id": known_id, "invariant": invariant,
                          "ops": [op["op"] for op in small.ops], "fault": bool(small.faults), "count": 1,
                          "first_seed": original.seed, "first_execution": at, "case": path.name, "detail": detail,
                          "minimize_error": error}

    for s in range(seed, seed + pairs):
        world = target.make_world(s)
        for ops in target.gen_pairs(Random(f"pairs-{s}"), impl, world):
            broken = {}
            label = "-".join([str(s), *(op["op"] for op in ops)])
            serial = await run(Case(name, impl, s, ops, [0], [], world), label, broken)
            # 첫째를 마지막 문장(커밋) 앞에 세우고 둘째를 끝까지 보낸다. 둘째가 첫째의 잠금에 막히면 첫째가 먼저 커밋한다
            stop = serial.schedule.count(0) - 1
            await run(Case(name, impl, s, ops, [0] * stop + [1] * 20 + [0], [], world), label, broken)
            await settle(broken)
    for s in range(seed, seed + runs):
        broken = {}
        for ordered in _orders(make_case(target, impl, s)):
            await run(ordered, str(s), broken)
        await settle(broken)

    never_ok = sorted(op for op, c in stats.items() if not c["ok"])
    seen = {f"{a} + {b}": overlaps[a, b] for a, b in combinations_with_replacement(sorted(stats), 2)}
    return {
        "target": name, "target_version": target.target_version() if hasattr(target, "target_version") else None,
        "impl": impl, "seed": seed, "runs": runs, "pairs": pairs, "executions": executions,
        "ops": {op: {"run": c.total(), **{k: c[k] for k in ("ok", "rejected", "killed", "error")}}
                for op, c in sorted(stats.items())},
        "overlaps": {pair: n for pair, n in seen.items() if n},
        "violations": list(found.values()),
        "not_checked": [*getattr(target, "not_checked", ()),
                        *(f"{op} 은 한 번도 성공하지 않았다" for op in never_ok),
                        *(f"{pair} 은 둘 다 성공하며 겹친 적이 없다" for pair, n in seen.items() if not n)],
    }
