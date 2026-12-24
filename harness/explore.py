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
from harness.state import BUILT_IN, read_state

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

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "Case":
        return cls(**json.loads(path.read_text(encoding="utf-8")))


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
    commits: list[tuple[int, int]] = field(default_factory=list)
    base: dict | None = None  # snap 이면 작업을 돌리기 전과 뒤의 모든 표
    state: dict | None = None


REDRAWS = 20  # must 의 작업이 들 때까지 작업 목록을 다시 뽑는 횟수


def make_case(target, impl: str, seed: int, only: set[str] | None = None, must: set[str] | None = None,
              steps: dict[str, int] | None = None) -> Case:
    """steps 는 작업마다 문장 수. 있으면 끊을 자리를 작업의 끝까지 고른다."""
    name = getattr(target, "name", type(target).__name__)
    for k in range(REDRAWS if must else 1):
        # k = 0 은 예전과 같은 난수라 must 가 없으면 사례가 바뀌지 않는다
        rng = Random(f"case-{seed}" if k == 0 else f"case-{seed}-{k}")
        ops = target.gen_ops(rng, impl, seed, only) if only is not None else target.gen_ops(rng, impl, seed)
        if ops and (not must or any(op["op"] in must for op in ops)):
            faults = []
            if rng.random() < 0.5:
                i = rng.randrange(len(ops))
                faults = [[i, rng.randint(1, (steps or {}).get(ops[i]["op"]) or MAX_STATEMENT)]]
            return Case(name, impl, seed, ops, [], faults)
    return Case(name, impl, seed, [], [], [])


def _chooser(case: Case):
    if not case.schedule:
        return Random(f"schedule-{case.seed}").choice
    left = iter(case.schedule)

    def choose(ready: list[int]) -> int:
        return next((i for i in left if i in ready), min(ready))
    return choose


async def run_case(target, engine: AsyncEngine, case: Case, snap: bool = False) -> Outcome:
    async with engine.connect() as guard:
        # 사례마다 DB 를 비운다. 같은 DB 를 쓰는 다른 실행(시험 등)과 겹치지 않게 트랜잭션이 끝날 때까지 잠근다
        await guard.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK_KEY})
        await target.reset(engine, case.impl, case.seed)
        base = await read_state(engine) if snap else None
        trace = await run_steps(engine, [target.bind(op, case.impl) for op in case.ops],
                                _chooser(case), case.faults)
        for op, result in zip(case.ops, trace.results, strict=True):
            # 하네스나 사례의 실수(인자 · 속성 오류 등)를 대상의 결함으로 세지 않는다
            if result.status == "error" and not result.detail.startswith("SQLSTATE"):
                raise RuntimeError(f"DB 오류가 아닌 예외다: {op} -> {result.detail}")
        state = await read_state(engine) if snap else None  # check 가 DB 를 고치는 대상이 있어 먼저 읽는다
        violations = await target.check(engine, case.impl, case, trace.results)
    return Outcome(violations, trace.schedule, trace.results, trace.commits, base, state)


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
        faults=[[j - (j > i), *rest] for j, *rest in case.faults if j != i],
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
    changed = True
    while changed:  # 순서를 줄이고 나면 앞에서 못 뺀 작업이 빠지기도 해서, 줄지 않을 때까지 다시 돈다
        changed = False
        for part in ("ops", "faults", "schedule"):
            shrunk = True
            while shrunk:
                shrunk = False
                for i in reversed(range(len(getattr(case, part)))):
                    smaller = _smaller(case, part, i)
                    if part == "ops" and smaller.ops and not smaller.schedule:
                        smaller = replace(smaller, schedule=[0])  # 하나 남은 차례가 뺀 작업 것이었으면 남은 작업에 준다
                    # 빈 순서는 「시드로 고른다」는 뜻이라 하나는 남긴다
                    if smaller.ops and smaller.schedule and await run(smaller):
                        case, shrunk, changed = smaller, True, True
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
    if invariant in BUILT_IN and not hit:  # 사람이 정한 기준이 아니라 견주어 찾은 의심이라 실패로 세지 않는다
        return "undecided", None
    return ("known", hit["id"]) if hit else ("new", None)


