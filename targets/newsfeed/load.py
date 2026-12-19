"""앱을 띄우고 k6 로 부하를 준다. 기준과 견주는 것은 harness/slo.py 가 한다."""
import asyncio
import json
import os
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from sqlalchemy import text

from harness.explore import LOCK_KEY
from targets import newsfeed

impls = ("naive", *newsfeed.impls)
SEED_ARGS = ("--users", "1000", "--clubs", "50", "--posts-in-30d", "10000", "--posts-out-30d", "2000", "--seed", "7")
PULL_OVER = 300  # 대상의 bench/run.py 기본값. 회원 · 팔로워가 이보다 많으면 우편함에 넣지 않고 끌어온다
WARMUP_S = 5
STREAK = 10  # 연속으로 200 이어야 하는 수
GIVE_UP_S = 60  # 이 안에 돌아오지 않으면 회복하지 않은 것으로 본다
APP_NAME = "newsfeed_slo"  # 앱의 DB 연결에 붙이는 이름(load_app.py)


@asynccontextmanager
async def _process(*cmd: str, log: Path, env: dict):
    """나갈 때 프로세스를 반드시 내린다."""
    with log.open("ab") as out:
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=out, stderr=out, cwd=newsfeed.REPO,
                                                    env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", **env})
        try:
            yield proc
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 10)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()


async def _finish(proc, log: Path, ok=(0,)) -> None:
    if await proc.wait() not in ok:
        raise RuntimeError(f"종료 코드 {proc.returncode} 로 실패했다. {log} 를 본다")


async def _seed(engine, impl: str, out: Path) -> None:
    """대상의 시드 생성기로 채우고, k6 가 읽을 users.json · like_posts.json 을 out 에 쓴다."""
    async with engine.begin() as conn:
        await newsfeed.empty(conn)
    url = engine.url
    log = out / "seed.log"
    env = {"POSTGRES_USER": url.username, "POSTGRES_PASSWORD": url.password, "DB_PORT": str(url.port),
           "POSTGRES_DB": url.database}
    async with _process(sys.executable, str(newsfeed.NEWSFEED_PATH / "seed" / "generate.py"), *SEED_ARGS,
                        "--out", str(out), log=log, env=env) as proc:
        await _finish(proc, log)
    users = json.loads((out / "users.json").read_text(encoding="utf-8"))
    # feed.js 는 늘 club_ids 를 읽는다. feed_like 는 글을 쓰지 않으므로 비워 둔다
    (out / "users.json").write_text(json.dumps([{**u, "club_ids": []} for u in users]), encoding="utf-8")
    async with engine.connect() as conn:
        await conn.execution_options(isolation_level="AUTOCOMMIT")  # VACUUM 은 트랜잭션 안에서 못 돈다
        if impl == "fanout":
            await conn.execute(text("SELECT rebuild_feed_items(:n)"), {"n": PULL_OVER})
            await conn.execute(text("VACUUM (ANALYZE) feed_items, fanout_pull_clubs, fanout_pull_users"))
        elif impl == "live_rank":
            await conn.execute(text("SELECT rebuild_feed_rank_live()"))
            await conn.execute(text("VACUUM (ANALYZE) feed_rank_live"))
        posts = (await conn.execute(text(
            "SELECT id FROM posts WHERE visibility = 'PUBLIC' AND deleted_at IS NULL"
            " AND created_at >= now() - interval '30 days' ORDER BY id"))).scalars().all()
        await conn.execute(text("CHECKPOINT"))  # 시드가 남긴 쓰기가 측정에 섞이지 않게 한다
    (out / "like_posts.json").write_text(json.dumps(posts), encoding="utf-8")


async def _ok(client, path: str, **headers: str) -> bool:
    try:
        return (await client.get(path, headers=headers)).status_code == 200
    except httpx.TransportError:
        return False


