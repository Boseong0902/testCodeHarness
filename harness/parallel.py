"""훑기와 무작위 탐색을 일감으로 나눠 돌린다. 여러 프로세스면 프로세스마다 시험 DB 복사본을 하나씩 쓴다(구현 계획 7-1)."""
import asyncio
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from harness.db import make_engine
from harness.explore import Finds, explore_seeds
from harness.state import Compare
from harness.sweep import Sweep
from harness.target import load_target

SEED_CHUNK = 5  # 일감 하나가 맡는 시드의 수


def plan(must: set[str], names: set[str], seed: int, runs: int) -> list[tuple]:
    pairs = {tuple(sorted((a, b), key=lambda n: (n not in must, n))) for a in must for b in names}
    return [*(("alone", a) for a in sorted(must)), *(("pair", *p) for p in sorted(pairs)),
            *(("seeds", s, min(SEED_CHUNK, seed + runs - s)) for s in range(seed, seed + runs, SEED_CHUNK))]


async def run_task(sweep: Sweep, task: tuple, only: set[str], must: set[str], steps: dict[str, int]) -> None:
    kind, *args = task
    if kind == "alone":
        await sweep.alone(*args)
    elif kind == "pair":
        await sweep.pair(*args)
    else:
        await explore_seeds(sweep.finds, sweep.impl, *args, only, must, steps)


async def run_here(target, engine, impl: str, out: Path, tasks: list[tuple], only: set[str], must: set[str],
                   steps: dict[str, int]) -> Finds:
    finds = Finds(target, engine, out)
    sweep = await Sweep.create(target, impl, finds)
    for task in tasks:
        # 난수로 배운 칸은 일감 안에서만 쓴다. 이어 쓰면 일꾼 수에 따라 찾는 것이 달라진다
        sweep.cmp = await Compare.create(target, engine)
        await run_task(sweep, task, only, must, steps)
    return finds


_worker: dict = {}  # 일꾼 프로세스 안에서만 쓴다


def _start(names, target: str) -> None:
    os.environ["HARNESS_DB"] = names.get()  # 대상을 읽기 전에 정한다. 대상이 import 때 DB 이름을 볼 수 있다
    _worker["target"] = load_target(target)
    _worker["loop"] = asyncio.new_event_loop()


def _work(task: tuple, impl: str, out: Path, only: set[str], must: set[str], steps: dict[str, int]) -> Finds:
    async def go() -> Finds:
        engine = make_engine(_worker["target"])
        try:
            return await run_here(_worker["target"], engine, impl, out, [task], only, must, steps)
        finally:
            await engine.dispose()
    finds = _worker["loop"].run_until_complete(go())
    finds.target = finds.engine = None  # 프로세스 밖으로 보낼 수 없다
    return finds


async def _admin(sql: list[str]) -> None:
    engine = make_engine(database="postgres")
    try:
        async with engine.connect() as conn:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            for s in sql:
                await conn.execute(text(s))
    finally:
        await engine.dispose()


async def _clone(base: str, copies: list[str]) -> None:
    """복사할 때는 원본에 다른 연결이 없어야 한다. 다른 실행이 잠깐 쥐고 있으면 기다린다."""
    for left in reversed(range(20)):
        try:
            # 이름은 대상의 상수와 이 프로세스 번호로만 만든다
            return await _admin([f'CREATE DATABASE "{c}" TEMPLATE "{base}"' for c in copies])
        except DBAPIError as exc:
            if not left or getattr(exc.orig, "sqlstate", None) != "55006":
                raise
            await _admin([f'DROP DATABASE IF EXISTS "{c}"' for c in copies])
            await asyncio.sleep(1)


async def run_all(target_name: str, target, engine, impl: str, out: Path, tasks: list[tuple], only: set[str],
                  must: set[str], steps: dict[str, int], jobs: int) -> Finds:
    if jobs == 1:
        return await run_here(target, engine, impl, out, tasks, only, must, steps)
    base = engine.url.database
    if not base.endswith("_harness"):
        raise RuntimeError(f"시험용 DB 가 아니라서 복사하지 않는다: {base}")
    await engine.dispose()
    copies = [f"{base.removesuffix('_harness')}_w{os.getpid()}_{i}_harness" for i in range(min(jobs, len(tasks)))]
    finds = Finds(target, engine, out)
    context = multiprocessing.get_context("spawn")
    with context.Manager() as manager:
        names = manager.Queue()
        for c in copies:
            names.put(c)
        try:
            await _clone(base, copies)
            with ProcessPoolExecutor(len(copies), context, _start, (names, target_name)) as pool:
                loop = asyncio.get_running_loop()
                parts = [loop.run_in_executor(pool, _work, t, impl, out, only, must, steps) for t in tasks]
                try:
                    for part in await asyncio.gather(*parts):  # 일감 차례대로 합쳐 일꾼 수와 상관없이 같은 보고서가 된다
                        finds.merge(part)
                except BaseException:
                    pool.shutdown(cancel_futures=True)
                    raise
        finally:
            await _admin([f'DROP DATABASE IF EXISTS "{c}" WITH (FORCE)' for c in copies])
    return finds