class Finds:
    """돌린 것을 세고, 위반을 최소화해 모은다. 무작위 탐색과 훑기(sweep.py)가 같이 쓴다."""

    def __init__(self, target, engine: AsyncEngine, out_dir: Path):
        self.target, self.engine, self.out_dir = target, engine, out_dir
        self.known = load_known(getattr(target, "name", type(target).__name__))
        self.stats: dict[str, Counter] = {}
        self.overlaps: Counter = Counter()
        self.found: dict[tuple, dict] = {}
        self.skipped = 0  # 작업을 뽑지 못한 시드
        self.not_swept: list[str] = []
        self.sweep_runs = 0

    def merge(self, other: "Finds") -> None:
        for name, c in other.stats.items():
            self.stats.setdefault(name, Counter()).update(c)
        self.overlaps.update(other.overlaps)
        self.skipped += other.skipped
        self.not_swept += other.not_swept
        self.sweep_runs += other.sweep_runs
        for key, v in other.found.items():
            if key in self.found:
                self.found[key]["count"] += v["count"]
                (self.out_dir / v["case"]).unlink(missing_ok=True)
            else:
                self.found[key] = v

    def count(self, case: Case, out: Outcome) -> None:
        for op, result in zip(case.ops, out.results, strict=True):
            if op["op"] == getattr(self.target, "later", None):
                continue  # 시간을 보내는 것은 대상의 작업이 아니다
            self.stats.setdefault(op["op"], Counter())[result.status] += 1
        self.overlaps.update(overlapped(case, out))

    def add(self, key: tuple, case: Case, invariant: str, detail: str, path: Path, error: str | None = None) -> None:
        if key in self.found:
            self.found[key]["count"] += 1
            path.unlink(missing_ok=True)
            return
        status, known_id = classify(self.target, [] if error else self.known, case, invariant)
        path.parent.mkdir(parents=True, exist_ok=True)
        case.save(path)
        self.found[key] = {"status": status, "known_id": known_id, "invariant": invariant,
                           "ops": [op["op"] for op in case.ops], "fault": bool(case.faults), "count": 1,
                           "first_seed": case.seed, "case": path.name, "detail": detail, "minimize_error": error}

    async def run(self, orders: list[Case], label: str) -> None:
        """작업이 같고 순서나 끊는 자리만 다른 사례들을 돌린다. 불변식마다 처음 깨진 것만 줄인다."""
        broken: dict[str, tuple[Case, str, Path]] = {}
        for ordered in orders:
            out = await run_case(self.target, self.engine, ordered)
            self.count(ordered, out)
            self.note(broken, ordered, out, label)
        await self.settle(broken)

    def note(self, broken: dict, case: Case, out: Outcome, label: str) -> None:
        for v in out.violations:
            if v.invariant not in broken:
                # 다음 순서나 줄이는 도중에 실행이 실패해도 찾은 것이 남게 먼저 쓴다
                self.out_dir.mkdir(parents=True, exist_ok=True)
                path = self.out_dir / f"case-{label}-{v.invariant}.json"
                original = replace(case, schedule=out.schedule)
                original.save(path)
                broken[v.invariant] = original, v.detail, path

    async def settle(self, broken: dict) -> None:
        for invariant, (original, detail, path) in broken.items():
            error = None
            try:
                small = await minimize(self.target, self.engine, original, invariant)
            except NotReproduced as exc:  # 재현되지 않아도 버리지 않고 원래 사례와 실제 순서를 남긴다
                small, error = original, str(exc)
            # 최소화하지 못한 것은 작업 이름이 같아도 원인이 같다고 볼 수 없다
            key = (invariant, frozenset(op["op"] for op in small.ops), bool(small.faults), path.name if error else None)
            self.add(key, small, invariant, detail, path, error)


async def explore_seeds(finds: Finds, impl: str, seed: int, runs: int, only: set[str] | None = None,
                        must: set[str] | None = None, steps: dict[str, int] | None = None) -> None:
    for s in range(seed, seed + runs):
        case = make_case(finds.target, impl, s, only, must, steps)
        if case.ops:
            await finds.run(_orders(case), str(s))
        else:
            finds.skipped += 1


async def explore(target, engine: AsyncEngine, impl: str, seed: int, runs: int, out_dir: Path,
                  only: set[str] | None = None, must: set[str] | None = None) -> dict:
    """시드 seed 부터 runs 개를 돌리고 보고서 내용을 돌려준다. 사례는 찾는 즉시 out_dir 에 쓴다.

    only 는 쓸 작업 이름, must 는 사례마다 하나는 들어야 하는 작업 이름이다(구현 계획 4-1)."""
    finds = Finds(target, engine, out_dir)
    await explore_seeds(finds, impl, seed, runs, only, must)
    return summary(target, impl, seed, runs, finds, only, must)


def summary(target, impl: str, seed: int, runs: int, finds: Finds, only: set[str] | None = None,
            must: set[str] | None = None) -> dict:
    skipped = finds.skipped
    stats, overlaps = finds.stats, finds.overlaps
    never_ok = sorted(name for name, c in stats.items() if not c["ok"])
    pairs = {f"{a} + {b}": overlaps[a, b] for a, b in combinations_with_replacement(sorted(stats), 2)}
    return {
        "target": getattr(target, "name", type(target).__name__), "impl": impl, "seed": seed, "runs": runs, "executions": (runs - skipped) * ORDERS,
        "only": sorted(only or ()), "must": sorted(must or ()), "skipped": skipped,
        "ops": {name: {"run": c.total(), **{k: c[k] for k in ("ok", "rejected", "killed", "error")}}
                for name, c in sorted(stats.items())},
        "overlaps": {pair: n for pair, n in pairs.items() if n},
        "violations": list(finds.found.values()),
        "not_checked": [*getattr(target, "not_checked", ()),
                        *(f"{name} 은 한 번도 성공하지 않았다" for name in never_ok), *finds.not_swept,
                        *(f"{pair} 은 둘 다 성공하며 겹친 적이 없다" for pair, n in pairs.items() if not n)],
    }
