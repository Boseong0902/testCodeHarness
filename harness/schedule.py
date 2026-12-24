"""여러 작업을 SQL 문장 단위로 번갈아 실행한다. 고르는 순서가 같으면 같은 일이 일어난다."""
import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

Op = Callable[[Any], Awaitable[Any]]

SETTLE_TIMEOUT = 30  # 초. 하네스 밖의 연결이 잠금을 쥐고 있으면 끝나지 않으므로 실행 실패로 멈춘다

# wait_event_type 은 잠금이 풀린 뒤에도 프로세스가 깨어날 때까지 Lock 으로 남는다.
# pg_blocking_pids 는 푸는 쪽이 바로 고치므로 둘 다 참일 때만 막힌 것으로 본다
WAITS_SQL = text("""
SELECT pid, blockers FROM (
  SELECT pid, pg_blocking_pids(pid) AS blockers FROM pg_stat_activity
  WHERE pid = ANY(:pids) AND wait_event_type = 'Lock'
) w WHERE cardinality(blockers) > 0
""")


@dataclass
class Result:
    status: str  # ok | rejected | killed | error
    detail: str = ""  # DB 오류면 SQLSTATE 로 시작한다
    committed: bool = False  # 커밋이 한 번이라도 끝났다. killed 여도 데이터가 남았을 수 있다


@dataclass
class Trace:
    schedule: list[int] = field(default_factory=list)
    results: list[Result] = field(default_factory=list)
    commits: list[tuple[int, int]] = field(default_factory=list)  # 커밋이 끝난 (작업, 문장 번호)


class _Killed(BaseException):
    """작업 코드의 except Exception 이 삼키지 못하게 BaseException 이다."""


class _Conn:
    def __init__(self, conn, gate, committed):
        self._conn, self._gate, self._committed = conn, gate, committed

    async def execute(self, sql, params=None):
        await self._gate()
        return await self._conn.execute(sql, params)

    async def commit(self):
        await self._gate()
        await self._conn.commit()
        self._committed()

    async def rollback(self):
        await self._gate()
        await self._conn.rollback()


def _describe(exc: Exception) -> str:
    sqlstate = getattr(getattr(exc, "orig", None), "sqlstate", None)
    return f"{f'SQLSTATE {sqlstate} ' if sqlstate else ''}{type(exc).__name__}: {exc}"


def _deadlocked(waits: dict[int, list[int]]) -> bool:
    """막힌 작업끼리 서로 기다리는 고리가 있는가. 기다릴 상대가 풀려 있는 작업을 빼 나가고 남으면 고리다."""
    left = dict(waits)
    while free := [pid for pid, by in left.items() if not left.keys() & set(by)]:
        for pid in free:
            del left[pid]
    return bool(left)