@asynccontextmanager
async def _app(engine, impl: str, out: Path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    env = {"DATABASE_URL": engine.url.render_as_string(hide_password=False), "FEED_IMPL": impl,
           "DB_POOL_SIZE": "10", "LIKE_RECONCILE_SECONDS": "0"}  # 대조가 좋아요 수의 어긋남을 고쳐 가리지 않게 끈다
    log = out / "app.log"
    async with (_process(sys.executable, "-m", "uvicorn", "targets.newsfeed.load_app:app", "--host", "127.0.0.1",
                         "--port", str(port), "--workers", "1", "--no-access-log", "--log-level", "warning",
                         log=log, env=env) as proc,
                httpx.AsyncClient(base_url=base, timeout=GIVE_UP_S) as client):
        deadline = asyncio.get_running_loop().time() + 30
        while not await _ok(client, "/health"):
            if proc.returncode is not None or asyncio.get_running_loop().time() > deadline:
                raise RuntimeError(f"앱이 뜨지 않는다. {log} 를 본다")
            await asyncio.sleep(0.1)
        yield proc, client, base


@asynccontextmanager
async def _k6(base: str, vus: int, seconds: int, out: Path, name: str):
    """feed_like 부하. 요약은 out/<name>.json 에 남는다."""
    log = out / "k6.log"
    env = {"SCENARIO": "feed_like", "BASE_URL": base, "VUS": str(vus), "DURATION": f"{seconds}s",
           "USERS": str(out / "users.json"), "LIKE_POSTS": str(out / "like_posts.json"),
           "SUMMARY": str(out / f"{name}.json")}
    async with _process("k6", "run", "--quiet", "--no-usage-report",
                        str(newsfeed.NEWSFEED_PATH / "k6" / "feed.js"), log=log, env=env) as proc:
        yield proc
        await _finish(proc, log, ok=(0, 99))  # 99 는 임계값을 넘었다는 뜻이고 측정은 끝난 것이다


def _summary(out: Path, name: str) -> dict:
    m = json.loads((out / f"{name}.json").read_text(encoding="utf-8"))["metrics"]
    requests = m.get("http_reqs{name:GET /feed}", {}).get("values", {}).get("count", 0)
    if not requests:
        raise RuntimeError(f"{name}: 피드 요청이 0건이다")
    return {"feed_requests": requests, "p95_ms": m["http_req_duration{name:GET /feed}"]["values"]["p(95)"],
            "errors": m["errors"]["values"]["passes"], "error_rate": m["errors"]["values"]["rate"],
            # k6 는 못 보낸 것이 없으면 이 지표를 적지 않는다
            "dropped": m.get("dropped_iterations", {}).get("values", {}).get("count", 0)}


async def _recovery(engine, client, me: int, after_s: float) -> tuple[int, float | None]:
    """부하가 시작되고 after_s 뒤에 앱의 연결을 모두 끊는다. (끊은 수, 회복까지 걸린 초)"""
    loop = asyncio.get_running_loop()
    mine = "datname = current_database() AND application_name = :app"
    async with engine.connect() as conn:
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        deadline = loop.time() + GIVE_UP_S
        while not (await conn.execute(text(f"SELECT count(*) FROM pg_stat_activity WHERE {mine} AND state <> 'idle'"),
                                      {"app": APP_NAME})).scalar_one():
            if loop.time() > deadline:
                raise RuntimeError("부하가 시작되지 않는다")
            await asyncio.sleep(0.05)
        await asyncio.sleep(after_s)
        cut = loop.time()
        killed = (await conn.execute(text(
            f"SELECT count(*) FILTER (WHERE pg_terminate_backend(pid)) FROM pg_stat_activity WHERE {mine}"),
            {"app": APP_NAME})).scalar_one()
    if not killed:
        raise RuntimeError("끊을 앱 연결이 없다")
    streak, since = 0, None
    while loop.time() - cut < GIVE_UP_S:
        if await _ok(client, "/feed", **{"X-User-Id": str(me)}):
            since = since if streak else loop.time() - cut
            streak += 1
            if streak == STREAK:
                return killed, since
        else:
            streak = 0
            await asyncio.sleep(0.01)
    return killed, None


async def measure(engine, impl: str, slo: dict, repeats: int, seconds: int, out: Path) -> dict:
    """runs(반복마다 잰 값)와 i2(부하 뒤 좋아요 수가 어긋난 글 수)를 돌려준다. 끝나면 DB 를 비운다."""
    if impl not in impls:
        raise ValueError(f"부하를 잴 수 있는 구현체가 아니다: {impl} (있는 것: {', '.join(impls)})")
    async with engine.connect() as guard:
        # 같은 DB 를 쓰는 탐색이 측정 도중에 비우지 않게 끝까지 잠근다
        await guard.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK_KEY})
        try:
            await _seed(engine, impl, out)
            me = json.loads((out / "users.json").read_text(encoding="utf-8"))[0]["id"]
            runs = []
            for n in range(1, repeats + 1):
                async with _app(engine, impl, out) as (app, client, base):
                    async with _k6(base, slo["vus"], WARMUP_S, out, f"warmup-{n}"):
                        pass
                    async with _k6(base, slo["vus"], seconds, out, f"steady-{n}"):
                        pass
                    async with _k6(base, slo["vus"], seconds, out, f"cut-{n}"):
                        killed, recovery_s = await _recovery(engine, client, me, seconds / 4)
                    if app.returncode is not None:
                        raise RuntimeError(f"부하 중에 앱이 죽었다. {out / 'app.log'} 를 본다")
                after = _summary(out, f"cut-{n}")
                runs.append({**_summary(out, f"steady-{n}"), "killed": killed, "recovery_s": recovery_s,
                             "errors_after_cut": after["errors"], "dropped_after_cut": after["dropped"]})
                print(f"{n}/{repeats} {runs[-1]}", flush=True)
            i2 = None
            if impl in newsfeed.writes.COUNTED:  # naive 는 post_counters 를 고치지 않고 likes 를 센다
                async with engine.connect() as conn:
                    i2 = sum(r.like_count != r.actual for r in await conn.execute(newsfeed.LIKE_COUNTS_SQL))
        finally:
            async with engine.begin() as conn:
                await newsfeed.empty(conn)
                await conn.execute(text("REFRESH MATERIALIZED VIEW feed_rank_mv"))  # 시드 생성기가 채운 뷰
    return {"data": " ".join(SEED_ARGS), "runs": runs, "i2": i2}
