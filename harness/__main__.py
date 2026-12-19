import argparse
import asyncio
import json
import re
import signal
import sys
import traceback
from datetime import datetime
from pathlib import Path

try:
    from harness.db import make_engine
    from harness.explore import Case, explore, run_case
    from harness.flows import run_flows
    from harness.slo import markdown as slo_markdown, run_slo
    from harness.target import load_target
except Exception:  # 의존성이 없을 때 파이썬 기본 종료 코드 1(새 위반)로 보이지 않게 한다
    traceback.print_exc()
    sys.exit(2)

STATUS = {"new": "새 위반", "known": "알려진 위험", "undecided": "결정 대기"}


def _markdown(report: dict) -> str:
    lines = [
        f"# 탐색 보고서: {report['target']} / {report['impl']}", "",
        f"시드 {report['seed']} 부터 세계 {report['pairs']}개에서 작업 쌍을 훑고 시드 {report['runs']}개를 무작위로 돌려"
        f" 모두 {report['executions']}번 실행했다. 대상 판본 {report['target_version']}.", "",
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
            lines.append(f"  - 처음 찾은 사례(시드 {v['first_seed']}, {v['first_execution']}번째 실행): {' '.join(v['detail'].split())}")
    lines += ["", "## 검사하지 못한 것", "", *(f"- {x}" for x in report["not_checked"]), ""]
    return "\n".join(lines)


async def _prepare(target, engine) -> None:
    if hasattr(target, "prepare"):
        await target.prepare(engine)


async def _explore(args) -> int:
    target = load_target(args.target)
    if args.impl not in target.impls:
        raise ValueError(f"{args.target} 의 구현체가 아니다: {args.impl} (있는 것: {', '.join(target.impls)})")
    out = Path(args.out) / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    engine = make_engine()
    try:
        await _prepare(target, engine)
        report = await explore(target, engine, args.impl, args.seed, args.runs, args.pairs, out)
    finally:
        await engine.dispose()
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    markdown = _markdown(report)
    (out / "report.md").write_text(markdown, encoding="utf-8")
    print(markdown)
    print(f"보고서: {out}")
    return int(any(v["status"] == "new" for v in report["violations"]))


async def _replay(args) -> int:
    case = Case.load(Path(args.case))
    target = load_target(case.target)
    engine = make_engine()
    try:
        await _prepare(target, engine)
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


async def _slo(args) -> int:
    # 기본 동작은 앱과 k6 를 남기고 죽는다. 예외로 바꿔 정리하는 코드를 거치게 한다
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(2))
    target = load_target(args.target)
    out = (Path(args.out) / f"{datetime.now():%Y%m%d-%H%M%S-%f}-slo").resolve()
    out.mkdir(parents=True)
    engine = make_engine()
    try:
        await _prepare(target, engine)
        report = await run_slo(target, engine, args.target, args.impl, args.repeats, args.duration, out)
    finally:
        await engine.dispose()
    (out / "slo.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "slo.md").write_text(slo_markdown(report), encoding="utf-8")
    print(slo_markdown(report))
    print(f"보고서: {out}")
    return int(bool(report["failed"]))


async def _flows(args) -> int:
    target = load_target(args.target)
    engine = make_engine()
    try:
        await _prepare(target, engine)
        return await run_flows(target, engine, args.target)
    finally:
        await engine.dispose()


def _seconds(value: str) -> int:
    if not re.fullmatch(r"[1-9]\d*s", value):
        raise argparse.ArgumentTypeError(f"20s 처럼 초로 적는다: {value}")
    return int(value[:-1])


def main() -> int:
    parser = argparse.ArgumentParser(prog="harness")
    sub = parser.add_subparsers(required=True)
    p = sub.add_parser("explore")
    p.add_argument("--target", required=True)
    p.add_argument("--impl", required=True)
    p.add_argument("--runs", type=int, default=200)
    p.add_argument("--pairs", type=int, default=2)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--out", default="reports")
    p.set_defaults(run=_explore)
    p = sub.add_parser("replay")
    p.add_argument("case")
    p.set_defaults(run=_replay)
    p = sub.add_parser("slo")
    p.add_argument("--target", required=True)
    p.add_argument("--impl", required=True)
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--duration", type=_seconds, default="20s")
    p.add_argument("--out", default="reports")
    p.set_defaults(run=_slo)
    p = sub.add_parser("flows")
    p.add_argument("--target", required=True)
    p.set_defaults(run=_flows)
    args = parser.parse_args()
    if getattr(args, "runs", 1) < 1:
        parser.error("--runs 는 1 이상이다")  # 0번 돌리고 통과로 세지 않는다
    if getattr(args, "repeats", 1) < 1:
        parser.error("--repeats 는 1 이상이다")
    if getattr(args, "pairs", 0) < 0:
        parser.error("--pairs 는 0 이상이다")
    try:
        return asyncio.run(args.run(args))
    except Exception:  # 실행 실패가 파이썬 기본 종료 코드 1(새 위반)로 보이지 않게 한다
        traceback.print_exc()
        return 2


if __name__ == "__main__":
    sys.exit(main())
