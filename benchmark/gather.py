"""방법 G: harness explore 와 사례 · 불변식 · 보고서가 같고, 스케줄러만 없이 작업을 한꺼번에 보낸다.

`python -m benchmark.gather explore ...` 로 부르며 인자와 종료 코드는 harness 와 같다.
"""
import asyncio
import sys

import harness.__main__
import harness.explore
from harness.explore import NotReproduced
from harness.schedule import Result, Trace, _describe

calls = 0


class _Conn:
    """보낸 순서만 적고 차례를 기다리지 않는다."""

    def __init__(self, conn, sent):
        self._conn, self._sent = conn, sent

    async def execute(self, sql, params=None):
        self._sent()
        return await self._conn.execute(sql, params)

    async def commit(self):
        self._sent()
        await self._conn.commit()

    async def rollback(self):
        self._sent()
        await self._conn.rollback()


async def gather_steps(engine, ops, choose, faults=()) -> Trace:
    """run_steps 자리에 들어간다. 순서(choose)와 끊기(faults)를 쓰지 않는다."""
    global calls
    calls += 1
    trace = Trace()

    async def work(i, op, conn) -> Result:
        try:
            await op(_Conn(conn, lambda: trace.schedule.append(i)))
            return Result("ok")
        except (PermissionError, ValueError) as exc:
            return Result("rejected", _describe(exc))
        except Exception as exc:
            return Result("error", _describe(exc))
        finally:
            await conn.close()  # 끝난 작업의 잠금을 바로 푼다

    # 연결을 여는 시간 차이가 작업을 차례로 세우지 않게 먼저 모두 연다
    conns = [await engine.connect() for _ in ops]
    trace.results = await asyncio.gather(*(work(i, op, conn) for i, (op, conn) in enumerate(zip(ops, conns))))
    return trace


async def no_minimize(target, engine, case, invariant):
    raise NotReproduced("순서를 정하지 않으므로 줄이지 않는다")


def main() -> int:
    for name, fn in (("run_steps", gather_steps), ("minimize", no_minimize)):
        getattr(harness.explore, name)  # 이름이 바뀌면 조용히 H 를 재지 않고 여기서 실패한다
        setattr(harness.explore, name, fn)
    code = harness.__main__.main()
    return code if calls else 2


if __name__ == "__main__":
    sys.exit(main())
