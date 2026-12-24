import importlib
from collections.abc import Awaitable, Callable
from random import Random
from typing import TYPE_CHECKING, Any, Protocol

from sqlalchemy.ext.asyncio import AsyncEngine

if TYPE_CHECKING:
    from harness.explore import Case, Violation
    from harness.schedule import Result


class Target(Protocol):
    """대상이 갖출 것. 작업 dict 는 작업 이름을 "op" 에 담는다."""
    impls: list[str]
    # 없어도 되는 것: name(없으면 클래스 이름), report_only(실패로 세지 않는 불변식), not_checked(보고서에 적을 빈틈),
    # op_function(name) -> Callable | None(작업을 구현한 함수. 없으면 diff 로 그 작업을 고를 수 없다),
    # repo: Path(diff 를 뽑을 대상 저장소 안의 폴더), watched: dict[str, tuple[str, ...]](불변식마다 보는 테이블),
    # database(시험 DB 이름), later(시간이 지나게 하는 작업 이름. bind 만 안다), order_columns: tuple["표.칸"](끼어든 차례에 따라 달라도 되는 칸)

    def op_names(self, impl: str) -> list[str]: ...
    # only 가 있으면 그 이름의 작업만 만든다. 만들 수 없으면 빈 목록이다
    def gen_ops(self, rng: Random, impl: str, seed: int, only: set[str] | None = None) -> list[dict]: ...
    async def reset(self, engine: AsyncEngine, impl: str, seed: int) -> None: ...
    def bind(self, op: dict, impl: str) -> Callable[[Any], Awaitable[Any]]: ...
    async def check(self, engine: AsyncEngine, impl: str, case: "Case",
                    results: "list[Result]") -> "list[Violation]": ...


def load_target(name: str) -> Target:
    """targets/<이름>/__init__.py 모듈 자체가 대상이다."""
    if not name.isidentifier():
        raise ValueError(f"대상 이름이 아니다: {name}")
    return importlib.import_module(f"targets.{name}")
