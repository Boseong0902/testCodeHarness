"""바뀐 작업을 빠짐없이 훑는다(구현 계획 7-1). 무작위 탐색이 우연히 만들던 것을 여기서는 꼭 만든다.

바뀐 작업마다: 같은 요청 두 번, 모든 문장에서 끊고 다시 보내기, 짝마다 모든 문장 사이에 한 번 끼어들기."""
import json
from collections import Counter
from dataclasses import replace

from harness.explore import Case, Finds, Outcome, make_case, run_case
from harness.state import Compare, short, tables

SEEDS = 30  # 짝마다 인자를 찾아 보는 시드의 수
CANDIDATES = 6  # 서로 영향을 주는 인자를 찾을 때까지 견주어 보는 후보의 수
INSTANCES = 2  # 짝마다 훑는 인자의 수
ALL = 500  # 작업 하나를 끝까지 보내는 차례의 수


class Sweep:
    def __init__(self, target, impl: str, finds: Finds, compare: Compare):
        self.target, self.impl, self.finds, self.cmp = target, impl, finds, compare
        self.engine = finds.engine
        self.cache: dict[str, Outcome] = {}  # 차례로 돌린 결과. 같은 것을 여러 짝이 쓴다
        self.again: dict[str, Outcome] = {}  # 작업 하나는 한 번 더 돌려, 돌릴 때마다 달라지는 칸을 배운다

    @classmethod
    async def create(cls, target, impl: str, finds: Finds) -> "Sweep":
        return cls(target, impl, finds, await Compare.create(target, finds.engine))

    def case(self, seed: int, ops: list[dict], schedule=(), faults=()) -> Case:
        name = getattr(self.target, "name", type(self.target).__name__)
        return Case(name, self.impl, seed, ops, list(schedule), [list(f) for f in faults])

    async def run(self, case: Case) -> Outcome:
        self.finds.sweep_runs += 1
        return await run_case(self.target, self.engine, case, snap=True)

    async def serial(self, seed: int, ops: list[dict]) -> Outcome:
        key = json.dumps([seed, ops], sort_keys=True)
        if key not in self.cache:
            case = self.case(seed, ops, [i for i in range(len(ops)) for _ in range(ALL)])
            self.cache[key] = await self.run(case)
            if len(ops) == 1:
                self.again[key] = await self.run(case)
        out = self.cache[key]
        if key in self.again:
            self.cmp.learn(out.state, self.again[key].state, out.base)
        return out

    def same(self, a: Outcome, b: Outcome) -> bool:
        return not self.cmp.diff(a.state, b.state, a.base)

    def suspect(self, invariant: str, case: Case, detail: str, got: Outcome, want: Outcome) -> None:
        names = [op["op"] for op in case.ops if op["op"] != self.later]
        path = self.finds.out_dir / f"case-{'-'.join(names)}-{case.seed}-{invariant}.json"
        lines = self.cmp.diff(got.state, want.state, got.base)
        # 어긋난 표가 다르면 다른 증상이다. 하나로 묶으면 처음 것이 나머지를 가린다
        key = (invariant, frozenset(names), bool(case.faults), tables(lines))
        if key not in self.finds.found:
            path = path.with_stem(f"{path.stem}-{sum(k[0] == invariant for k in self.finds.found)}")
        self.finds.add(key, case, invariant, f"{detail}\n{short(lines)}", path)

    @property
    def later(self) -> str | None:
        """시간이 지나게 하는 작업의 이름(대상이 정한다). 끊긴 요청의 임대가 끝난 뒤 다시 보내는 것을 만든다."""
        return getattr(self.target, "later", None)

    async def instances(self, a: str, b: str) -> tuple[list[tuple[int, dict, dict]], int]:
        """혼자서는 둘 다 성공하는 인자. 차례를 바꾸면 결과가 달라지는 것과, 차례와 상관없지만 서로 영향을 주는 것을
        하나씩 먼저 고른다. 뒤의 것이 없으면 겹쳐야만 어긋나는 짝(예: 세기와 다시 세기)을 놓친다.
        그 안에서는 영향이 큰(달라지는 줄이 많은) 것을 고른다. 조금만 바꾸는 인자로는 섞여도 드러나지 않는다.
        서로 영향을 주지 않는 인자는 버리고 그 수를 같이 돌려준다. 기록 표에 줄만 보태는 짝이 대부분 여기 든다."""
        order, touch, apart = [], [], 0
        for seed in range(SEEDS):
            ops = make_case(self.target, self.impl, seed, {a, b}, {a}).ops
            x = next((op for op in ops if op["op"] == a), None)
            y = next((op for op in ops if op["op"] == b and op != x), None)
            if not x or not y:
                continue
            if [(await self.serial(seed, [op])).results[0].status for op in (x, y)] != ["ok", "ok"]:
                continue
            xy, yx = await self.serial(seed, [x, y]), await self.serial(seed, [y, x])
            rejected = any(r.status != "ok" for out in (xy, yx) for r in out.results)
            if (size := len(self.cmp.diff(xy.state, yx.state, xy.base))) or rejected:
                order.append((size, (seed, x, y)))
            elif size := await self.touching(seed, x, y, xy):
                touch.append((size, (seed, x, y)))
            else:
                apart += 1
            if len(order) + len(touch) + apart == CANDIDATES:
                break
        order, touch = ([one for _, one in sorted(group, key=lambda g: -g[0])] for group in (order, touch))
        return (order[:1] + touch[:1] + order[1:] + touch[1:])[:INSTANCES], apart

    async def touching(self, seed: int, x: dict, y: dict, both: Outcome) -> int:
        """둘을 이어 돌려 바뀐 줄과, 하나씩 돌려 바뀐 줄을 더한 것이 다른 줄의 수. 0 이면 서로 영향이 없다."""
        def change(out: Outcome) -> Counter:
            return Counter(self.cmp.diff(out.state, out.base, out.base))
        together, apart = change(both), change(await self.serial(seed, [x])) + change(await self.serial(seed, [y]))
        return ((together - apart) + (apart - together)).total()

    async def serial_gap(self, case: Case, out: Outcome) -> tuple[str, Outcome] | None:
        """두 작업을 겹쳐 돌린 결과가 차례로 돌린 어느 결과와도 다르면 (설명, 견준 결과)."""
        x, y = case.ops
        done = [op for op, r in zip(case.ops, out.results, strict=True) if r.status == "ok"]
        if not done:
            return None
        serial = [await self.serial(case.seed, [x, y]), await self.serial(case.seed, [y, x])]
        if len(done) == 2:
            fits = [s for s in serial if all(r.status == "ok" for r in s.results)]
        else:  # 한쪽이 거절됐으면 성공한 쪽만 돌린 것과 같아도 된다
            fits = [await self.serial(case.seed, done), *(s for s in serial if any(r.status != "ok" for r in s.results))]
        if any(self.same(out, s) for s in fits):
            return None
        return ("겹쳐 돌린 결과가 어느 차례로 하나씩 돌린 결과와도 다르다" + ("" if fits else "(차례로 돌리면 하나는 거절된다)"),
                fits[0] if fits else serial[0])

    async def twice_gap(self, seed: int, x: dict) -> tuple[str, Outcome] | None:
        once, twice = await self.serial(seed, [x]), await self.serial(seed, [x, x])
        if twice.results[1].status != "ok" or self.same(twice, once):
            return None
        return "같은 요청을 두 번 보내면 한 번과 다르다", once

    async def retry_gap(self, case: Case, out: Outcome) -> tuple[str, Outcome] | None:
        x = case.ops[0]
        await self.serial(case.seed, [x])  # 달라지는 칸을 배운다
        once = await self.serial(case.seed, case.ops[:-1])  # 시간을 보내는 작업이 바꾼 것은 차이로 보지 않는다
        if out.results[0].status != "killed" or self.same(out, once):
            return None
        if await self.twice_gap(case.seed, x) and self.same(out, await self.serial(case.seed, case.ops)):
            return None  # 두 번 보내면 둘이 되는 것과 같은 까닭이다. TWICE 로 적는다
        return (f"{out.results[0].detail}. 다시 보낸 요청은 {out.results[-1].status} {out.results[-1].detail}."
                " 한 번 성공한 것과 다르다", once)

    async def recheck(self, case: Case) -> list[str]:
        """저장한 사례를 다시 돌려 SERIAL · TWICE · RETRY 를 다시 견준다(replay)."""
        ops = [op for op in case.ops if op["op"] != self.later]
        if len(ops) != 2:
            return []
        gaps = {}
        for op in ops:  # 돌릴 때마다 달라지는 칸을 먼저 배운다
            await self.serial(case.seed, [op])
        out = await self.run(case)
        if case.faults:
            gaps["RETRY"] = await self.retry_gap(case, out) if ops[0] == ops[1] else None
        else:
            gaps["TWICE"] = await self.twice_gap(case.seed, ops[0]) if ops[0] == ops[1] else None
            gaps["SERIAL"] = await self.serial_gap(case, out) if len(case.ops) == 2 else None
        return [f"{name}: {gap[0]}\n{short(self.cmp.diff(out.state, gap[1].state, out.base))}"
                for name, gap in gaps.items() if gap]

    async def preempt(self, seed: int, x: dict, y: dict) -> None:
        """한쪽이 k 문장까지 간 뒤 다른 쪽이 끝까지 끼어드는 순서를 모든 k 에 대해 돌린다."""
        ops = [x, y]
        alone = [await self.serial(seed, [op]) for op in ops]
        label, broken, seen = f"{x['op']}-{y['op']}-{seed}", {}, set()
        for first in (0, 1):
            for k in range(1, len(alone[first].schedule)):
                case = self.case(seed, ops, [first] * k + [1 - first] * ALL + [first] * ALL)
                out = await self.run(case)
                self.finds.count(case, out)
                if tuple(out.schedule) in seen:
                    continue
                seen.add(tuple(out.schedule))
                self.finds.note(broken, case, out, label)
                if not out.violations and (gap := await self.serial_gap(case, out)):
                    self.suspect("SERIAL", replace(case, schedule=out.schedule), gap[0], out, gap[1])
        await self.finds.settle(broken)

    async def cut(self, seed: int, x: dict) -> None:
        """모든 문장 앞에서 끊고, 커밋마다 응답을 잃어 보고, 다시 보낸다."""
        once = await self.serial(seed, [x])
        if gap := await self.twice_gap(seed, x):
            twice = await self.serial(seed, [x, x])
            self.suspect("TWICE", self.case(seed, [x, x], twice.schedule), gap[0], twice, gap[1])
        ops = [x, {"op": self.later}, x] if self.later else [x, x]
        turns = [i for i in range(len(ops)) for _ in range(ALL)]
        faults = [[0, n] for n in range(1, len(once.schedule) + 1)] + [[0, n, "after"] for _, n in once.commits]
        broken: dict = {}
        for fault in faults:
            case = self.case(seed, ops, turns, [fault])
            out = await self.run(case)
            self.finds.count(case, out)
            self.finds.note(broken, case, out, f"{x['op']}-cut-{seed}")
            if not out.violations and (gap := await self.retry_gap(case, out)):
                self.suspect("RETRY", replace(case, schedule=out.schedule), gap[0], out, gap[1])
        await self.finds.settle(broken)

    async def alone(self, a: str) -> None:
        """바뀐 작업 하나: 두 번 보내기, 끊고 다시 보내기, 같은 요청 둘이 겹치기."""
        found = 0
        for seed in range(SEEDS):
            x = next((op for op in make_case(self.target, self.impl, seed, {a}, {a}).ops if op["op"] == a), None)
            if x is None or (await self.serial(seed, [x])).results[0].status != "ok":
                continue
            await self.cut(seed, x)
            await self.preempt(seed, x, dict(x))
            found += 1
            if found == INSTANCES:
                return
        if not found:
            self.finds.not_swept.append(f"{a} 은 혼자서 성공하는 인자를 찾지 못해 훑지 못했다")

    async def pair(self, a: str, b: str) -> None:
        picked, apart = await self.instances(a, b)
        if not picked and apart:
            self.finds.not_swept.append(f"{a} + {b} 은 서로 영향을 주는 인자를 찾지 못해(인자 {apart}개) 끼어들기를 하지 않았다")
        elif not picked:
            self.finds.not_swept.append(f"{a} + {b} 은 둘 다 성공하는 인자를 찾지 못해 훑지 못했다")
        for seed, x, y in picked:
            await self.preempt(seed, x, y)
