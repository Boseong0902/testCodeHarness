import argparse
import asyncio
import sys
import traceback
from datetime import date
from pathlib import Path

from benchmark.report import write_report
from benchmark.variants import MUTANTS

RESULTS = Path(__file__).parent / "results"


def main() -> int:
    parser = argparse.ArgumentParser(prog="benchmark")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("run", help="기준판을 확인하고 변이를 모두 잰다. 이미 잰 것은 건너뛴다")
    p.add_argument("--results", type=Path, default=RESULTS / f"{date.today()}.json",
                   help="원자료 파일. 날이 바뀐 뒤 이어 재려면 앞의 파일을 준다")
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--runs", type=int, default=200)
    p.add_argument("--pairs", type=int, default=2)
    p.add_argument("--only", help="확인용. 쉼표로 이은 변이 번호만 잰다")
    p = sub.add_parser("report", help="원자료에서 docs/효과 측정.md 를 만든다")
    p.add_argument("--results", type=Path, help="비우면 가장 늦은 날짜의 원자료")
    args = parser.parse_args()
    try:
        if args.command == "report":
            results = args.results or max(RESULTS.glob("*.json"))
            print(write_report(results))
            return 0
        only = set(args.only.split(",")) if args.only else None
        if only and (unknown := only - {v.id for v in MUTANTS}):
            parser.error(f"없는 변이다: {', '.join(sorted(unknown))}")
        from benchmark.run import measure
        return asyncio.run(measure(args.results, args.jobs, args.runs, args.pairs, only))
    except Exception:
        traceback.print_exc()
        return 2


if __name__ == "__main__":
    sys.exit(main())