async def run_steps(engine: AsyncEngine, ops: list[Op], choose: Callable[[list[int]], int],
                    faults: Iterable = ()) -> Trace:
    """faults 의 문장 번호는 1부터 센다. (0, 1) 은 0번 작업의 첫 문장 앞이다.

    (0, 5, "after") 는 5번째 문장이 커밋일 때, 커밋은 됐는데 그 응답을 잃은 것이다."""
    loop = asyncio.get_running_loop()
    faults = {tuple(f) for f in faults}
    kill = {f for f in faults if len(f) == 2}
    lose = {f[:2] for f in faults if len(f) == 3}
    changed = asyncio.Event()
    gates: dict[int, asyncio.Future] = {}  # 차례를 기다리는 작업
    steps = [0] * len(ops)
    pids: dict[int, int] = {}
    trace = Trace()

    async def work(i: int, op: Op) -> Result:
        async def gate():
            steps[i] += 1
            gates[i] = loop.create_future()
            changed.set()
            await gates[i]

        def committed():
            trace.commits.append((i, steps[i]))
            if (i, steps[i]) in lose:
                raise _Killed

        async with engine.connect() as conn:
            pids[i] = (await conn.get_raw_connection()).driver_connection.get_server_pid()
            try:
                await op(_Conn(conn, gate, committed))
                return Result("ok")
            except _Killed:
                if (i, steps[i]) in lose:  # 끊는 쪽(kill)처럼 서버 프로세스가 사라질 때까지 기다린다
                    async with engine.connect() as other:
                        if not (await other.execute(text("SELECT pg_terminate_backend(:p, 5000)"), {"p": pids[i]})).scalar_one():
                            raise TimeoutError(f"작업 {i} 의 연결이 끊어지지 않는다") from None
                await conn.invalidate()
                where = "커밋 뒤 응답을 잃었다" if (i, steps[i]) in lose else "앞에서 연결을 끊었다"
                return Result("killed", f"{steps[i]}번째 문장 {where}")
            except (PermissionError, ValueError) as exc:
                return Result("rejected", _describe(exc))
            except Exception as exc:
                return Result("error", _describe(exc))

    async with engine.connect() as monitor:
        # pg_stat_activity 는 트랜잭션 안에서 처음 본 값이 남는다. 문장마다 새로 보게 한다
        await monitor.execution_options(isolation_level="AUTOCOMMIT")
        # 막힌 작업의 데드락 검사는 기다린 지 deadlock_timeout 뒤에 한 번뿐이다. 그 검사가 지나간 뒤에만
        # 다른 작업을 움직여야, 고리를 닫은 작업이 늘 희생되고 재생할 때 같은 결과가 나온다
        patience = (await monitor.execute(text(
            "SELECT setting::int FROM pg_settings WHERE name = 'deadlock_timeout'"))).scalar_one() / 1000 + 0.05
        since: dict[int, tuple[list[int], float]] = {}  # pid -> (막은 pid, 처음 본 때)

        async def settle() -> None:
            """모든 작업이 차례를 기다리거나, 끝났거나, 잠금에 막힐 때까지 기다린다."""
            deadline = loop.time() + SETTLE_TIMEOUT
            while True:
                changed.clear()
                for t in tasks:
                    if t.done():
                        t.result()  # 연결 실패처럼 작업 밖에서 난 오류는 실행 실패다
                busy = [i for i, t in enumerate(tasks) if i not in gates and not t.done()]
                if not busy:
                    return
                try:
                    await asyncio.wait_for(changed.wait(), 0.003)
                    continue
                except TimeoutError:
                    pass
                now = loop.time()
                if now > deadline:
                    raise TimeoutError(f"작업 {busy} 이 {SETTLE_TIMEOUT}초 안에 멈추지 않는다")
                waits = {r.pid: sorted(r.blockers) for r in await monitor.execute(
                    WAITS_SQL, {"pids": [pids[i] for i in busy if i in pids]})}
                for pid in list(since):
                    if since[pid][0] != waits.get(pid):
                        del since[pid]
                for pid, blockers in waits.items():
                    since.setdefault(pid, (blockers, now))
                if (gates and not changed.is_set() and len(waits) == len(busy) and not _deadlocked(waits)
                        and all(now - since[pid][1] >= patience for pid in waits)):
                    return

        tasks = [asyncio.create_task(work(i, op)) for i, op in enumerate(ops)]
        for t in tasks:
            t.add_done_callback(lambda _: changed.set())
        try:
            while True:
                await settle()
                if not gates:
                    break
                i = choose(sorted(gates))
                go = gates.pop(i)
                trace.schedule.append(i)
                if (i, steps[i]) in kill:
                    # 서버 프로세스가 사라질 때까지 기다린다. 그래야 잠금이 풀린 뒤에 다음 작업이 나아간다
                    gone = (await monitor.execute(text("SELECT pg_terminate_backend(:p, 5000)"),
                                                  {"p": pids[i]})).scalar_one()
                    if not gone:
                        raise TimeoutError(f"작업 {i} 의 연결이 끊어지지 않는다")
                    go.set_exception(_Killed())
                else:
                    go.set_result(None)
            trace.results = [t.result() for t in tasks]
            for i, _ in trace.commits:
                trace.results[i].committed = True
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    return trace
