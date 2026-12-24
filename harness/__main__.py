import argparse
import asyncio
import json
import shutil
import sys
import traceback
from dataclasses import asdict
from pathlib import Path

try:
    from harness.api import (
        STATUS,
        failing,
        footprint_lines,
        load,
        markdown,
        out_dir,
        run_changed,
        unseen,
    )
    from harness.db import make_engine
    from harness.explore import Case, Finds, explore, run_case
    from harness.footprint import record_all, related
    from harness.known import TARGETS
    from harness.sweep import Sweep
    from harness.target import load_target
except Exception:  # 의존성이 없을 때 파이썬 기본 종료 코드 1(새 위반)로 보이지 않게 한다
    traceback.print_exc()
    sys.exit(2)


def _target(args):
    return load(args.target, args.impl)


async def _footprint(args) -> int:
    target = _target(args)
    engine = make_engine(target)
    try:
        fps = await record_all(target, engine, args.impl)
    finally:
        await engine.dispose()
    out = out_dir(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "footprint.json").write_text(json.dumps({k: asdict(v) for k, v in fps.items()}, ensure_ascii=False, indent=2),
                                        encoding="utf-8")
    pairs = [f"- {a} + {b}" for a in fps for b in fps if a < b and related(fps[a], fps[b])]
    print("\n".join([f"# 발자국: {args.target} / {args.impl}", "", *footprint_lines(fps), "", "## 겹치는 쌍", "", *pairs]))
    print(f"보고서: {out}")
    return 0


def _write(out: Path, report: dict, text: str) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "report.md").write_text(text, encoding="utf-8")


async def _explore(args) -> int:
    target = _target(args)
    out = out_dir(args.out)
    engine = make_engine(target)
    try:
        report = await explore(target, engine, args.impl, args.seed, args.runs, out)
    finally:
        await engine.dispose()
    text = markdown(report)
    _write(out, report, text)
    print(text)
    print(f"보고서: {out}")
    return int(any(v["status"] == "new" for v in report["violations"]))


async def _changed(args) -> int:
    ops = None if args.ops is None else args.ops.split(",")
    report, text, out = await run_changed(args.target, args.impl, ops=ops, since=args.since,
                                          runs=args.runs, seed=args.seed, out=args.out, jobs=args.jobs)
    print(text)
    print(f"보고서: {out}")
    if not report["ops_changed"] and unseen(report):
        return 4  # 바뀐 코드가 있는데 하나도 보지 못했다. 0(새 위반 없음)과 섞이면 통과로 읽힌다
    return int(bool(failing(report)))


async def _pin(args) -> int:
    source = Path(args.case)
    case = Case.load(source)
    target = load_target(case.target)
    engine = make_engine(target)
    try:
        outcome = await run_case(target, engine, case)
    finally:
        await engine.dispose()
    broken = sorted({v.invariant for v in outcome.violations})
    if not broken:
        print("위반이 나지 않아 고정하지 않는다", file=sys.stderr)
        return 2
    # 같은 결함이 같은 이름이 되게 이름순으로 잇는다. 그래야 덮지 않기가 두 번 고정을 막는다
    ops = "-".join(sorted({op["op"] for op in case.ops}))
    folder = TARGETS / case.target / "cases"
    paths = [folder / f"{ops}-{inv}.json" for inv in broken]
    if taken := [p for p in paths if p.exists()]:
        print(f"이미 있어 덮지 않는다: {', '.join(map(str, taken))}", file=sys.stderr)
        return 2
    folder.mkdir(parents=True, exist_ok=True)
    for p in paths:
        shutil.copyfile(source, p)
        print(f"고정했다: {p}")
    return 0


async def _replay(args) -> int:
    case = Case.load(Path(args.case))
    target = load_target(case.target)
    engine = make_engine(target)
    try:
        outcome = await run_case(target, engine, case)
        sweep = await Sweep.create(target, case.impl, Finds(target, engine, Path(args.case).parent))
        suspects = await sweep.recheck(case)
    finally:
        await engine.dispose()
    print(f"순서: {outcome.schedule}")
    for op, result in zip(case.ops, outcome.results, strict=True):
        print(f"{op} -> {result.status} {result.detail}")
    # 재현되는지만 본다. 줄이지 않은 사례일 수 있어 알려진 위험과 견주지 않는다
    undecided = getattr(target, "report_only", ())
    for v in outcome.violations:
        print(f"{STATUS['undecided'] if v.invariant in undecided else '위반'} {v.invariant}: {v.detail}")
    for line in suspects:
        print(f"{STATUS['undecided']} {line}")
    if not outcome.violations and not suspects:
        print("위반 없음")
    return int(any(v.invariant not in undecided for v in outcome.violations))


def main() -> int:
    parser = argparse.ArgumentParser(prog="harness")
    sub = parser.add_subparsers(required=True)
    p = sub.add_parser("explore")
    p.add_argument("--target", required=True)
    p.add_argument("--impl", required=True)
    p.add_argument("--runs", type=int, default=200)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--out", default="reports")
    p.set_defaults(run=_explore)
    p = sub.add_parser("changed")
    p.add_argument("--target", required=True)
    p.add_argument("--impl", required=True)
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--ops", help="바뀐 작업 이름, 쉼표로 나눈다")
    group.add_argument("--since", help="이 git 리비전과 작업 트리의 diff 로 바뀐 작업을 고른다")
    p.add_argument("--runs", type=int, default=200)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--out", default="reports")
    p.add_argument("--jobs", type=int, default=1, help="나란히 돌릴 프로세스 수. 프로세스마다 시험 DB 를 복사해 쓴다")
    p.set_defaults(run=_changed)
    p = sub.add_parser("footprint")
    p.add_argument("--target", required=True)
    p.add_argument("--impl", required=True)
    p.add_argument("--out", default="reports")
    p.set_defaults(run=_footprint)
    p = sub.add_parser("replay")
    p.add_argument("case")
    p.set_defaults(run=_replay)
    p = sub.add_parser("pin")
    p.add_argument("case")
    p.set_defaults(run=_pin)
    args = parser.parse_args()
    if getattr(args, "runs", 1) < 1:
        parser.error("--runs 는 1 이상이다")  # 0번 돌리고 통과로 세지 않는다
    if getattr(args, "jobs", 1) < 1:
        parser.error("--jobs 는 1 이상이다")
    try:
        return asyncio.run(args.run(args))
    except Exception:  # 실행 실패가 파이썬 기본 종료 코드 1(새 위반)로 보이지 않게 한다
        traceback.print_exc()
        return 2


if __name__ == "__main__":
    sys.exit(main())
