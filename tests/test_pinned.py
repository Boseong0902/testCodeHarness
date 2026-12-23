"""고정된 사례(구현 계획 5-1 「고정된 시험」).

cases/*.json 은 파일 이름 끝의 불변식이 지금 깨지는 사례, cases/fixed/*.json 은 고쳐서 이제 깨지지 않는 사례다.
cases/ 의 사례가 더 깨지지 않으면 이 시험이 실패한다. 결함을 고쳤으면 그 사례를 fixed/ 로 옮긴다.
"""
from pathlib import Path

import pytest

from harness.explore import Case, run_case
from harness.target import load_target

TARGETS = Path(__file__).parents[1] / "targets"
# 빈 매개변수 목록은 건너뜀으로 보이므로 두 폴더를 한 목록으로 만든다. fixed/ 가 없으면 그 몫은 생기지 않는다
PINNED = ([(p, True) for p in sorted(TARGETS.glob("*/cases/*.json"))]
          + [(p, False) for p in sorted(TARGETS.glob("*/cases/fixed/*.json"))])


@pytest.mark.parametrize("path, broken", PINNED, ids=[f"{p.parent.name}/{p.stem}" for p, _ in PINNED])
async def test_pinned_case(engine, path, broken):
    invariant = path.stem.rsplit("-", 1)[1]
    case = Case.load(path)
    outcome = await run_case(load_target(case.target), engine, case)
    assert (invariant in {v.invariant for v in outcome.violations}) is broken, outcome.violations


@pytest.mark.parametrize("path", [p for p, _ in PINNED], ids=[f"{p.parent.name}/{p.stem}" for p, _ in PINNED])
def test_pinned_name_is_sorted_ops_and_invariant(path):
    # pin 이 짓는 이름과 같은 꼴이어야 같은 결함을 두 번 고정하지 않는다
    ops = sorted({op["op"] for op in Case.load(path).ops})
    assert path.stem.rsplit("-", 1)[0] == "-".join(ops)
