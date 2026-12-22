import argparse
import asyncio
import json
import sys
import traceback
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

try:
    from harness.db import make_engine
    from harness.explore import Case, explore, run_case
    from harness.footprint import partners, record_all, related
    from harness.target import load_target
except Exception:  # 의존성이 없을 때 파이썬 기본 종료 코드 1(새 위반)로 보이지 않게 한다
    traceback.print_exc()
    sys.exit(2)

STATUS = {"new": "새 위반", "known": "알려진 위험", "undecided": "결정 대기"}


def _markdown(report: dict) -> str:
    lines = [
        f"# 탐색 보고서: {report['target']} / {report['impl']}", "",
        f"시드 {report['seed']} 부터 시드 {report['runs']}개를 모두 {report['executions']}번 실행했다."
        + (f" 바뀐 작업이 든 사례를 만들지 못해 건너뛴 시드는 {report['skipped']}개다." if report.get("must") else ""), "",
        *([f"쓴 작업: {', '.join(report['only'])}", ""] if report.get("only") else []),
        "## 작업", "", "| 작업 | 실행 | 성공 | 거절 | 끊김 | 오류 |", "|---|---|---|---|---|---|",
        *(f"| {name} | {c['run']} | {c['ok']} | {c['rejected']} | {c['killed']} | {c['error']} |"
          for name, c in report["ops"].items()),
    ]
    lines += ["", "## 겹쳐 본 쌍", "", "| 쌍 | 둘 다 성공하며 겹친 실행 |", "|---|---|",
              *(f"| {pair} | {n} |" for pair, n in report["overlaps"].items())]
    for status, title in STATUS.items():
        found = [v for v in report["violations"] if v["status"] == status]
        lines += ["", f"## {title} {len(found)}건", ""]
        for v in found:
            lines.append(f"- {v['invariant']} [{', '.join(v['ops'])}]{' 끊기 필요' if v['fault'] else ''} {v['count']}회, 최소 사례 `{v['case']}`"
                         + (f", {v['known_id']}" if v["known_id"] else ""))
            if v["minimize_error"]:
                lines.append(f"  - 최소화 실패: {v['minimize_error']}")
            lines.append(f"  - 처음 찾은 사례(시드 {v['first_seed']}): {' '.join(v['detail'].split())}")
    lines += ["", "## 검사하지 못한 것", "", *(f"- {x}" for x in report["not_checked"]), ""]
    return "\n".join(lines)


def _target(args):
    target = load_target(args.target)
    if args.impl not in target.impls:
        raise ValueError(f"{args.target} 의 구현체가 아니다: {args.impl} (있는 것: {', '.join(target.impls)})")
    return target


def _out(args) -> Path:
    return Path(args.out) / datetime.now().strftime("%Y%m%d-%H%M%S-%f")


def _footprint_lines(fps: dict, changed: set[str] = frozenset()) -> list[str]:
    lines = ["| 작업 | 읽기 | 쓰기 | 보이지 않은 문장 | 기록한 성공 실행 |", "|---|---|---|---|---|"]
    lines += [f"| {f.op} | {', '.join(f.reads)} | {', '.join(f.writes)} | {f.opaque} | {f.runs} |" for f in fps.values()]
    for c in sorted(changed):
        lines += ["", f"### {c} 의 짝", ""]
        for name in partners(fps, {c}):
            if name == c:
                lines.append(f"- {name}: 자신(두 번 보내기)")
                continue
            a, b = fps[c], fps[name]
            why = sorted(set(a.writes) & (set(b.reads) | set(b.writes)) | set(b.writes) & set(a.reads))
            lines.append(f"- {name}: {', '.join(why) if why else '테이블이 보이지 않은 문장이 있다'}")
    return lines


async def _footprint(args) -> int:
    target = _target(args)
    engine = make_engine()
    try:
        fps = await record_all(target, engine, args.impl)
    finally:
        await engine.dispose()
    out = _out(args)
    out.mkdir(parents=True, exist_ok=True)
    (out / "footprint.json").write_text(json.dumps({k: asdict(v) for k, v in fps.items()}, ensure_ascii=False, indent=2),
                                        encoding="utf-8")
    pairs = [f"- {a} + {b}" for a in fps for b in fps if a < b and related(fps[a], fps[b])]
    print("\n".join([f"# 발자국: {args.target} / {args.impl}", "", *_footprint_lines(fps), "", "## 겹치는 쌍", "", *pairs]))
    print(f"보고서: {out}")
    return 0


async def _explore(args) -> int:
    target = _target(args)
    out = _out(args)
    engine = make_engine()
    head: list[str] = []
    try:
        only = must = None
        if getattr(args, "ops", None) is not None:  # changed 명령
            must = {name.strip() for name in args.ops.split(",") if name.strip()}
            if not must:
                raise ValueError("--ops 에 바뀐 작업 이름이 없다")
            unknown = must - set(target.op_names(args.impl))
            if unknown:
                raise ValueError(f"{args.target} / {args.impl} 의 작업이 아니다: {', '.join(sorted(unknown))}")
            fps = await record_all(target, engine, args.impl)
            only = set(partners(fps, must))
            head = [f"# 바뀐 작업: {', '.join(sorted(must))}", "", *_footprint_lines(fps, must), ""]
        report = await explore(target, engine, args.impl, args.seed, args.runs, out, only, must)
    finally:
        await engine.dispose()
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    markdown = "\n".join([*head, _markdown(report)])
    (out / "report.md").write_text(markdown, encoding="utf-8")
    print(markdown)
    print(f"보고서: {out}")
    return int(any(v["status"] == "new" for v in report["violations"]))


async def _replay(args) -> int:
    case = Case.load(Path(args.case))
    target = load_target(case.target)
    engine = make_engine()
    try:
        outcome = await run_case(target, engine, case)
    finally:
        await engine.dispose()
    print(f"순서: {outcome.schedule}")
    for op, result in zip(case.ops, outcome.results, strict=True):
        print(f"{op} -> {result.status} {result.detail}")
    # 재현되는지만 본다. 줄이지 않은 사례일 수 있어 알려진 위험과 견주지 않는다
    undecided = getattr(target, "report_only", ())
    for v in outcome.violations:
        print(f"{STATUS['undecided'] if v.invariant in undecided else '위반'} {v.invariant}: {v.detail}")
    if not outcome.violations:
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
    p.add_argument("--ops", required=True, help="바뀐 작업 이름, 쉼표로 나눈다")
    p.add_argument("--runs", type=int, default=200)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--out", default="reports")
    p.set_defaults(run=_explore)
    p = sub.add_parser("footprint")
    p.add_argument("--target", required=True)
    p.add_argument("--impl", required=True)
    p.add_argument("--out", default="reports")
    p.set_defaults(run=_footprint)
    p = sub.add_parser("replay")
    p.add_argument("case")
    p.set_defaults(run=_replay)
    args = parser.parse_args()
    if getattr(args, "runs", 1) < 1:
        parser.error("--runs 는 1 이상이다")  # 0번 돌리고 통과로 세지 않는다
    try:
        return asyncio.run(args.run(args))
    except Exception:  # 실행 실패가 파이썬 기본 종료 코드 1(새 위반)로 보이지 않게 한다
        traceback.print_exc()
        return 2


if __name__ == "__main__":
    sys.exit(main())
