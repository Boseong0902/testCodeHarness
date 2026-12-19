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
    # target_version() -> str(보고서에 적을 대상의 판본), async prepare(engine)(명령마다 처음 한 번 하는 DB 검사),
    # triggers() -> set[str](대상에 있는 흐름. flows 명령만 쓴다)

    def make_world(self, seed: int) -> dict: ...  # 사례에 저장하므로 JSON 을 거쳐도 같은 값이어야 한다
    def gen_ops(self, rng: Random, impl: str, world: dict) -> list[dict]: ...
    def gen_pairs(self, rng: Random, impl: str, world: dict) -> list[list[dict]]: ...
    async def reset(self, engine: AsyncEngine, impl: str, world: dict) -> None: ...
    def bind(self, op: dict, impl: str) -> Callable[[Any], Awaitable[Any]]: ...
    async def check(self, engine: AsyncEngine, impl: str, case: "Case",
                    results: "list[Result]") -> "list[Violation]": ...


def load_target(name: str) -> Target:
    """targets/<이름>/__init__.py 모듈 자체가 대상이다."""
    if not name.isidentifier():
        raise ValueError(f"대상 이름이 아니다: {name}")
    return importlib.import_module(f"targets.{name}")
